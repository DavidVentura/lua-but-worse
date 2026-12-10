"""How a shaped table keeps its fields. Each slot's kind follows from every value its key can hold, and a layout
sorts its slots by kind, so the runtime can tell a slot's kind from its index and the count of each kind, with no
table per slot. The compiler keeps the constructor's key order for everything it reasons about, and maps it to the
sorted order only where it writes C.
"""
from collections import Counter
from dataclasses import dataclass, replace
from enum import Enum, Flag, auto
from functools import cached_property, reduce
from typing import Callable, Optional, Sequence, Union

from .lattice import BOOL, FUN, NIL, NUM, STR, TAB, Shapes


class Repr(Enum):
    """How a kind keeps a value: the C type of its slot, and the bytes one takes but for a boxed one, whose size the
    target's C compiler knows."""
    BOXED = ("rt_value", None)
    # a fix32's bits
    WORD = ("int32_t", 4)
    # the handle plus one, 0 for nil
    HANDLE = ("uint16_t", 2)
    # nil, false or true as 0, 1 or 2
    BYTE = ("uint8_t", 1)

    def __init__(self, c_type: str, size: Optional[int]):
        self.c_type = c_type
        self.size = size

    @property
    def unboxed_size(self) -> int:
        assert self.size is not None, f"{self.name} has no size the compiler knows"
        return self.size


class Handle(Enum):
    """The type of the values a handle kind holds, by its lattice bit and its rt_type."""
    STR = (STR, "RT_TYPE_STR")
    TAB = (TAB, "RT_TYPE_TAB")
    FUN = (FUN, "RT_TYPE_FUN")

    def __init__(self, bit: int, c_type: str):
        self.bit = bit
        self.c_type = c_type


class Holds(Enum):
    """Whether the values a kind holds count references: never, so storing one takes none and freeing the table
    reads none; as each one's tag says; or always, so a handle's tag is known without testing it."""
    NEVER_COUNTED = auto()
    TAG_SAYS = auto()
    ALWAYS_COUNTED = auto()


@dataclass(frozen=True)
class KindFacts:
    # the kind's number in C, which is also where a layout keeps its slots among the other kinds'
    number: int
    repr: Repr
    handle: Optional[Handle]
    holds: Holds


class SlotKind(Enum):
    """Every fact the compiler and the runtime know of a kind comes from here: the runtime's own copy is
    rt/slot_kinds.h, which runtime_header() writes. Slots are laid out in this order: widest first, so no slot needs
    padding to be aligned, and the handles that are references before the others, so a reference's number follows
    from its offset; within a kind, those that may hold a counted value come before those that never do (Kept)."""
    BOXED = KindFacts(0, Repr.BOXED, None, Holds.TAG_SAYS)
    # with a bit in the table's presence bitmap saying whether it holds one or nil
    MAYBE_NUMBER = KindFacts(1, Repr.WORD, None, Holds.NEVER_COUNTED)
    NUMBER = KindFacts(2, Repr.WORD, None, Holds.NEVER_COUNTED)
    STRING = KindFacts(3, Repr.HANDLE, Handle.STR, Holds.TAG_SAYS)
    TABLE = KindFacts(4, Repr.HANDLE, Handle.TAB, Holds.TAG_SAYS)
    # an array part's tables, which are never pinned, so the runtime's loops over one read a handle without testing it
    COUNTED_TABLE = KindFacts(5, Repr.HANDLE, Handle.TAB, Holds.ALWAYS_COUNTED)
    FUNCTION = KindFacts(6, Repr.HANDLE, Handle.FUN, Holds.TAG_SAYS)
    TRUTH = KindFacts(7, Repr.BYTE, None, Holds.NEVER_COUNTED)

    @property
    def facts(self) -> KindFacts:
        return self.value

    @property
    def c(self) -> str:
        return f"RT_SLOT_{self.name}"


class Counts(Flag):
    """Whether the values of a slot other than nil may count references, may not, or both (ownership.counts)."""
    COUNTED = auto()
    UNCOUNTED = auto()


@dataclass(frozen=True)
class Held:
    """What a slot or an array part's elements can hold: the lattice kinds of its values, nil among them if it can be
    absent, and how they count."""
    kinds: int
    counts: Counts

    def __or__(self, other: "Held") -> "Held":
        return Held(self.kinds | other.kinds, self.counts | other.counts)


