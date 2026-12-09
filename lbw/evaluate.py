"""Calls of the runtime's builtins on constants, worked out at compile time by the runtime itself: rt/ linked with
evaluate.c into a library the compiler loads, so a folded call gives exactly what the cart would have computed."""
import ctypes
import hashlib
import os
import subprocess
from dataclasses import dataclass
from enum import Enum, IntEnum, auto
from pathlib import Path
from typing import Callable, Optional, Union

from .slots import Kept, SlotKind

ROOT = Path(__file__).resolve().parent.parent
SOURCES = (ROOT / "rt" / "rt.c", ROOT / "rt" / "builtins.c", ROOT / "fix32.c", Path(__file__).with_name("evaluate.c"))
HEADERS = (ROOT / "rt" / "rt.h", ROOT / "rt" / "builtins.h", ROOT / "rt" / "cart.h", ROOT / "rt" / "slot_kinds.h",
           ROOT / "fix32.h")
COMPILE = ("gcc", "-std=gnu11", "-O1", "-fPIC", "-shared", f"-I{ROOT / 'rt'}", f"-I{ROOT}")


@dataclass(frozen=True)
class LuaSizes:
    """The sizes Lua 5.2 gives a table's parts, which pico-8's # depends on once the table has holes: its array part's
    and its hash part's nodes, 0 for none (rt_keep_sizes)."""
    array: int
    nodes: int


def _floating_byte(n: int) -> int:
    """n rounded up to what Lua's luaO_int2fb keeps of a size in a byte, as luaO_fb2int gives it back."""
    shift = 0
    if n < 8:
        return n
    while n >= 0x10:
        n = (n + 1) >> 1
        shift += 1
    return n << shift


def _node_count(n: int) -> int:
    """The nodes Lua's hash part has for n keys: the power of two at least n, none for none."""
    return 0 if n == 0 else 1 << (n - 1).bit_length()


def constructor_sizes(listed: int, keyed: int) -> LuaSizes:
    """The sizes Lua's OP_NEWTABLE gives a constructor of `listed` positional values, not counting a trailing call
    or ... that gives several, and `keyed` others."""
    return LuaSizes(_floating_byte(listed), _node_count(_floating_byte(keyed)))


@dataclass(frozen=True)
class FoldedTable:
    """A table a builtin gave, by value: its elements from 1 up to the first nil, then its other entries in the order
    the runtime iterates them, and Lua's sizes for it."""
    array: tuple["Folded", ...]
    hash: tuple[tuple["Folded", "Folded"], ...]
    sizes: LuaSizes


# nil, a boolean, a number's fix32 bits, a string's bytes, or a table of those
Scalar = Union[None, bool, int, bytes]
Folded = Union[Scalar, FoldedTable]


@dataclass(frozen=True)
class Evaluation:
    """What a folded call of a cart function gives, and the console calls it made on the way, in order: each the
    console function's name and its arguments."""
    results: tuple[Folded, ...]
    console: tuple[tuple[str, tuple[Folded, ...]], ...]


class _Tag(IntEnum):
    """The runtime's rt_type, a tag's low bits, which for nil, booleans and numbers are the whole tag."""
    NIL = 0
    BOOL = 1
    NUM = 2
    THREAD = 3
    STR = 4
    TAB = 5
    FUN = 6


_TYPE_MASK = 7


class _Payload(ctypes.Union):
    _fields_ = [("bits", ctypes.c_int32), ("b", ctypes.c_uint32), ("local", ctypes.c_void_p)]


class _Parts(ctypes.Structure):
    _anonymous_ = ("payload",)
    _fields_ = [("tag", ctypes.c_uint32), ("payload", _Payload)]


class _Value(ctypes.Union):
    """rt_value, laid out as the host's compiler lays it out."""
    _anonymous_ = ("parts",)
    _fields_ = [("parts", _Parts), ("word", ctypes.c_uint64)]
    # the fields ctypes makes of _fields_, which mypy can't see
    tag: int
    bits: int
    b: int


_Values = ctypes.Array[_Value]
# a call into the runtime, given its arguments and their count: its results, or None when it errors
_Run = Callable[[_Values, int], Optional[list[_Value]]]


class _Unreadable(Exception):
    """A result the compiler can't write as constants: a function, a coroutine, a table with a metatable, a table
    within itself, or a table reached twice where the compiler would copy it."""


@dataclass(frozen=True)
class _Making:
    """The tables made for FoldedTables reached twice, made once: each one's runtime value and what it was made
    from, by the FoldedTable's id."""
    values: dict[int, _Value]
    tables: dict[int, FoldedTable]


