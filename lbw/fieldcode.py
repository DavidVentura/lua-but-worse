"""The C of the named accesses lbw/access.py plans: inline slot reads through the cart's view of the tables, rows
of where a key is in each layout, and the runtime's walk up the metatables' __index tables through those rows.
"""
from dataclasses import dataclass
from enum import Enum, auto
from typing import Callable, Mapping, Optional

from .access import Absence, Exact, Global, Inherit, Metatables, Missing, Read, Rows, Through
from .c import KindChecks
from .slots import Layout, SlotKind


class Guard(Enum):
    # the owner is a table
    NONE = auto()
    # a table or nil, which indexing errors for
    ERROR = auto()
    # anything, and what isn't a table takes the runtime's lookup
    LOOKUP = auto()


class Form(Enum):
    # int32_t fixed-point bits
    NUMBER = auto()
    # a borrowed rt_value
    VALUE = auto()


@dataclass(frozen=True)
class CRead:
    form: Form
    code: str


@dataclass(frozen=True)
class Slot:
    """Where a write goes: a slot's kind when every layout the access reaches keeps the key as one, the C of the
    table's values when it has one layout, and the C of the place."""
    kind: Optional[SlotKind]
    values: Optional[str]
    place: str
    # complete: every layout the access reaches has the key
    complete: bool
    # for one layout, the slot's offset and a maybe-number's presence bit
    offset: Optional[str] = None
    bit: int = 0


def exact_read(values: str, layout: Layout, slot: int) -> CRead:
    place = layout.place(slot)
    match place.kind:
        case SlotKind.NUMBER:
            return CRead(Form.NUMBER, f"rt_number_at({values}, {place.offset})")
        case SlotKind.BOXED:
            return CRead(Form.VALUE, f"rt_value_at({values}, {place.offset})")
        case SlotKind.MAYBE_NUMBER:
            return CRead(Form.VALUE, f"rt_maybe_number_at({values}, {place.offset}, {place.bit % 32})")
        case SlotKind.TRUTH:
            return CRead(Form.VALUE, f"rt_truth_at({values}, {place.offset})")
        case SlotKind.TABLE:
            return CRead(Form.VALUE, f"rt_table_at({values}, {place.offset})")
        case SlotKind.STRING:
            return CRead(Form.VALUE, f"rt_string_at(&TV, {values}, {place.offset})")
        case SlotKind.FUNCTION:
            return CRead(Form.VALUE, f"rt_function_at(&TV, {values}, {place.offset})")
    raise AssertionError(f"no reader for a slot of kind {place.kind}")


def place_c(layout: Layout, slot: int) -> str:
    place = layout.place(slot)
    offset = f"{place.offset} * sizeof(rt_value)" if place.kind == SlotKind.BOXED else place.offset
    return f"RT_PLACE(RT_SLOT_{place.kind.name}, {place.bit % 32}, {offset})"


