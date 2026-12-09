"""The C of the named accesses lbw/access.py plans: inline slot reads through the cart's view of the tables, rows
of where a key is in each layout, and the runtime's walk up the metatables' __index tables through those rows.
"""
from dataclasses import dataclass
from enum import Enum, auto
from typing import Callable, Mapping, Optional

from .access import Absence, Exact, Global, Inherit, Metatables, Missing, Read, Rows, Through, Write
from .c import KindChecks
from .slots import Counting, Holds, Kept, Layout, Repr, SlotKind, read_as, written_as


class Guard(Enum):
    # the owner is a table
    NONE = auto()
    # a table or nil, which indexing errors for
    ERROR = auto()
    # anything, and what isn't a table takes the runtime's lookup
    LOOKUP = auto()


class Reach(Enum):
    """Whether an element access is proven to find an element in every table it reaches."""
    # the key is within each one's array part, which holds no nil there
    WITHIN = auto()
    # it can miss one, which the access tests for and then takes the generic lookup
    TESTED = auto()


@dataclass(frozen=True)
class ElementKey:
    """A number key of an element access: the C of its fix32 bits, and its integer when it is a constant one."""
    bits: str
    constant: Optional[int]

    def index(self) -> str:
        """The C of the index into the array part, for a key proven within it."""
        if self.constant is not None:
            return str(self.constant - 1)
        return f"(uint16_t)(((uint32_t){self.bits} >> 16) - 1u)"


class Param(Enum):
    """The C type of a constant a chain function takes as a parameter."""
    OFFSET = "uint16_t"
    BIT = "uint8_t"
    ROW = "const uint32_t*"
    ROW_LENGTH = "uint16_t"
    LAYOUT = "const rt_layout*"
    KEY = "uint16_t"
    INHERIT_ROWS = "const rt_inherit_rows*"
    GLOBAL = "uint16_t"


# the C of a constant in a read's code, given its parameter's type and its value
Constant = Callable[[Param, str], str]


def written(_: Param, value: str) -> str:
    return value


class Parameters:
    """The constants of a chain function's code as its parameters, which each call passes, so reads that differ
    only in where their keys are share one function."""

    def __init__(self) -> None:
        self.taken: list[tuple[Param, str]] = []

    def __call__(self, param: Param, value: str) -> str:
        self.taken.append((param, value))
        return f"c{len(self.taken) - 1}"


@dataclass(frozen=True)
class Chain:
    """A chain function and the constants a read passes it."""
    name: str
    arguments: tuple[tuple[Param, str], ...]

    def call(self, value: Optional[str], t: str, constant: Constant) -> str:
        """The C of what the read gives: value when it is not nil, made only then what the function finds; value
        None for a table of no slot for the key."""
        found = f"{self.name}({', '.join([t, *(constant(param, c) for param, c in self.arguments)])})"
        if value is None:
            return found
        # the test at the read rather than in the function, so a read its own table answers makes no call
        return f"({{ rt_value own = {value}; own.tag != RT_NIL ? own : {found}; }})"


class HeldTables(Enum):
    """What a slot of tables can hold: a handle in the pinned range is a pinned table, which a slot proven to hold
    counted ones only needn't test for."""
    COUNTED = auto()
    PINNABLE = auto()

    def reader(self, checks: KindChecks) -> str:
        if self == HeldTables.PINNABLE:
            return "rt_table_at(&TV, "
        return "rt_checked_counted_table_at(&TV, " if checks == KindChecks.CHECKED else "rt_counted_table_at(&TV, "


class Form(Enum):
    # int32_t fixed-point bits
    NUMBER = auto()
    # a borrowed rt_value
    VALUE = auto()


@dataclass(frozen=True)
class CRead:
    form: Form
    code: str


