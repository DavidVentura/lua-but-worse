"""How a shaped table keeps its fields. Each slot's kind follows from every value its key can hold, and a layout
sorts its slots by kind, so the runtime can tell a slot's kind from its index and the count of each kind, with no
table per slot. The compiler keeps the constructor's key order for everything it reasons about, and maps it to the
sorted order only where it writes C.
"""
from collections import Counter
from dataclasses import dataclass, replace
from enum import Enum, Flag, auto
from typing import Optional

from .lattice import BOOL, FUN, NIL, NUM, STR, TAB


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

    @property
    def is_reference(self) -> bool:
        """Whether a slot of the kind is among a table's references, which its release bits and rt_shape_refs
        number."""
        return self.holds != Holds.NEVER_COUNTED


class SlotKind(Enum):
    """Every fact the compiler and the runtime know of a kind comes from here: the runtime's own copy is
    rt/slot_kinds.h, which runtime_header() writes. Slots are laid out in this order: widest first, so no slot needs
    padding to be aligned, and the handles that are references before the others, so a reference's number follows
    from its offset."""
    BOXED = KindFacts(0, Repr.BOXED, None, Holds.TAG_SAYS)
    # with a bit in the table's presence bitmap saying whether it holds one or nil
    MAYBE_NUMBER = KindFacts(1, Repr.WORD, None, Holds.NEVER_COUNTED)
    NUMBER = KindFacts(2, Repr.WORD, None, Holds.NEVER_COUNTED)
    STRING = KindFacts(3, Repr.HANDLE, Handle.STR, Holds.TAG_SAYS)
    TABLE = KindFacts(4, Repr.HANDLE, Handle.TAB, Holds.TAG_SAYS)
    # an array part's tables, which are never pinned, so the runtime's loops over one read a handle without testing it
    COUNTED_TABLE = KindFacts(5, Repr.HANDLE, Handle.TAB, Holds.ALWAYS_COUNTED)
    FUNCTION = KindFacts(6, Repr.HANDLE, Handle.FUN, Holds.TAG_SAYS)
    # what holds only pinned objects, the cart's constant strings, closures without upvalues and pinned tables, takes
    # no reference when it is stored, and a table freed never reads it
    PINNED_STRING = KindFacts(7, Repr.HANDLE, Handle.STR, Holds.NEVER_COUNTED)
    PINNED_TABLE = KindFacts(8, Repr.HANDLE, Handle.TAB, Holds.NEVER_COUNTED)
    PINNED_FUNCTION = KindFacts(9, Repr.HANDLE, Handle.FUN, Holds.NEVER_COUNTED)
    TRUTH = KindFacts(10, Repr.BYTE, None, Holds.NEVER_COUNTED)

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


def admits(holds: Holds, counts: Counts) -> bool:
    match holds:
        case Holds.NEVER_COUNTED:
            return Counts.COUNTED not in counts
        case Holds.ALWAYS_COUNTED:
            return Counts.UNCOUNTED not in counts
        case Holds.TAG_SAYS:
            return True
    raise AssertionError(holds)


# the handle kinds a slot and an array part's elements are kept as: an array of tables only as all counted or all
# pinned ones, as one that may hold either or a frame-built one keeps it boxed
SLOT_HANDLES = (SlotKind.STRING, SlotKind.TABLE, SlotKind.FUNCTION, SlotKind.PINNED_STRING, SlotKind.PINNED_TABLE,
                SlotKind.PINNED_FUNCTION)
ELEMENT_HANDLES = (SlotKind.STRING, SlotKind.COUNTED_TABLE, SlotKind.FUNCTION, SlotKind.PINNED_STRING,
                   SlotKind.PINNED_TABLE, SlotKind.PINNED_FUNCTION)


def unboxed(held: Held, handles: tuple[SlotKind, ...]) -> Optional[SlotKind]:
    """The kind of the ones given that keeps these values unboxed, the one whose holds says the most of them, as its
    handles then need the least testing."""
    if held.kinds == NUM:
        return SlotKind.NUMBER
    if held.kinds == NUM | NIL:
        return SlotKind.MAYBE_NUMBER
    for handle in Handle:
        if held.kinds not in (handle.bit, handle.bit | NIL):
            continue
        fitting = [kind for kind in handles if kind.facts.handle == handle and admits(kind.facts.holds, held.counts)]
        return min(fitting, key=lambda kind: kind.facts.holds == Holds.TAG_SAYS, default=None)
    # a slot nothing ever writes a value to holds nil alone, which a byte keeps
    if held.kinds and not held.kinds & ~(BOOL | NIL):
        return SlotKind.TRUTH
    return None


def read_as(kinds: set[SlotKind]) -> Optional[SlotKind]:
    """The one kind a read of slots of these kinds reads them all as: theirs when they are of one, or for handles of
    one type the kind that tests each handle's tag, which reads those of the others too."""
    if len(kinds) == 1:
        return next(iter(kinds))
    handles = {kind.facts.handle for kind in kinds}
    if len(handles) != 1 or None in handles:
        return None
    return next(kind for kind in SLOT_HANDLES if kind.facts.handle in handles and kind.facts.holds == Holds.TAG_SAYS)