NOTHING = Held(0, Counts(0))


class Counting(Enum):
    """Whether a slot or an array part may hold a value that counts references. One that never does holds only the
    cart's constant strings, closures without upvalues and pinned tables: storing into it takes and releases no
    reference and marks no release bit, it takes no reference number in its layout, and freeing its table never
    reads it. What it is, and so how it is read, is its kind's alone."""
    # first, so a layout or table zeroed keeps what may count
    MAYBE = auto()
    NEVER = auto()

    @property
    def c(self) -> str:
        return f"RT_COUNTING_{self.name}"

    @property
    def number(self) -> int:
        """Its value in C."""
        return list(Counting).index(self)

    def join(self, other: "Counting") -> "Counting":
        return Counting.MAYBE if Counting.MAYBE in (self, other) else Counting.NEVER


@dataclass(frozen=True)
class Kept:
    """How a slot or an array part keeps its values: their kind, and whether any of them may count references."""
    kind: SlotKind
    counting: Counting

    @staticmethod
    def of(kind: SlotKind) -> "Kept":
        """A kind kept with nothing known of its values' counting but what the kind itself says."""
        return Kept(kind, Counting.NEVER if kind.facts.holds == Holds.NEVER_COUNTED else Counting.MAYBE)

    @property
    def holds(self) -> Holds:
        if self.counting == Counting.NEVER:
            return Holds.NEVER_COUNTED
        return self.kind.facts.holds

    @property
    def is_reference(self) -> bool:
        """Whether a slot kept so is among a table's references, which its release bits and rt_shape_refs number."""
        return self.holds != Holds.NEVER_COUNTED


class Bound(Enum):
    """The ends of the lattice of what array parts keep, which a read of the tables of several sites joins."""
    # an array part nothing ever stores into: a read of one always misses, so it reads as any kind
    EMPTY = auto()
    # kinds of other representations or handle types, which no one typed read reads
    MIXED = auto()


Elements = Union[Kept, Bound]


def join(a: Elements, b: Elements) -> Elements:
    """What a read of array parts kept as a or as b reads them as: one kind kept as either, or for handles of one
    type the kind that tests each handle's tag, which reads those of the others too."""
    if a == Bound.EMPTY:
        return b
    if b == Bound.EMPTY:
        return a
    if a == Bound.MIXED or b == Bound.MIXED:
        return Bound.MIXED
    if a.kind == b.kind:
        return Kept(a.kind, a.counting.join(b.counting))
    handle = a.kind.facts.handle
    if handle is None or handle != b.kind.facts.handle:
        return Bound.MIXED
    return Kept(next(kind for kind in SlotKind if kind.facts.handle == handle and kind.facts.holds == Holds.TAG_SAYS),
                Counting.MAYBE)


def joined(kept: Sequence[Elements]) -> Elements:
    empty: Elements = Bound.EMPTY
    return reduce(join, kept, empty)


def read_elements(shapes: Shapes, types: int, elements_of: Callable[[int], Elements]) -> Optional[Kept]:
    """What a read of an element of the tables a value of these shapes and types can be reads the array parts of
    every one as (join); None, for the generic access, when no one kind reads them all. Its typed versions hand
    anything that isn't a table to the generic access just as it would go, so the value can be anything else too."""
    if shapes.unknown or not shapes.sites or not types & TAB:
        return None
    found = joined([elements_of(site) for site in shapes.sites])
    match found:
        case Bound.MIXED:
            return None
        # no table of these sites ever has an element, so every read misses whatever it reads them as
        case Bound.EMPTY:
            return Kept.of(SlotKind.BOXED)
    return found


def written_as(kept: list[Kept]) -> Optional[Kept]:
    """What a write into array parts kept so writes as: their one kind, as a write stores in an array's own
    representation, which a write of handles that may count serves whatever each array counts."""
    kinds = {each.kind for each in kept}
    if len(kinds) != 1:
        return None
    return Kept(kinds.pop(), reduce(Counting.join, (each.counting for each in kept)))


def admits(holds: Holds, counts: Counts) -> bool:
    match holds:
        case Holds.NEVER_COUNTED:
            return Counts.COUNTED not in counts
        case Holds.ALWAYS_COUNTED:
            return Counts.UNCOUNTED not in counts
        case Holds.TAG_SAYS:
            return True
    raise AssertionError(holds)