class WriteForm(Enum):
    """How a write by a constant string key into slots goes, by how its slot keeps the key."""
    # through the row of where the key is, into a number every layout the tables reach keeps
    PLACE_NUMBER = auto()
    # through the row, handing the runtime the value
    PLACE_PUT = auto()
    # into the one layout's slot, as its kind keeps it
    NUMBER = auto()
    MAYBE_NUMBER = auto()
    TRUTH = auto()
    HANDLE = auto()
    # handing the runtime the value for the one layout's slot: one that may count, or a write that may ask __newindex
    PUT = auto()

    @property
    def puts(self) -> bool:
        """Whether the runtime is handed the value, whose reference it can take over."""
        return self in (WriteForm.PLACE_PUT, WriteForm.PUT)


@dataclass(frozen=True)
class Slot:
    """Where a write goes: how its slot keeps it when every layout the access reaches keeps the key as one kind, the
    C of the table's values when it has one layout, and the C of the place."""
    kind: Optional[Kept]
    values: Optional[str]
    place: str
    # complete: every layout the access reaches has the key
    complete: bool
    # for one layout, the slot's offset and a maybe-number's presence bit
    offset: Optional[str] = None
    bit: int = 0


def exact_read(values: str, layout: Layout, slot: int, tables: str, checks: KindChecks,
               constant: Constant = written) -> CRead:
    """The read of a slot, `tables` the start of the call of the reader of a slot of tables (HeldTables.reader)."""
    place = layout.place(slot)
    offset = constant(Param.OFFSET, str(place.offset))
    match place.kind:
        # what the slot says of its handles' counting, which a checking build verifies; otherwise each kind's reader,
        # one function per kind, as a call at each read is smaller than what it does
        case kind if kind.facts.repr == Repr.HANDLE and place.kept.holds != Holds.TAG_SAYS:
            if checks == KindChecks.CHECKED:
                return CRead(Form.VALUE, f"rt_checked_handle_at(&TV, {values}, {offset}, {kind.c}, "
                                         f"{place.kept.counting.c})")
            pinned = "pinned_" if place.kept.counting == Counting.NEVER else ""
            return CRead(Form.VALUE, f"rt_{pinned}{kind.name.lower()}_at(&TV, {values}, {offset})")
        case SlotKind.NUMBER:
            return CRead(Form.NUMBER, f"rt_number_at({values}, {offset})")
        case SlotKind.BOXED:
            return CRead(Form.VALUE, f"rt_value_at({values}, {offset})")
        case SlotKind.MAYBE_NUMBER:
            bit = constant(Param.BIT, str(place.bit % 32))
            return CRead(Form.VALUE, f"rt_maybe_number_at({values}, {offset}, {bit})")
        case SlotKind.TRUTH:
            return CRead(Form.VALUE, f"rt_truth_at({values}, {offset})")
        case SlotKind.TABLE:
            return CRead(Form.VALUE, f"{tables}{values}, {offset})")
        case SlotKind.STRING:
            return CRead(Form.VALUE, f"rt_string_at(&TV, {values}, {offset})")
        case SlotKind.FUNCTION:
            return CRead(Form.VALUE, f"rt_function_at(&TV, {values}, {offset})")
    raise AssertionError(f"no reader for a slot of kind {place.kind}")


def place_c(layout: Layout, slot: int) -> str:
    place = layout.place(slot)
    offset = f"{place.offset} * sizeof(rt_value)" if place.kind == SlotKind.BOXED else place.offset
    return f"RT_PLACE({place.kind.c}, {place.bit % 32}, {offset})"


def element_form(kept: Kept, guard: Guard, reach: Reach) -> Form:
    """What a read by a number key of tables whose array parts all read as kept gives: the number itself only where it
    is proven to find one of a number array in a table."""
    if guard != Guard.LOOKUP and reach == Reach.WITHIN and kept.kind == SlotKind.NUMBER:
        return Form.NUMBER
    return Form.VALUE


def exact_write_form(kept: Kept, asks: bool) -> WriteForm:
    """How a write goes into the one layout's slot kept so, which asks __newindex over a nil where asks."""
    match kept.kind:
        # a number slot is never nil, so no write over it asks __newindex
        case SlotKind.NUMBER:
            return WriteForm.NUMBER
        case _ if asks:
            return WriteForm.PUT
        case SlotKind.MAYBE_NUMBER:
            return WriteForm.MAYBE_NUMBER
        case SlotKind.TRUTH:
            return WriteForm.TRUTH
        # a handle into a slot that never counts has no reference to take or release, so no call into the runtime
        case kind if kind.facts.repr == Repr.HANDLE and kept.holds == Holds.NEVER_COUNTED:
            return WriteForm.HANDLE
    return WriteForm.PUT