class Sharing(Enum):
    # a table reached twice is refused: what reads the results builds each place's table apart
    REFUSED = auto()
    # a table reached twice is the one FoldedTable, which what reads the results builds once
    KEPT = auto()


class _Reading:
    """What reading the values one call left reads each table as, and the tables the call was given: each reads as
    the FoldedTable it was made from while it holds what it was given."""

    def __init__(self, sharing: Sharing, given: dict[int, tuple[FoldedTable, bool]]):
        self.sharing = sharing
        self.done: dict[int, FoldedTable] = {}
        self.open: set[int] = set()
        # a given table's handle -> what it was made from, and whether the call may change what it holds
        self.given = given


@dataclass(frozen=True)
class Globals:
    """The globals whose values a folded call changed: each one's index in G and what it left there."""
    written: dict[int, "Folded"]


class Evaluator:
    def __init__(self, library: ctypes.CDLL, cache: Path):
        self.lib = library
        # where what the evaluator builds besides itself is kept: the carts it folds calls of
        self.cache = cache
        # calls of a cart's functions whose fold ran out of time or crashed: what a compile gives then depends on the
        # machine it ran on as well as on the cart
        self.unanswered_folds = 0
        library.lbw_evaluate.restype = ctypes.c_bool
        library.lbw_evaluate.argtypes = [ctypes.c_void_p, ctypes.POINTER(_Value), ctypes.c_uint16,
                                         ctypes.POINTER(ctypes.POINTER(_Value)), ctypes.POINTER(ctypes.c_uint16)]
        library.lbw_evaluate_function.restype = ctypes.c_bool
        library.lbw_evaluate_function.argtypes = [_Value, ctypes.POINTER(_Value), ctypes.c_uint16,
                                                  ctypes.POINTER(ctypes.POINTER(_Value)),
                                                  ctypes.POINTER(ctypes.c_uint16)]
        library.lbw_run.restype = ctypes.c_bool
        library.lbw_log_count.restype = ctypes.c_uint16
        library.lbw_log_call.restype = ctypes.POINTER(_Value)
        library.lbw_log_call.argtypes = [ctypes.c_uint16, ctypes.POINTER(ctypes.c_uint8), ctypes.POINTER(ctypes.c_uint16)]
        library.lbw_run.argtypes = [ctypes.c_void_p]
        library.lbw_release.argtypes = [ctypes.POINTER(_Value), ctypes.c_uint16]
        library.lbw_hold.argtypes = [_Value]
        library.lbw_drop.argtypes = [_Value]
        library.rt_str_new.restype = _Value
        library.rt_str_new.argtypes = [ctypes.c_char_p, ctypes.c_uint16]
        library.rt_str_data.restype = ctypes.POINTER(ctypes.c_uint8)
        library.rt_str_data.argtypes = [_Value]
        library.rt_str_len.restype = ctypes.c_uint16
        library.rt_str_len.argtypes = [_Value]
        library.rt_array_new.restype = ctypes.POINTER(_Value)
        library.rt_array_new.argtypes = [ctypes.c_uint16, ctypes.c_int, ctypes.c_int, ctypes.POINTER(_Value)]
        library.rt_setindex.argtypes = [_Value, _Value, _Value]
        library.rt_keep_sizes.argtypes = [_Value, ctypes.c_uint16, ctypes.c_uint16]
        library.rt_table_sizes.restype = ctypes.c_bool
        library.rt_table_sizes.argtypes = [_Value, ctypes.POINTER(ctypes.c_bool), ctypes.POINTER(ctypes.c_uint16),
                                           ctypes.POINTER(ctypes.c_uint16)]
        library.rt_num_slow.restype = ctypes.c_int32
        library.rt_num_slow.argtypes = [_Value, ctypes.c_int32]
        # strings and closures start with a cart's, here those of a cart that has none
        library.lbw_start()

    def call(self, symbol: str, args: tuple[Folded, ...]) -> tuple[Folded, ...] | None:
        """Every result of the builtin with C symbol `symbol` on `args`, or None when the call errors or gives
        something that isn't constant data."""
        return self.results(lambda values, count: self.evaluate(symbol, values, count), args,
                            _Reading(Sharing.REFUSED, {}))

    def call_function(self, function: _Value, args: tuple[Folded, ...], console: tuple[str, ...]) -> Evaluation | None:
        """The same for a cart's function, a value its compiled code made in this runtime, with the console calls
        it made: lbw_record's `which` is the index of each in `console`."""
        def run(values: _Values, count: int) -> Optional[list[_Value]]:
            results, given = ctypes.POINTER(_Value)(), ctypes.c_uint16()
            if not self.lib.lbw_evaluate_function(function, values, count, ctypes.byref(results), ctypes.byref(given)):
                return None
            return self.hold(results, given)
        return self.evaluation(run, args, console, _Reading(Sharing.REFUSED, {}))

    def call_with_globals(self, function: _Value, args: tuple[Folded, ...], console: tuple[str, ...],
                          globals_: "ctypes._Pointer[_Value]", given: dict[int, Folded],
                          changing: frozenset[int]) -> tuple[Evaluation, Globals] | None:
        """The same, with each global at an index in `given` first set to its value there, and what the call left
        in them: the tables it was given may change only where they are the values of the globals in `changing`,
        and a table reached from several places is one FoldedTable."""
        making = _Making({}, {})
        for index, value in given.items():
            old = _Value()
            ctypes.memmove(ctypes.byref(old), ctypes.byref(globals_[index]), ctypes.sizeof(_Value))
            globals_[index] = self.make(value, making)
            self.lib.lbw_drop(old)
        changeable = {id(given[index]) for index in changing if isinstance(given.get(index), FoldedTable)}
        reading = _Reading(Sharing.KEPT, {value_key(made): (making.tables[key], key in changeable)
                                          for key, made in making.values.items()})

        def run(values: _Values, count: int) -> Optional[list[_Value]]:
            results, returned = ctypes.POINTER(_Value)(), ctypes.c_uint16()
            if not self.lib.lbw_evaluate_function(function, values, count, ctypes.byref(results), ctypes.byref(returned)):
                return None
            return self.hold(results, returned)
        evaluation = self.evaluation(run, args, console, reading)
        if evaluation is None:
            return None
        written: dict[int, Folded] = {}
        try:
            for index, value in given.items():
                left = self.read(globals_[index], reading)
                if not same(left, value):
                    written[index] = left
        except _Unreadable:
            return None
        return evaluation, Globals(written)

    def evaluation(self, run: _Run, args: tuple[Folded, ...], console: tuple[str, ...],
                   reading: _Reading) -> Evaluation | None:
        self.lib.lbw_log_clear()
        results = self.results(run, args, reading)
        calls = self.recorded(console, reading)
        self.lib.lbw_log_clear()
        if results is None or calls is None:
            return None
        return Evaluation(results, calls)

    def recorded(self, console: tuple[str, ...], reading: _Reading) -> tuple[tuple[str, tuple[Folded, ...]], ...] | None:
        calls: list[tuple[str, tuple[Folded, ...]]] = []
        for i in range(self.lib.lbw_log_count()):
            which, count = ctypes.c_uint8(), ctypes.c_uint16()
            args = self.lib.lbw_log_call(i, ctypes.byref(which), ctypes.byref(count))
            try:
                calls.append((console[which.value], tuple(self.read(args[j], reading) for j in range(count.value))))
            except _Unreadable:
                return None
        return tuple(calls)

    def load_cart(self, library: Path, globals_accessor: str, start: str, console: tuple[str, ...]) -> "LoadedCart":
        """A cart compiled to be folded, loaded into this runtime, emptied of everything else as a cart starting on
        the console finds it, with its top-level code run."""
        lib = ctypes.CDLL(str(library))
        getattr(lib, globals_accessor).restype = ctypes.POINTER(_Value)
        # a cart's constant strings must be the runtime's first
        self.lib.rt_reset()
        if not self.lib.lbw_run(ctypes.cast(getattr(lib, start), ctypes.c_void_p)):
            raise RuntimeError(f"{library}: the top-level code of a cart of function definitions failed")
        return LoadedCart(self, getattr(lib, globals_accessor)(), console)

    def results(self, run: _Run, args: tuple[Folded, ...], reading: _Reading) -> tuple[Folded, ...] | None:
        values = (_Value * max(len(args), 1))()
        for i, arg in enumerate(args):
            values[i] = self.make(arg)
        results = run(values, len(args))
        for i in range(len(args)):
            self.lib.lbw_drop(values[i])
        if results is None:
            return None
        try:
            return tuple(self.read(value, reading) for value in results)
        except _Unreadable:
            return None
        finally:
            for value in results:
                self.lib.lbw_drop(value)

    def number(self, constant: None | bool | int | bytes, default: int) -> int:
        """The fix32 bits a builtin reads for a number argument given `constant`: rt_num_value with `default`."""
        if type(constant) is int:
            return constant
        value = self.make(constant)
        bits: int = self.lib.rt_num_slow(value, default)
        self.lib.lbw_drop(value)
        return bits

    def evaluate(self, symbol: str, values: _Values, count: int) -> list[_Value] | None:
        # the results are held apart from the runtime's buffer, which reading a table calls into again
        results, given = ctypes.POINTER(_Value)(), ctypes.c_uint16()
        if not self.lib.lbw_evaluate(ctypes.cast(getattr(self.lib, symbol), ctypes.c_void_p), values, count,
                                     ctypes.byref(results), ctypes.byref(given)):
            return None
        return self.hold(results, given)

    def hold(self, results: "ctypes._Pointer[_Value]", given: ctypes.c_uint16) -> list[_Value]:
        held = []
        for i in range(given.value):
            value = _Value()
            ctypes.memmove(ctypes.byref(value), ctypes.byref(results[i]), ctypes.sizeof(_Value))
            self.lib.lbw_hold(value)
            held.append(value)
        self.lib.lbw_release(results, given)
        return held

    def make(self, folded: Folded, making: Optional[_Making] = None) -> _Value:
        """An owned runtime value for `folded`; with `making`, a FoldedTable reached twice is the one table, and
        `making` keeps each table made and what it was made from."""
        value = _Value()
        if folded is None:
            return value
        if type(folded) is bool:
            value.tag, value.b = _Tag.BOOL, int(folded)
            return value
        if type(folded) is int:
            value.tag, value.bits = _Tag.NUM, folded
            return value
        if type(folded) is bytes:
            string: _Value = self.lib.rt_str_new(folded, len(folded))
            return string
        assert isinstance(folded, FoldedTable), folded
        if making is not None and id(folded) in making.values:
            ctypes.memmove(ctypes.byref(value), ctypes.byref(making.values[id(folded)]), ctypes.sizeof(_Value))
            self.lib.lbw_hold(value)
            return value
        boxed = Kept.of(SlotKind.BOXED)
        elements = self.lib.rt_array_new(len(folded.array), boxed.kind.facts.number, boxed.counting.number,
                                         ctypes.byref(value))
        if making is not None:
            making.values[id(folded)] = value
            making.tables[id(folded)] = folded
        # the table takes the references made for its elements
        for i, element in enumerate(folded.array):
            elements[i] = self.make(element, making)
        self.lib.rt_keep_sizes(value, folded.sizes.array, folded.sizes.nodes)
        for key, item in folded.hash:
            k, v = self.make(key, making), self.make(item, making)
            self.lib.rt_setindex(value, k, v)
            self.lib.lbw_drop(k)
            self.lib.lbw_drop(v)
        return value

    def read(self, value: _Value, reading: _Reading) -> Folded:
        match value.tag & _TYPE_MASK:
            case _Tag.NIL:
                return None
            case _Tag.BOOL:
                return value.b != 0
            case _Tag.NUM:
                return value.bits
            case _Tag.STR:
                return bytes(self.lib.rt_str_data(value)[:self.lib.rt_str_len(value)])
            case _Tag.TAB:
                return self.read_table(value, reading)
        raise _Unreadable(value.tag)

    def read_table(self, table: _Value, reading: _Reading) -> FoldedTable:
        handle = value_key(table)
        if handle in reading.done:
            if reading.sharing == Sharing.REFUSED:
                raise _Unreadable("a table reached twice")
            return reading.done[handle]
        if handle in reading.open:
            raise _Unreadable("a table within itself")
        reading.open.add(handle)
        metatable = self.evaluate("rt_bi_getmetatable", (_Value * 1)(table), 1)
        if metatable is None or any(m.tag != _Tag.NIL for m in metatable):
            raise _Unreadable("a metatable")
        # next() can't walk past an element at position 32768, whose key -32768 it looks up in the hash part, as no
        # key reaches that position; nor could a folded table stand for it
        last_key = _Value()
        last_key.tag, last_key.bits = _Tag.NUM, 32767 << 16
        past = self.evaluate("rt_bi_inext", (_Value * 2)(table, last_key), 2)
        assert past is not None, "inext of a table the runtime gave failed"
        for value in past:
            self.lib.lbw_drop(value)
        if len(past) > 1:
            raise _Unreadable("an element at position 32768, which no key reaches")
        entries = []
        key = _Value()
        try:
            while True:
                step = self.evaluate("rt_bi_next", (_Value * 2)(table, key), 2)
                assert step is not None, "next of a table the runtime gave failed"
                if not step or step[0].tag == _Tag.NIL:
                    break
                entries.append((step[0], step[1] if len(step) > 1 else _Value()))
                key = step[0]
            pairs = [(self.read(k, reading), self.read(v, reading)) for k, v in entries]
        finally:
            for k, v in entries:
                self.lib.lbw_drop(k)
                self.lib.lbw_drop(v)
        clean, array_size, nodes = ctypes.c_bool(), ctypes.c_uint16(), ctypes.c_uint16()
        kept = self.lib.rt_table_sizes(table, ctypes.byref(clean), ctypes.byref(array_size), ctypes.byref(nodes))
        # the evaluator builds every table keeping Lua's sizes
        assert kept, "a table the evaluator built keeping no sizes of Lua's"
        if not clean.value:
            # its dead keys would take nodes in pico-8 that a table built of what it holds doesn't
            raise _Unreadable("a table with keys set to nil since Lua last sized it")
        positions = {k: v for k, v in pairs if type(k) is int}
        length = 0
        while (length + 1) << 16 in positions:
            length += 1
        array = tuple(positions[(i + 1) << 16] for i in range(length))
        rest = tuple((k, v) for k, v in pairs if not (type(k) is int and 0 < k <= length << 16 and k & 0xFFFF == 0))
        found = FoldedTable(array, rest, LuaSizes(array_size.value, nodes.value))
        reading.open.discard(handle)
        if handle in reading.given:
            original, changes = reading.given[handle]
            if same(found, original):
                found = original
            elif not changes:
                raise _Unreadable("a table the call was given, and something else may hold, changed")
        reading.done[handle] = found
        return found


