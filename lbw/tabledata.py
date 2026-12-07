"""Tables whose every entry the compiler worked out, built from the cart's data rather than by code.

A run of such tables is described in bytes that rt_tables_from_data (rt.c) reads: each table's slots or elements in
the order the runtime keeps them, each as compactly as its kind allows, so building them costs about the size of
what they hold, with the tables they hold named by their place in the run. Counts, string handles and references are
LEB128; a number is LEB128 too, of its integer part when it has no fraction and else of its bits."""
from dataclasses import dataclass
from enum import IntEnum
from typing import Optional, Union

from .evaluate import LuaSizes
from .slots import Handle, Kept, Layout, Repr, SlotKind


@dataclass(frozen=True)
class StringConstant:
    """A cart constant string, by its handle."""
    handle: int


@dataclass(frozen=True)
class TableRef:
    """A table of the run, by its place among the run's tables, then among the tables the run is given."""
    index: int


Item = Union[None, bool, int, StringConstant, TableRef]


@dataclass(frozen=True)
class Shaped:
    """A table of a layout, by the id the cart registers it under, with the value of each of its slots in slot order."""
    layout: int
    arranged: Layout
    values: tuple[Item, ...]


@dataclass(frozen=True)
class Positional:
    """A table of only positional elements."""
    elements: Kept
    items: tuple[Item, ...]


@dataclass(frozen=True)
class Dictionary:
    """A table of no layout, made with room for `array` elements and `hash` other entries, its elements from 1 up
    those `items`."""
    elements: Kept
    array: int
    hash: int
    items: tuple[Item, ...]


@dataclass(frozen=True)
class TableData:
    begin: Union[Shaped, Positional, Dictionary]
    # the storage it is built in, by its index among those the run is given; None for the heap
    storage: Optional[int]
    # set after it begins, in order, as rawset sets them
    entries: tuple[tuple[Item, Item], ...]
    # Lua's sizes, which it keeps from when it begins (rt_keep_sizes), or None for a table that keeps none
    sizes: Optional[LuaSizes]


@dataclass(frozen=True)
class Run:
    tables: tuple[TableData, ...]
    inputs: int
    # the tables the run hands out, owned, by their index among its tables
    outputs: tuple[int, ...]


# a table's first byte: what it begins as in its low bits, then whether it is built in a storage it is given and
# whether entries follow, then the kind its array part keeps and its counting, as rt.c's DATA_* has them
class Begin(IntEnum):
    SHAPED = 0
    POSITIONAL = 1
    DICTIONARY = 2


IN_STORAGE = 1 << 2
WITH_ENTRIES = 1 << 3
ELEMENTS_SHIFT = 4
COUNTING_SHIFT = 7


class Tag(IntEnum):
    NIL = 0
    FALSE = 1
    TRUE = 2
    NUMBER = 3
    STRING = 4
    TABLE = 5


def count(n: int) -> bytes:
    assert n >= 0, n
    out = bytearray()
    while True:
        byte = n & 0x7F
        n >>= 7
        if not n:
            out.append(byte)
            return bytes(out)
        out.append(byte | 0x80)


def zigzag(n: int) -> int:
    return n << 1 if n >= 0 else (-n << 1) - 1


def number_code(bits: int) -> int:
    """A fix32 as a count: its integer part when it has no fraction, which the low bit clear says, else its bits."""
    signed = (bits + (1 << 31)) % (1 << 32) - (1 << 31)
    if signed & 0xFFFF == 0:
        return zigzag(signed >> 16) << 1
    return zigzag(signed) << 1 | 1


def item(value: Item) -> bytes:
    match value:
        case None:
            return bytes([Tag.NIL])
        case bool():
            return bytes([Tag.TRUE if value else Tag.FALSE])
        case int():
            return bytes([Tag.NUMBER]) + count(number_code(value))
        case StringConstant(handle):
            return bytes([Tag.STRING]) + count(handle)
        case TableRef(index):
            return bytes([Tag.TABLE]) + count(index)
    raise AssertionError(value)


def handle(kind: SlotKind, value: Item) -> int:
    """A handle slot's or element's value: its handle plus one, a table's its reference plus one, which the runtime
    makes the table's handle plus one; 0 for nil."""
    match kind.facts.handle, value:
        case _, None:
            return 0
        case Handle.STR, StringConstant(index):
            return index + 1
        case Handle.TAB, TableRef(index):
            return index + 1
    raise AssertionError(f"{value!r} in a slot kept for {kind.name}")


def truth(value: Item) -> int:
    assert value is None or type(value) is bool, f"{value!r} in a slot kept for booleans"
    return 0 if value is None else 2 if value else 1


def number(value: Item) -> int:
    assert type(value) is int, f"{value!r} in a slot kept for numbers"
    return number_code(value)


def kept(kind: SlotKind, value: Item) -> bytes:
    """A slot's or element's value as a slot of its kind keeps it."""
    match kind.facts.repr:
        case Repr.BOXED:
            return item(value)
        case Repr.WORD if kind == SlotKind.MAYBE_NUMBER:
            return count(0 if value is None else number(value) + 1)
        case Repr.WORD:
            return count(number(value))
        case Repr.HANDLE:
            return count(handle(kind, value))
        case Repr.BYTE:
            return bytes([truth(value)])
    raise AssertionError(kind)


def first(begin: Begin, elements: Kept, data: TableData) -> bytes:
    assert elements.kind.facts.number < 1 << COUNTING_SHIFT - ELEMENTS_SHIFT
    return bytes([begin | (IN_STORAGE if data.storage is not None else 0) | (WITH_ENTRIES if data.entries else 0)
                  | elements.kind.facts.number << ELEMENTS_SHIFT | elements.counting.number << COUNTING_SHIFT])


def table(data: TableData) -> bytes:
    storage = count(data.storage) if data.storage is not None else b""
    match data.begin:
        case Shaped(layout, arranged, values):
            # a layout's slots are in the order of their kinds, as the runtime reads them
            out = first(Begin.SHAPED, Kept.of(SlotKind.BOXED), data) + count(layout) + storage \
                + b"".join(kept(slot.kind, value) for slot, value in zip(arranged.kinds, values, strict=True))
        case Positional(elements, items):
            assert elements.kind != SlotKind.MAYBE_NUMBER
            # the runtime trims nothing: a folded array ends at its first nil
            assert items and items[-1] is not None
            out = first(Begin.POSITIONAL, elements, data) + count(len(items)) + storage \
                + b"".join(kept(elements.kind, value) for value in items)
        case Dictionary(elements, array, hash, items):
            assert elements.kind != SlotKind.MAYBE_NUMBER
            assert data.storage is None, "a table of no layout is built on the heap"
            assert len(items) <= array and None not in items
            out = first(Begin.DICTIONARY, elements, data) + count(array) + count(hash) + count(len(items)) \
                + b"".join(kept(elements.kind, value) for value in items)
        case _:
            raise AssertionError(data.begin)
    out += count(0) if data.sizes is None else count(data.sizes.array + 1) + count(data.sizes.nodes)
    if not data.entries:
        return out
    return out + count(len(data.entries)) + b"".join(item(key) + item(value) for key, value in data.entries)


def encode(run: Run) -> bytes:
    """The bytes rt_tables_from_data builds the run from."""
    assert all(0 <= index < len(run.tables) for index in run.outputs) and len(set(run.outputs)) == len(run.outputs)
    return count(len(run.tables)) + count(run.inputs) + count(len(run.outputs)) \
        + b"".join(count(index) for index in run.outputs) + b"".join(table(data) for data in run.tables)
