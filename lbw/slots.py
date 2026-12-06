"""How a shaped table keeps its fields. Each slot's kind follows from every value its key can hold, and a layout
sorts its slots by kind, so the runtime can tell a slot's kind from its index and the count of each kind, with no
table per slot. The compiler keeps the constructor's key order for everything it reasons about, and maps it to the
sorted order only where it writes C.
"""
from collections import Counter
from dataclasses import dataclass, replace
from enum import Enum

from .lattice import BOOL, FUN, NIL, NUM, STR, TAB


class SlotKind(Enum):
    # in the order the slots are laid out: widest first, so no slot needs padding to be aligned
    BOXED = 0
    # a fix32, with a bit in the table's presence bitmap saying whether it holds one or nil
    MAYBE_NUMBER = 1
    NUMBER = 2
    # handles, of which one value stands for nil; a kind each, as releasing a handle needs to know what it is
    STRING = 3
    TABLE = 4
    FUNCTION = 5
    # nil, false or true in a byte
    TRUTH = 6


def slot_kind(kinds: int) -> SlotKind:
    """The kind of a slot whose values have these kinds (lattice bits), nil among them if it can be absent."""
    if kinds == NUM:
        return SlotKind.NUMBER
    if kinds == NUM | NIL:
        return SlotKind.MAYBE_NUMBER
    for handle, kind in ((STR, SlotKind.STRING), (TAB, SlotKind.TABLE), (FUN, SlotKind.FUNCTION)):
        if kinds in (handle, handle | NIL):
            return kind
    # a slot nothing ever writes a value to holds nil alone, which a byte keeps
    if kinds and not kinds & ~(BOOL | NIL):
        return SlotKind.TRUTH
    # no kind at all is a slot only code nothing runs writes
    return SlotKind.BOXED


def element_kind(kinds: int) -> SlotKind:
    """The kind an array part keeps elements of these kinds as: a field's, except that a number array has no
    presence bits, so numbers that can be nil stay boxed."""
    kind = slot_kind(kinds)
    return SlotKind.BOXED if kind == SlotKind.MAYBE_NUMBER else kind


# bytes a slot of each unboxed kind takes
_SIZES = {SlotKind.MAYBE_NUMBER: 4, SlotKind.NUMBER: 4, SlotKind.STRING: 2, SlotKind.TABLE: 2, SlotKind.FUNCTION: 2,
          SlotKind.TRUTH: 1}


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

    def unboxed_from(self, kind: SlotKind) -> int:
        """Where the slots of an unboxed kind start, in bytes from the end of the boxed ones: the maybe-number slots
        come first, with a word of presence bits before each 32 of them."""
        start = 4 * -(-self.count(SlotKind.MAYBE_NUMBER) // 32)
        for earlier in SlotKind:
            if earlier == kind:
                return start
            if earlier != SlotKind.BOXED:
                start += _SIZES[earlier] * self.count(earlier)
        raise AssertionError(kind)

    def bytes_c(self, kind: SlotKind) -> str:
        """The offset where an unboxed kind's slots start, or with TRUTH past its slots the size of the values."""
        boxed = self.count(SlotKind.BOXED)
        extra = self.unboxed_from(kind) + (self.count(SlotKind.TRUTH) if kind == SlotKind.TRUTH else 0)
        return f"{boxed} * sizeof(rt_value) + {extra}" if boxed else str(extra)

    def reference(self, slot: int) -> int:
        """A boxed or handle slot's number among the table's references, the boxed slots and then the handles, as
        rt_shape_refs and the table's release_slots count them."""
        kind = self.kinds[slot]
        if kind == SlotKind.BOXED:
            return slot
        handles = (SlotKind.STRING, SlotKind.TABLE, SlotKind.FUNCTION)
        assert kind in handles, kind
        first = next(i for i, held in enumerate(self.kinds) if held in handles)
        return self.count(SlotKind.BOXED) + slot - first

    def place(self, slot: int) -> Placement:
        kind = self.kinds[slot]
        nth = slot - self.kinds.index(kind)
        if kind == SlotKind.BOXED:
            return Placement(kind, str(slot), 0)
        boxed = self.count(SlotKind.BOXED)
        if kind == SlotKind.MAYBE_NUMBER:
            # each group of 32 follows the word of its presence bits, so a slot's word is found from its offset
            # and bit alone (rt.c presence_word)
            extra = (nth // 32) * 33 * 4 + 4 + (nth % 32) * 4
        else:
            extra = self.unboxed_from(kind) + _SIZES[kind] * nth
        return Placement(kind, f"{boxed} * sizeof(rt_value) + {extra}" if boxed else str(extra), nth)


def arrange(keys: tuple[bytes, ...], kinds: tuple[SlotKind, ...], elements: SlotKind) -> Layout:
    """The constructor's keys, with each one's slot kind, sorted into slots; keys of one kind keep their order."""
    order = sorted(range(len(keys)), key=lambda i: kinds[i].value)
    slots = [0] * len(keys)
    for slot, i in enumerate(order):
        slots[i] = slot
    return Layout(tuple(keys[i] for i in order), tuple(kinds[i] for i in order), tuple(slots), elements)


def arrangements(shape_keys: dict[int, tuple[bytes, ...]], contents: dict[int, tuple[int, ...]],
                 boxed: frozenset[tuple[int, bytes]], elements: dict[int, int],
                 boxed_elements: frozenset[int]) -> dict[tuple[bytes, ...], Layout]:
    """Each tuple of constructor keys arranged into slots. Constructors with the same keys share a layout, in
    whatever order they name them, so one shaped access serves them all: each slot holds what that key holds at any
    of them, and stays boxed if it must at any of them, and so do their array parts' elements. The slots of one
    kind keep the order of the first of those constructors."""
    first: dict[frozenset[bytes], tuple[bytes, ...]] = {}
    joined: dict[frozenset[bytes], dict[bytes, int]] = {}
    joined_elements: dict[frozenset[bytes], int] = {}
    kept: set[tuple[frozenset[bytes], bytes]] = set()
    kept_elements: set[frozenset[bytes]] = set()
    for site, keys in shape_keys.items():
        names = frozenset(keys)
        first.setdefault(names, keys)
        kinds = joined.setdefault(names, dict.fromkeys(keys, 0))
        for name, held in zip(keys, contents[site], strict=True):
            kinds[name] |= held
        kept |= {(names, name) for name in keys if (site, name) in boxed}
        joined_elements[names] = joined_elements.get(names, 0) | elements.get(site, 0)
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