@dataclass(frozen=True)
class LoadedCart:
    evaluator: Evaluator
    globals: "ctypes._Pointer[_Value]"     # its G
    console: tuple[str, ...]    # the console functions it records calls of, by the index it records them with

    def call(self, index: int, args: tuple[Folded, ...]) -> Evaluation | None:
        """Calling the function in global `index` on `args`, as Evaluator.call_function gives it."""
        return self.evaluator.call_function(self.globals[index], args, self.console)

    def call_with_globals(self, index: int, args: tuple[Folded, ...], given: dict[int, Folded],
                          changing: frozenset[int]) -> tuple[Evaluation, Globals] | None:
        """The same with the globals `given`, as Evaluator.call_with_globals gives it."""
        return self.evaluator.call_with_globals(self.globals[index], args, self.console, self.globals, given, changing)


def same(left: Folded, right: Folded) -> bool:
    """Whether two values are the same to the cart: scalars of one kind and value, or tables whose entries are,
    with any table within them the very same one."""
    if not (isinstance(left, FoldedTable) and isinstance(right, FoldedTable)):
        return same_item(left, right)
    if left is right:
        return True
    if len(left.array) != len(right.array) or len(left.hash) != len(right.hash) or left.sizes != right.sizes:
        return False
    if not all(same_item(item, other) for item, other in zip(left.array, right.array)):
        return False
    # a table made again from what was read may iterate its keys in another order
    entries = {item_key(k): v for k, v in right.hash}
    return all(item_key(k) in entries and same_item(v, entries[item_key(k)]) for k, v in left.hash)