class FieldCode:
    def __init__(self, layout: Callable[[tuple[bytes, ...]], tuple[int, Layout]],
                 arranged: Callable[[tuple[bytes, ...]], Layout], keys: Mapping[int, tuple[bytes, ...]],
                 const_str: Callable[[bytes], int], framed: frozenset[int], checks: KindChecks,
                 global_index: Callable[[bytes], int], tables: Callable[[frozenset[int], bytes], HeldTables]):
        self.layout, self.keys, self.const_str, self.framed, self.checks = layout, keys, const_str, framed, checks
        # where a layout keeps each key, without numbering it as layout does for the C that names it
        self.arranged = arranged
        # what the slot of a key can hold in the tables of some sites
        self.tables = tables
        # the index in G of the cart's global of a name, for reads that go on to the global table
        self.global_index = global_index
        # by key, where it is in each layout number some row access expects
        self.rows: dict[bytes, dict[int, Optional[str]]] = {}
        # the keys reads find through __index tables, each with its rt_inherit_rows
        self.inherited: set[bytes] = set()
        # by plan, the function of each read through metatables that always hold a table as __index with what the
        # read passes it
        self.chains: dict[Through | Global, Chain] = {}
        # by the code of a function with its parameters, its name, after the functions it calls
        self.chain_functions: dict[tuple[tuple[str, ...], tuple[Param, ...]], str] = {}

    def kept(self, site: int, key: bytes) -> tuple[int, Layout, Optional[int]]:
        """The layout number of a site's tables, their layout, and the slot of key in it."""
        keys = self.keys[site]
        n, layout = self.layout(keys)
        return n, layout, layout.slots[keys.index(key)] if key in keys else None

    def values_c(self, o: str, sites: frozenset[int], guard: Guard) -> str:
        local = any(site in self.framed for site in sites)
        if guard == Guard.ERROR:
            return f"rt_table_values(&TV, {o})" if local else f"rt_heap_table_values(&TV, {o})"
        return f"rt_values_of(&TV, {o})" if local else f"rt_heap_values(&TV, {o})"

    def row(self, key: bytes, sites: tuple[int, ...]) -> tuple[str, list[Kept], bool]:
        """The row of where key is, with how its slots in these sites' layouts keep it and whether all have it; a site
        of no keys builds tables of no layout, whose entry is the row's first."""
        entries = self.rows.setdefault(key, {})
        for site in sites:
            if not self.keys.get(site):
                entries[0] = None
                continue
            n, layout, slot = self.kept(site, key)
            entries[n + 1] = None if slot is None else place_c(layout, slot)
        kinds, complete = self.row_kinds(key, sites)
        return f"ROW{self.const_str(key)}", kinds, complete

    def row_kinds(self, key: bytes, sites: tuple[int, ...]) -> tuple[list[Kept], bool]:
        """How the slots of key in these sites' layouts keep it, and whether all have it."""
        kinds: list[Kept] = []
        complete = True
        for site in sites:
            keys = self.keys.get(site)
            if not keys or key not in keys:
                complete = False
                continue
            layout = self.arranged(keys)
            kinds.append(layout.kinds[layout.slots[keys.index(key)]])
        return kinds, complete

    def write_form(self, write: Write) -> WriteForm:
        """How a write goes, from how the slots it reaches keep its key: the slot's own kind only where the tables
        have one layout."""
        match write.placement:
            case Rows(members):
                kinds, complete = self.row_kinds(write.key, members)
                kept = written_as(kinds)
                if kept is not None and kept.kind == SlotKind.NUMBER and complete:
                    return WriteForm.PLACE_NUMBER
                return WriteForm.PLACE_PUT
            case Exact(site):
                keys = self.keys[site]
                layout = self.arranged(keys)
                return exact_write_form(layout.kinds[layout.slots[keys.index(write.key)]], write.asks)
        raise AssertionError(write.placement)

    def place_of(self, o: str, row: str, guard: Guard, constant: Constant = written) -> str:
        if self.checks == KindChecks.CHECKED:
            return f"rt_checked_place({o}, {constant(Param.ROW, row)}, " \
                   f"{constant(Param.ROW_LENGTH, f'sizeof({row}) / sizeof({row}[0])')})"
        layout = f"rt_table_layout(&TV, {o})" if guard == Guard.ERROR else f"rt_layout_of(&TV, {o})"
        return f"{constant(Param.ROW, row)}[{layout}]"

    def found_form(self, read: Read) -> Form:
        """What a read gives of a table that has its key: the number itself only where every layout it reaches keeps
        the key as a number."""
        match read.placement:
            case Exact(site):
                keys = self.keys[site]
                layout = self.arranged(keys)
                return Form.NUMBER if layout.kinds[layout.slots[keys.index(read.key)]].kind == SlotKind.NUMBER \
                    else Form.VALUE
            case Rows(members):
                for member in members:
                    held = self.keys.get(member, ())
                    if read.key not in held:
                        return Form.VALUE
                    arranged = self.arranged(held)
                    if arranged.kinds[arranged.slots[held.index(read.key)]].kind != SlotKind.NUMBER:
                        return Form.VALUE
                return Form.NUMBER if members else Form.VALUE
        return Form.VALUE

    def read_form(self, read: Read, guard: Guard) -> Form:
        """What a read gives: what it finds in its table, unless the owner may be something else, which the runtime's
        lookup reads as a value."""
        if guard == Guard.LOOKUP or isinstance(read.placement, Missing):
            return Form.VALUE
        return self.found_form(read)

    def read(self, o: str, read: Read, guard: Guard, constant: Constant = written) -> CRead:
        """The C of a read, with constant giving the C of each constant it takes."""
        # a key no layout has needs no table's values, so a nil owner goes to the lookup that errors for it
        if isinstance(read.placement, Missing) and guard == Guard.ERROR:
            guard = Guard.LOOKUP
        inner = Guard.NONE if guard == Guard.LOOKUP else guard
        form = self.found_form(read)
        found: Optional[CRead]
        match read.placement:
            case Exact(site):
                n, layout, slot = self.kept(site, read.key)
                assert slot is not None
                values = f"rt_checked_values({o}, {constant(Param.LAYOUT, f'&LAYOUT{n}')})" \
                    if self.checks == KindChecks.CHECKED else self.values_c(o, read.sites, inner)
                tables = self.tables(read.sites, read.key).reader(self.checks)
                found = exact_read(values, layout, slot, tables, self.checks, constant)
                assert found.form == form, "a slot read as its kind says"
            case Rows(members):
                row, kinds, _ = self.row(read.key, members)
                place = self.place_of(o, row, inner, constant)
                if form == Form.NUMBER:
                    found = CRead(Form.NUMBER, f"rt_place_number(&TV, {o}, {place})")
                elif (kind := read_as(kinds)) is not None:
                    found = CRead(Form.VALUE, f"rt_place_get_as(&TV, {o}, {place}, {kind.c})")
                else:
                    found = CRead(Form.VALUE, f"rt_place_get(&TV, {o}, {place})")
            case _:
                found = None
        if found is None or found.form == Form.VALUE:
            found = self.absent(o, found.code if found is not None else None, read.absent, read.key, constant)
        if guard != Guard.LOOKUP:
            return found
        code = f"RT_NUM_BITS({found.code})" if found.form == Form.NUMBER else found.code
        key = constant(Param.KEY, str(self.const_str(read.key)))
        return CRead(Form.VALUE, f"(rt_is_table({o}) ? {code} : rt_get({o}, RT_CONST_STR({key})))")

    def absent(self, o: str, code: Optional[str], absent: Absence | Inherit | Through | Global, key: bytes,
               constant: Constant) -> CRead:
        """A read's value with what it finds when the table has nothing; code None for a table of no slot for it."""
        match absent:
            case Absence.NIL:
                return CRead(Form.VALUE, code if code is not None else "RT_NIL_V")
            case Absence.LOOKUP:
                index = constant(Param.KEY, str(self.const_str(key)))
                return CRead(Form.VALUE, f"rt_or_get({code}, {o}, {index})" if code is not None
                             else f"rt_get({o}, RT_CONST_STR({index}))")
            case Inherit():
                rows = constant(Param.INHERIT_ROWS, self.inherit(absent))
                return CRead(Form.VALUE, f"rt_or_inherit({code}, {o}, {rows})" if code is not None
                             else f"rt_inherit({o}, {rows})")
            case Global(name, Metatables.ALWAYS):
                found = f"G[{constant(Param.GLOBAL, str(self.global_index(name)))}]"
                # the global's slot is one load, cheaper to make than to skip
                return CRead(Form.VALUE, f"rt_or({code}, {found})" if code is not None else found)
            case Global() | Through():
                return CRead(Form.VALUE, self.chain(absent).call(code, o, constant))
        raise AssertionError(absent)

    def element_table(self, o: str, sites: frozenset[int], kept: Kept, guard: Guard, reach: Reach,
                      key: ElementKey) -> str:
        """The C of the struct of the table an element access reaches, of elements kept so, guard NONE or ERROR; a
        checking build verifies them, and for a read proven to find its element, that it does."""
        assert guard != Guard.LOOKUP
        if self.checks == KindChecks.CHECKED:
            if reach == Reach.WITHIN:
                return f"rt_checked_element({o}, {key.bits}, {kept.kind.c}, {kept.counting.c})"
            return f"rt_checked_elements({o}, {kept.kind.c}, {kept.counting.c})"
        heap = not any(site in self.framed for site in sites)
        if guard == Guard.ERROR:
            return f"rt_heap_indexed_table(&TV, {o})" if heap else f"rt_indexed_table(&TV, {o})"
        return f"rt_heap_table_of(&TV, {o})" if heap else f"rt_table_of(&TV, {o})"

    def element_read(self, o: str, sites: frozenset[int], kept: Kept, guard: Guard, reach: Reach,
                     key: ElementKey) -> CRead:
        """The C of a read by a number key of tables whose array parts all read as one kind: a load where it is
        proven to find one, else a test of the key against the array part before it, which a miss or a nil takes to
        the generic lookup; what isn't a table goes there too where guard LOOKUP lets the owner be one."""
        table = self.element_table(o, sites, kept, Guard.NONE if guard == Guard.LOOKUP else guard, reach, key)
        kind, counting = kept.kind, kept.counting.c
        if reach == Reach.WITHIN:
            index = key.index()
            match kind:
                case SlotKind.NUMBER:
                    found = CRead(Form.NUMBER, f"RT_ELEMENT({table}, int32_t, {index})")
                case SlotKind.BOXED:
                    found = CRead(Form.VALUE, f"RT_ELEMENT({table}, rt_value, {index})")
                case SlotKind.TRUTH:
                    found = CRead(Form.VALUE, f"rt_truth_element({table}, {index})")
                case handle:
                    assert handle.facts.repr == Repr.HANDLE, handle
                    found = CRead(Form.VALUE, f"rt_handle_element(&TV, {table}, {index}, {handle.c}, {counting})")
        else:
            match kind:
                case SlotKind.NUMBER | SlotKind.BOXED | SlotKind.TRUTH:
                    found = CRead(Form.VALUE, f"rt_{kind.name.lower()}_element_or_get({table}, {o}, {key.bits})")
                case handle:
                    assert handle.facts.repr == Repr.HANDLE, handle
                    found = CRead(Form.VALUE, f"rt_handle_element_or_get(&TV, {table}, {o}, {key.bits}, {handle.c}, "
                                              f"{counting})")
        if guard != Guard.LOOKUP:
            return found
        code = f"RT_NUM_BITS({found.code})" if found.form == Form.NUMBER else found.code
        return CRead(Form.VALUE, f"(rt_is_table({o}) ? {code} : rt_get({o}, RT_NUM_BITS({key.bits})))")

    def chain(self, absent: Through | Global) -> Chain:
        """The function that gives a read's value, or when it is nil what it finds through its tables' metatables,
        made only then. Its code has a parameter for each constant, so reads whose chains differ only in where
        their keys are share one."""
        if absent in self.chains:
            return self.chains[absent]
        parameters = Parameters()
        lines = []
        if absent.metatables == Metatables.MAYBE:
            lines.append("    if (!rt_has_meta(&TV, t)) return RT_NIL_V;")
        match absent:
            case Global(name):
                lines.append(f"    return G[{parameters(Param.GLOBAL, str(self.global_index(name)))}];")
            case Through(index, inherited, metatables):
                meta = "rt_checked_meta(t)" if self.checks == KindChecks.CHECKED and metatables == Metatables.ALWAYS \
                    else "rt_meta_of(&TV, t)"
                lines.append(f"    rt_value meta = {meta};")
                handler = self.read("meta", index, Guard.NONE, parameters)
                assert handler.form == Form.VALUE, index
                lines.append(f"    rt_value handler = {handler.code};")
                found = self.read("handler", inherited, Guard.NONE, parameters)
                lines.append(f"    return {f'RT_NUM_BITS({found.code})' if found.form == Form.NUMBER else found.code};")
        shape = (tuple(lines), tuple(param for param, _ in parameters.taken))
        if shape not in self.chain_functions:
            self.chain_functions[shape] = f"CHAIN{len(self.chain_functions)}"
        chain = Chain(self.chain_functions[shape], tuple(parameters.taken))
        self.chains[absent] = chain
        return chain

    def chain_definitions(self) -> list[str]:
        out = []
        for (lines, params), name in self.chain_functions.items():
            signature = ", ".join(["rt_value t", *(f"{p.value} c{i}" for i, p in enumerate(params))])
            out += [f"static inline rt_value {name}({signature}) {{", *lines, "}"]
        return out

    def inherit(self, inherit: Inherit) -> str:
        """rt_inherit's rows for a read's key, which take where the key is in each __index table along its chain and
        where __index is in each of their metatables."""
        key = inherit.inherited.key
        level: Absence | Inherit | Through | Global = inherit
        while isinstance(level, Inherit):
            self.row(level.metatables.key, tuple(sorted(level.metatables.sites)))
            self.row(key, tuple(sorted(level.inherited.sites)))
            level = level.inherited.absent
        self.inherited.add(key)
        return f"&INHERIT{self.const_str(key)}"

    def slot(self, o: str, sites: frozenset[int], key: bytes, placement: Exact | Rows, guard: Guard) -> Slot:
        match placement:
            case Exact(site):
                n, layout, slot = self.kept(site, key)
                assert slot is not None
                values = f"rt_checked_values({o}, &LAYOUT{n})" if self.checks == KindChecks.CHECKED \
                    else self.values_c(o, sites, guard)
                place = layout.place(slot)
                return Slot(place.kept, values, place_c(layout, slot), True, place.offset, place.bit % 32)
            case Rows(members):
                row, kinds, complete = self.row(key, members)
                return Slot(written_as(kinds), None, self.place_of(o, row, guard), complete)
        raise AssertionError(placement)

    def declarations(self) -> list[str]:
        """The rows the accesses use, the view they read the tables through, and the functions of reads through
        metatables."""
        out = ["static rt_tables_view TV;"]
        for key, entries in sorted(self.rows.items(), key=lambda item: self.const_str(item[0])):
            places = [entries.get(i, "0") or "RT_PLACE_ABSENT" for i in range(max(entries) + 1)]
            out.append(f"static const uint32_t ROW{self.const_str(key)}[{len(places)}] = {{{', '.join(places)}}};")
        for key in sorted(self.inherited, key=self.const_str):
            row, index = f"ROW{self.const_str(key)}", f"ROW{self.const_str(b'__index')}"
            out.append(f"static const rt_inherit_rows INHERIT{self.const_str(key)} = {{{row}, {index}, "
                       f"{self.const_str(key)}, sizeof({row}) / sizeof({row}[0]), sizeof({index}) / sizeof({index}[0])}};")
        return out + self.chain_definitions()