# how a slot and an array part's elements keep handles: an array of tables only as all counted or all pinned ones, as
# one that may hold either or a frame-built one keeps it boxed
SLOT_HANDLES = tuple(Kept(kind, counting) for kind in (SlotKind.STRING, SlotKind.TABLE, SlotKind.FUNCTION)
                     for counting in Counting)
ELEMENT_HANDLES = (Kept(SlotKind.STRING, Counting.NEVER), Kept(SlotKind.STRING, Counting.MAYBE),
                   Kept(SlotKind.TABLE, Counting.NEVER), Kept(SlotKind.COUNTED_TABLE, Counting.MAYBE),
                   Kept(SlotKind.FUNCTION, Counting.NEVER), Kept(SlotKind.FUNCTION, Counting.MAYBE))


def unboxed(held: Held, handles: tuple[Kept, ...]) -> Optional[Kept]:
    """How of the ways given these values are kept unboxed, the one whose holds says the most of them, as its
    handles then need the least testing."""
    if held.kinds == NUM:
        return Kept.of(SlotKind.NUMBER)
    if held.kinds == NUM | NIL:
        return Kept.of(SlotKind.MAYBE_NUMBER)
    for handle in Handle:
        if held.kinds not in (handle.bit, handle.bit | NIL):
            continue
        fitting = [kept for kept in handles if kept.kind.facts.handle == handle and admits(kept.holds, held.counts)]
        return min(fitting, key=lambda kept: kept.holds == Holds.TAG_SAYS, default=None)
    # a slot nothing ever writes a value to holds nil alone, which a byte keeps
    if held.kinds and not held.kinds & ~(BOOL | NIL):
        return Kept.of(SlotKind.TRUTH)
    return None


def read_as(kept: list[Kept]) -> Optional[SlotKind]:
    """The one kind a read of slots kept so reads them all as (join)."""
    found = joined(kept)
    return found.kind if isinstance(found, Kept) else None


def slot_kind(held: Held) -> Kept:
    """How a slot keeps these values."""
    # no kind at all is a slot only code nothing runs writes
    return unboxed(held, SLOT_HANDLES) or Kept.of(SlotKind.BOXED)


def element_kind(held: Held) -> Elements:
    """How an array part keeps elements of these values: as a field's, except that a number array has no presence
    bits, so numbers that can be nil stay boxed; and one that never holds any is the bottom of the lattice."""
    if not held.kinds:
        return Bound.EMPTY
    kept = unboxed(held, ELEMENT_HANDLES) or Kept.of(SlotKind.BOXED)
    return Kept.of(SlotKind.BOXED) if kept.kind == SlotKind.MAYBE_NUMBER else kept


def stored(elements: Elements) -> Kept:
    """How the array parts of a site's tables keep their elements in memory: one that never holds any keeps the
    generic representation, as what it is kept as is never read."""
    assert elements != Bound.MIXED, "the elements of one site are of one kind"
    return Kept.of(SlotKind.BOXED) if elements == Bound.EMPTY else elements


@dataclass(frozen=True)
class Placement:
    kept: Kept
    # a C expression: for a boxed slot its index among the table's values, for any other its offset in bytes
    offset: str
    # a maybe-number slot's bit in the presence bitmap
    bit: int

    @property
    def kind(self) -> SlotKind:
        return self.kept.kind