def item_key(item: Folded) -> tuple[object, object]:
    return ("table", id(item)) if isinstance(item, FoldedTable) else (type(item), item)


def same_item(left: Folded, right: Folded) -> bool:
    if isinstance(left, FoldedTable) or isinstance(right, FoldedTable):
        return left is right
    # Python takes 0 for False
    return type(left) is type(right) and left == right


def value_key(table: _Value) -> int:
    # a heap table's handle: the runtime gives the compiler no table in a frame's storage
    return table.b


def evaluator_cache() -> Path:
    return Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "lbw"


def load_evaluator(cache: Path) -> Evaluator:
    """The evaluator for this runtime, built into `cache` the first time it's asked for and kept by a digest of
    everything it's built from."""
    digest = hashlib.sha256(" ".join(COMPILE).encode())
    for path in SOURCES + HEADERS:
        digest.update(path.read_bytes())
    library = cache / f"lbw-evaluate-{digest.hexdigest()[:16]}.so"
    if not library.exists():
        cache.mkdir(parents=True, exist_ok=True)
        # parallel compilers each build their own and the last one in wins, whole
        partial = cache / f"{library.name}.{os.getpid()}.partial"
        subprocess.run([*COMPILE, *map(str, SOURCES), "-lm", "-o", str(partial)], check=True, capture_output=True,
                       text=True)
        os.replace(partial, library)
    # global, so the carts it folds calls of, loaded after it, take their runtime from it
    return Evaluator(ctypes.CDLL(str(library), mode=ctypes.RTLD_GLOBAL), cache)
