"""How a shaped table keeps its fields. Each slot's kind follows from every value its key can hold, and a layout
sorts its slots by kind, so the runtime can tell a slot's kind from its index and the count of each kind, with no
table per slot. The compiler keeps the constructor's key order for everything it reasons about, and maps it to the
sorted order only where it writes C.
"""
from dataclasses import dataclass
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


@dataclass(frozen=True)
class Layout:
    # in slot order
    keys: tuple[bytes, ...]
    kinds: tuple[SlotKind, ...]
    # the slot of each key, by its index in the constructor's keys
    slots: tuple[int, ...]


def arrange(keys: tuple[bytes, ...], kinds: tuple[SlotKind, ...]) -> Layout:
    """The constructor's keys, with each one's slot kind, sorted into slots; keys of one kind keep their order."""
    order = sorted(range(len(keys)), key=lambda i: kinds[i].value)
    slots = [0] * len(keys)
    for slot, i in enumerate(order):
        slots[i] = slot
    return Layout(tuple(keys[i] for i in order), tuple(kinds[i] for i in order), tuple(slots))


def arrangements(shape_keys: dict[int, tuple[bytes, ...]], contents: dict[int, tuple[int, ...]]) -> dict[tuple[bytes, ...], Layout]:
    """Each set of constructor keys arranged into slots. Constructors with the same keys share a layout, so one
    shaped access serves them all: each slot holds what that key holds at any of them."""
    joined: dict[tuple[bytes, ...], list[int]] = {}
    for site, keys in shape_keys.items():
        kinds = joined.setdefault(keys, [0] * len(keys))
        for i, held in enumerate(contents[site]):
            kinds[i] |= held
    return {keys: arrange(keys, tuple(slot_kind(held) for held in kinds)) for keys, kinds in joined.items()}