@dataclass(frozen=True)
class Layout:
    # in slot order
    keys: tuple[bytes, ...]
    kinds: tuple[Kept, ...]
    # the slot of each key, by its index in the constructor's keys
    slots: tuple[int, ...]
    # what the array parts of its tables keep their elements as
    elements: Elements

    @cached_property
    def counts(self) -> Counter[SlotKind]:
        # each slot's place is worked out from the counts before it, once for every read and write of a field
        return Counter(kept.kind for kept in self.kinds)

    def count(self, kind: SlotKind) -> int:
        return self.counts[kind]

    def uncounted(self, kind: SlotKind) -> int:
        """How many of the kind's slots take no reference number, which come after the others of the kind."""
        return sum(kept.kind == kind and not kept.is_reference for kept in self.kinds)

    def typed(self) -> bool:
        return any(kept.kind != SlotKind.BOXED for kept in self.kinds)

    def unboxed_from(self, kind: Optional[SlotKind]) -> int:
        """Where the slots of an unboxed kind start, in bytes from the end of the boxed ones, or with None where the
        last kind's end: the maybe-number slots come first, with a word of presence bits before each 32 of them."""
        start = 4 * -(-self.count(SlotKind.MAYBE_NUMBER) // 32)
        for earlier in SlotKind:
            if earlier == kind:
                return start
            if earlier.facts.repr != Repr.BOXED:
                start += earlier.facts.repr.unboxed_size * self.count(earlier)
        assert kind is None, kind
        return start

    def offset_c(self, unboxed: int) -> str:
        """A C offset from the table's values, that many bytes past its boxed ones."""
        boxed = self.count(SlotKind.BOXED)
        return f"{boxed} * sizeof(rt_value) + {unboxed}" if boxed else str(unboxed)

    def size_c(self) -> str:
        """The bytes of every slot's value."""
        return self.offset_c(self.unboxed_from(None))

    def handles_c(self) -> str:
        """Where the handles start, those of each kind that may hold a reference before its others."""
        return self.offset_c(self.unboxed_from(next(kind for kind in SlotKind if kind.facts.repr == Repr.HANDLE)))

    def references(self) -> int:
        return sum(kept.is_reference for kept in self.kinds)

    def reference(self, slot: int) -> int:
        """A slot's number among the table's references, the boxed slots and then the handles that may hold one, as
        rt_shape_refs and the table's release bits count them."""
        assert self.kinds[slot].is_reference, self.kinds[slot]
        return sum(kept.is_reference for kept in self.kinds[:slot])

    def place(self, slot: int) -> Placement:
        kept = self.kinds[slot]
        kind = kept.kind
        nth = slot - next(i for i, other in enumerate(self.kinds) if other.kind == kind)
        if kind == SlotKind.BOXED:
            return Placement(kept, str(slot), 0)
        if kind == SlotKind.MAYBE_NUMBER:
            # each group of 32 follows the word of its presence bits, so a slot's word is found from its offset
            # and bit alone (rt.h RT_PRESENCE)
            extra = (nth // 32) * 33 * 4 + 4 + (nth % 32) * 4
        else:
            extra = self.unboxed_from(kind) + kind.facts.repr.unboxed_size * nth
        return Placement(kept, self.offset_c(extra), nth)


def arrange(keys: tuple[bytes, ...], kinds: tuple[Kept, ...], elements: Elements) -> Layout:
    """The constructor's keys, with how each one's slot keeps it, sorted into slots; keys kept alike keep their
    order."""
    order = sorted(range(len(keys)), key=lambda i: (kinds[i].kind.facts.number, not kinds[i].is_reference))
    slots = [0] * len(keys)
    for slot, i in enumerate(order):
        slots[i] = slot
    return Layout(tuple(keys[i] for i in order), tuple(kinds[i] for i in order), tuple(slots), elements)


def arrangements(shape_keys: dict[int, tuple[bytes, ...]], contents: dict[int, tuple[Held, ...]],
                 boxed: frozenset[tuple[int, bytes]], elements: dict[int, Held],
                 boxed_elements: frozenset[int]) -> dict[tuple[bytes, ...], Layout]:
    """Each tuple of constructor keys arranged into slots. Constructors with the same keys share a layout, in
    whatever order they name them, so one shaped access serves them all: each slot holds what that key holds at any
    of them, and stays boxed if it must at any of them, and so do their array parts' elements. The slots of one
    kind keep the order of the first of those constructors."""
    first: dict[frozenset[bytes], tuple[bytes, ...]] = {}
    joined: dict[frozenset[bytes], dict[bytes, Held]] = {}
    elements_held: dict[frozenset[bytes], Held] = {}
    kept: set[tuple[frozenset[bytes], bytes]] = set()
    kept_elements: set[frozenset[bytes]] = set()
    for site, keys in shape_keys.items():
        names = frozenset(keys)
        first.setdefault(names, keys)
        held = joined.setdefault(names, dict.fromkeys(keys, NOTHING))
        for name, values in zip(keys, contents[site], strict=True):
            held[name] |= values
        kept |= {(names, name) for name in keys if (site, name) in boxed}
        elements_held[names] = elements_held.get(names, NOTHING) | elements.get(site, NOTHING)
        if site in boxed_elements:
            kept_elements.add(names)
    shared = {names: arrange(keys, tuple(Kept.of(SlotKind.BOXED) if (names, name) in kept
                                         else slot_kind(joined[names][name]) for name in keys),
                             Kept.of(SlotKind.BOXED) if names in kept_elements else element_kind(elements_held[names]))
              for names, keys in first.items()}
    layouts = {}
    for keys in shape_keys.values():
        layout = shared[frozenset(keys)]
        layouts[keys] = replace(layout, slots=tuple(layout.keys.index(name) for name in keys))
    return layouts


def runtime_header() -> str:
    """rt/slot_kinds.h: the kinds as the runtime has them, which carts and the runtime are built against, so its
    copy is checked in and this writes it (python -m lbw.slots)."""
    kinds = list(SlotKind)
    assert [kind.facts.number for kind in kinds] == list(range(len(kinds)))

    def kept_holds(counting: Counting) -> str:
        holds = {Kept(kind, counting).holds for kind in kinds}
        if len(holds) == 1:
            return f"RT_HOLDS_{holds.pop().name}"
        assert all(Kept(kind, counting).holds == kind.facts.holds for kind in kinds), counting
        return "rt_kind_holds(kind)"

    def fact(name: str, result: str, value: Callable[[SlotKind], object]) -> list[str]:
        # forced, so that a kind passed as a constant always folds to its fact
        return ([f"static inline __attribute__((always_inline)) {result} {name}(rt_slot_kind kind) {{",
                 "    switch (kind) {"]
                + [f"        case {kind.c}: return {value(kind)};" for kind in kinds]
                + ["    }", '    rt_error("not a slot kind: %u", (unsigned)kind);', "}"])

    return "\n".join([
        "// generated from lbw/slots.py by python -m lbw.slots, which tests/test_lbw_slots.py checks; do not edit",
        "#ifndef RT_SLOT_KINDS_H",
        "#define RT_SLOT_KINDS_H",
        "// what a slot or an array part's element holds, in the order a layout keeps its slots",
        "typedef enum {",
        *(f"    {kind.c}," for kind in kinds),
        "} rt_slot_kind;",
        f"#define RT_SLOT_KINDS {len(kinds)}",
        "// how a kind keeps a value: as itself, as a fix32's bits, as its handle plus one (0 for nil), or as a byte",
        f"typedef enum {{ {', '.join(f'RT_REPR_{repr.name}' for repr in Repr)} }} rt_slot_repr;",
        "// whether the values a kind holds count references: never, as each one's tag says, or always",
        f"typedef enum {{ {', '.join(f'RT_HOLDS_{holds.name}' for holds in Holds)} }} rt_slot_holds;",
        "// whether a slot or an array part may hold a value that counts references, which one that never does",
        "// takes none, numbers none in its layout and leaves unread when its table is freed",
        f"typedef enum {{ {', '.join(f'RT_COUNTING_{counting.name}' for counting in Counting)} }} rt_slot_counting;",
        *fact("rt_kind_repr", "rt_slot_repr", lambda kind: f"RT_REPR_{kind.facts.repr.name}"),
        *fact("rt_kind_holds", "rt_slot_holds", lambda kind: f"RT_HOLDS_{kind.facts.holds.name}"),
        "// what the values of a kind kept with a counting count",
        "static inline __attribute__((always_inline)) rt_slot_holds rt_kept_holds(rt_slot_kind kind,",
        "                                                                       rt_slot_counting counting) {",
        "    switch (counting) {",
        *(f"        case RT_COUNTING_{counting.name}: return {kept_holds(counting)};" for counting in Counting),
        "    }",
        '    rt_error("not a counting: %u", (unsigned)counting);',
        "}",
        "// the type of a handle kind's values, nil for the kinds that keep no handle",
        *fact("rt_kind_type", "rt_type",
              lambda kind: kind.facts.handle.c_type if kind.facts.handle is not None else "RT_TYPE_NIL"),
        "// the bytes a value of the kind takes in an array part",
        *fact("rt_kind_size", "uint8_t",
              lambda kind: kind.facts.repr.size if kind.facts.repr.size is not None else "sizeof(rt_value)"),
        "#endif",
        "",
    ])


if __name__ == "__main__":
    print(runtime_header(), end="")