def slot_kind(held: Held) -> SlotKind:
    """The kind of a slot that holds these values."""
    # no kind at all is a slot only code nothing runs writes
    return unboxed(held, SLOT_HANDLES) or SlotKind.BOXED


def element_kind(held: Held) -> SlotKind:
    """The kind an array part keeps elements of these values as: a field's, except that a number array has no
    presence bits, so numbers that can be nil stay boxed."""
    kind = unboxed(held, ELEMENT_HANDLES) or SlotKind.BOXED
    return SlotKind.BOXED if kind == SlotKind.MAYBE_NUMBER else kind


@dataclass(frozen=True)
class Placement:
    kind: SlotKind
    # a C expression: for a boxed slot its index among the table's values, for any other its offset in bytes
    offset: str
    # a maybe-number slot's bit in the presence bitmap
    bit: int


@dataclass(frozen=True)
class Layout:
    # in slot order
    keys: tuple[bytes, ...]
    kinds: tuple[SlotKind, ...]
    # the slot of each key, by its index in the constructor's keys
    slots: tuple[int, ...]
    # what the array parts of its tables keep their elements as
    elements: SlotKind

    def count(self, kind: SlotKind) -> int:
        return Counter(self.kinds)[kind]

    def typed(self) -> bool:
        return any(kind != SlotKind.BOXED for kind in self.kinds)

    def unboxed_from(self, kind: Optional[SlotKind]) -> int:
        """Where the slots of an unboxed kind start, in bytes from the end of the boxed ones, or with None where the
        last kind's end: the maybe-number slots come first, with a word of presence bits before each 32 of them."""
        start = 4 * -(-self.count(SlotKind.MAYBE_NUMBER) // 32)
        for earlier in SlotKind:
            if earlier == kind:
                return start
            if earlier.facts.repr != Repr.BOXED:
                start += earlier.facts.repr.size * self.count(earlier)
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
        """Where the handles start, the references among them first."""
        return self.offset_c(self.unboxed_from(next(kind for kind in SlotKind if kind.facts.repr == Repr.HANDLE)))

    def references(self) -> int:
        return sum(kind.facts.is_reference for kind in self.kinds)

    def reference(self, slot: int) -> int:
        """A slot's number among the table's references, the boxed slots and then the handles that may hold one, as
        rt_shape_refs and the table's release bits count them."""
        assert self.kinds[slot].facts.is_reference, self.kinds[slot]
        return sum(kind.facts.is_reference for kind in self.kinds[:slot])

    def place(self, slot: int) -> Placement:
        kind = self.kinds[slot]
        nth = slot - self.kinds.index(kind)
        if kind == SlotKind.BOXED:
            return Placement(kind, str(slot), 0)
        if kind == SlotKind.MAYBE_NUMBER:
            # each group of 32 follows the word of its presence bits, so a slot's word is found from its offset
            # and bit alone (rt.h RT_PRESENCE)
            extra = (nth // 32) * 33 * 4 + 4 + (nth % 32) * 4
        else:
            extra = self.unboxed_from(kind) + kind.facts.repr.size * nth
        return Placement(kind, self.offset_c(extra), nth)


def arrange(keys: tuple[bytes, ...], kinds: tuple[SlotKind, ...], elements: SlotKind) -> Layout:
    """The constructor's keys, with each one's slot kind, sorted into slots; keys of one kind keep their order."""
    order = sorted(range(len(keys)), key=lambda i: kinds[i].facts.number)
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
    joined_elements: dict[frozenset[bytes], Held] = {}
    kept: set[tuple[frozenset[bytes], bytes]] = set()
    kept_elements: set[frozenset[bytes]] = set()
    for site, keys in shape_keys.items():
        names = frozenset(keys)
        first.setdefault(names, keys)
        held = joined.setdefault(names, dict.fromkeys(keys, NOTHING))
        for name, values in zip(keys, contents[site], strict=True):
            held[name] |= values
        kept |= {(names, name) for name in keys if (site, name) in boxed}
        joined_elements[names] = joined_elements.get(names, NOTHING) | elements.get(site, NOTHING)
        if site in boxed_elements:
            kept_elements.add(names)
    shared = {names: arrange(keys, tuple(SlotKind.BOXED if (names, name) in kept else slot_kind(joined[names][name])
                                         for name in keys),
                             SlotKind.BOXED if names in kept_elements else element_kind(joined_elements[names]))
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

    def mask(chosen) -> str:
        return " \\\n    | ".join(f"1u << {kind.c}" for kind in kinds if chosen(kind)) or "0u"

    def fact(name: str, result: str, value) -> list[str]:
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
        "// the kinds whose values may hold a reference, which a table's release bits and destroy then look at",
        f"#define RT_KINDS_RELEASED ({mask(lambda kind: kind.facts.is_reference)})",
        "// the kinds kept as handles",
        f"#define RT_KINDS_HANDLE ({mask(lambda kind: kind.facts.repr == Repr.HANDLE)})",
        *fact("rt_kind_repr", "rt_slot_repr", lambda kind: f"RT_REPR_{kind.facts.repr.name}"),
        *fact("rt_kind_holds", "rt_slot_holds", lambda kind: f"RT_HOLDS_{kind.facts.holds.name}"),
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