class FieldCode:
    def __init__(self, layout: Callable[[tuple[bytes, ...]], tuple[int, Layout]], keys: Mapping[int, tuple[bytes, ...]],
                 const_str: Callable[[bytes], int], framed: frozenset[int], checks: KindChecks,
                 global_c: Callable[[bytes], str]):
        self.layout, self.keys, self.const_str, self.framed, self.checks = layout, keys, const_str, framed, checks
        # the C of the cart's global of a name, for reads that go on to the global table
        self.global_c = global_c
        # by key, where it is in each layout number some row access expects
        self.rows: dict[bytes, dict[int, Optional[str]]] = {}
        # the keys reads find through __index tables, each with its rt_inherit_rows
        self.inherited: set[bytes] = set()
        # by plan, the function of each read through metatables that always hold a table as __index, after those it
        # calls
        self.chains: dict[Through | Global, str] = {}
        self.chain_functions: list[str] = []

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

    def row(self, key: bytes, sites: tuple[int, ...]) -> tuple[str, set[SlotKind], bool]:
        """The row of where key is, with the kinds of its slots in these sites' layouts and whether all have it; a site
        of no keys builds tables of no layout, whose entry is the row's first."""
        entries = self.rows.setdefault(key, {})
        kinds: set[SlotKind] = set()
        complete = True
        for site in sites:
            if not self.keys.get(site):
                entries[0] = None
                complete = False
                continue
            n, layout, slot = self.kept(site, key)
            entries[n + 1] = None if slot is None else place_c(layout, slot)
            complete &= slot is not None
            if slot is not None:
                kinds.add(layout.kinds[slot])
        return f"ROW{self.const_str(key)}", kinds, complete

    def place_of(self, o: str, row: str, guard: Guard) -> str:
        if self.checks == KindChecks.CHECKED:
            return f"rt_checked_place({o}, {row}, sizeof({row}) / sizeof({row}[0]))"
        layout = f"rt_table_layout(&TV, {o})" if guard == Guard.ERROR else f"rt_layout_of(&TV, {o})"
        return f"{row}[{layout}]"

    def read(self, o: str, read: Read, guard: Guard) -> CRead:
        key = self.const_str(read.key)
        lookup = f"rt_get({o}, RT_CONST_STR({key}))"
        # a key no layout has needs no table's values, so a nil owner goes to the lookup that errors for it
        if isinstance(read.placement, Missing) and guard == Guard.ERROR:
            guard = Guard.LOOKUP
        inner = Guard.NONE if guard == Guard.LOOKUP else guard
        match read.placement:
            case Exact(site):
                n, layout, slot = self.kept(site, read.key)
                assert slot is not None
                values = f"rt_checked_values({o}, &LAYOUT{n})" if self.checks == KindChecks.CHECKED \
                    else self.values_c(o, read.sites, inner)
                found = exact_read(values, layout, slot)
            case Rows(members):
                row, kinds, complete = self.row(read.key, members)
                place = self.place_of(o, row, inner)
                if kinds == {SlotKind.NUMBER} and complete:
                    found = CRead(Form.NUMBER, f"rt_place_number(&TV, {o}, {place})")
                elif len(kinds) == 1:
                    found = CRead(Form.VALUE, f"rt_place_get_as(&TV, {o}, {place}, RT_SLOT_{next(iter(kinds)).name})")
                else:
                    found = CRead(Form.VALUE, f"rt_place_get(&TV, {o}, {place})")
            case _:
                found = None
        if found is None or found.form == Form.VALUE:
            found = self.absent(o, found.code if found is not None else None, read.absent, key)
        if guard != Guard.LOOKUP:
            return found
        code = f"RT_NUM_BITS({found.code})" if found.form == Form.NUMBER else found.code
        return CRead(Form.VALUE, f"(rt_is_table({o}) ? {code} : {lookup})")

    def absent(self, o: str, code: Optional[str], absent: Absence | Inherit | Through | Global, key: int) -> CRead:
        """A read's value with what it finds when the table has nothing; code None for a table of no slot for it."""
        match absent:
            case Absence.NIL:
                return CRead(Form.VALUE, code if code is not None else "RT_NIL_V")
            case Absence.LOOKUP:
                return CRead(Form.VALUE, f"rt_or_get({code}, {o}, {key})" if code is not None
                             else f"rt_get({o}, RT_CONST_STR({key}))")
            case Inherit():
                rows = self.inherit(absent)
                return CRead(Form.VALUE, f"rt_or_inherit({code}, {o}, {rows})" if code is not None
                             else f"rt_inherit({o}, {rows})")
            case Global(name, Metatables.ALWAYS):
                found = self.global_c(name)
                # the global's slot is one load, cheaper to make than to skip
                return CRead(Form.VALUE, f"rt_or({code}, {found})" if code is not None else found)
            case Global() | Through():
                return CRead(Form.VALUE, f"{self.chain(absent)}({code if code is not None else 'RT_NIL_V'}, {o})")
        raise AssertionError(absent)

    def chain(self, absent: Through | Global) -> str:
        """The function that gives a read's value, or when it is nil what it finds through its tables' metatables,
        made only then."""
        if absent in self.chains:
            return self.chains[absent]
        lines = ["    if (value.tag != RT_NIL) return value;"]
        if absent.metatables == Metatables.MAYBE:
            lines.append("    if (!rt_has_meta(&TV, t)) return RT_NIL_V;")
        match absent:
            case Global(name):
                lines.append(f"    return {self.global_c(name)};")
            case Through(index, inherited, metatables):
                meta = "rt_checked_meta(t)" if self.checks == KindChecks.CHECKED and metatables == Metatables.ALWAYS \
                    else "rt_meta_of(&TV, t)"
                lines.append(f"    rt_value meta = {meta};")
                handler = self.read("meta", index, Guard.NONE)
                assert handler.form == Form.VALUE, index
                lines.append(f"    rt_value handler = {handler.code};")
                found = self.read("handler", inherited, Guard.NONE)
                lines.append(f"    return {f'RT_NUM_BITS({found.code})' if found.form == Form.NUMBER else found.code};")
        name = f"CHAIN{len(self.chains)}"
        self.chains[absent] = name
        self.chain_functions += [f"static inline rt_value {name}(rt_value value, rt_value t) {{", *lines, "}"]
        return name

    def inherit(self, inherit: Inherit) -> str:
        """rt_inherit's rows for a read's key, which take where the key is in each __index table along its chain and
        where __index is in each of their metatables."""
        key = inherit.inherited.key
        level: Absence | Inherit = inherit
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
                return Slot(place.kind, values, place_c(layout, slot), True, place.offset, place.bit % 32)
            case Rows(members):
                row, kinds, complete = self.row(key, members)
                return Slot(next(iter(kinds)) if len(kinds) == 1 else None, None, self.place_of(o, row, guard), complete)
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
        return out + self.chain_functions
