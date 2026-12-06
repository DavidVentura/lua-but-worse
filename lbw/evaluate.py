"""Calls of the runtime's builtins on constants, worked out at compile time by the runtime itself: rt/ linked with
evaluate.c into a library the compiler loads, so a folded call gives exactly what the cart would have computed."""
import ctypes
import hashlib
import os
import subprocess
from dataclasses import dataclass
from enum import IntEnum
from pathlib import Path
from typing import Union

from .slots import SlotKind

ROOT = Path(__file__).resolve().parent.parent
SOURCES = (ROOT / "rt" / "rt.c", ROOT / "rt" / "builtins.c", ROOT / "fix32.c", Path(__file__).with_name("evaluate.c"))
HEADERS = (ROOT / "rt" / "rt.h", ROOT / "rt" / "builtins.h", ROOT / "rt" / "cart.h", ROOT / "fix32.h")
COMPILE = ("gcc", "-std=gnu11", "-O1", "-fPIC", "-shared", f"-I{ROOT / 'rt'}", f"-I{ROOT}")


@dataclass(frozen=True)
class FoldedTable:
    """A table a builtin gave, by value: its elements from 1 up to the first nil, then its other entries in the order
    the runtime iterates them."""
    array: tuple["Folded", ...]
    hash: tuple[tuple["Folded", "Folded"], ...]


# nil, a boolean, a number's fix32 bits, a string's bytes, or a table of those
Folded = Union[None, bool, int, bytes, FoldedTable]


@dataclass(frozen=True)
class Evaluation:
    """What a folded call of a cart function gives, and the console calls it made on the way, in order: each the
    console function's name and its arguments."""
    results: tuple[Folded, ...]
    console: tuple[tuple[str, tuple[Folded, ...]], ...]


class _Tag(IntEnum):
    NIL = 0
    BOOL = 1
    NUM = 2
    LOCAL_TAB = 3
    STR = 4
    TAB = 5
    FUN = 6
    THREAD = 7


class _Payload(ctypes.Union):
    _fields_ = [("bits", ctypes.c_int32), ("b", ctypes.c_uint32), ("local", ctypes.c_void_p)]


class _Parts(ctypes.Structure):
    _anonymous_ = ("payload",)
    _fields_ = [("tag", ctypes.c_uint32), ("payload", _Payload)]


class _Value(ctypes.Union):
    """rt_value, laid out as the host's compiler lays it out."""
    _anonymous_ = ("parts",)
    _fields_ = [("parts", _Parts), ("word", ctypes.c_uint64)]


class _Unreadable(Exception):
    """A result the compiler can't write as constants: a function, a coroutine, a table with a metatable, or a
    table reached twice, whose identity a copy would lose."""


class Evaluator:
    def __init__(self, library: ctypes.CDLL, cache: Path):
        self.lib = library
        # where what the evaluator builds besides itself is kept: the carts it folds calls of
        self.cache = cache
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
        library.rt_array_begin.restype = ctypes.POINTER(_Value)
        library.rt_array_begin.argtypes = [ctypes.c_uint16, ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(_Value)]
        library.rt_setindex.argtypes = [_Value, _Value, _Value]
        library.rt_num_slow.restype = ctypes.c_int32
        library.rt_num_slow.argtypes = [_Value, ctypes.c_int32]

    def call(self, symbol: str, args: tuple[Folded, ...]) -> tuple[Folded, ...] | None:
        """Every result of the builtin with C symbol `symbol` on `args`, or None when the call errors or gives
        something that isn't constant data."""
        return self.results(lambda values, count: self.evaluate(symbol, values, count), args)

    def call_function(self, function: _Value, args: tuple[Folded, ...], console: tuple[str, ...]) -> Evaluation | None:
        """The same for a cart's function, a value its compiled code made in this runtime, with the console calls
        it made: lbw_record's `which` is the index of each in `console`."""
        def run(values, count):
            results, given = ctypes.POINTER(_Value)(), ctypes.c_uint16()
            if not self.lib.lbw_evaluate_function(function, values, count, ctypes.byref(results), ctypes.byref(given)):
                return None
            return self.hold(results, given)
        self.lib.lbw_log_clear()
        results = self.results(run, args)
        calls = self.recorded(console)
        self.lib.lbw_log_clear()
        if results is None or calls is None:
            return None
        return Evaluation(results, calls)

    def recorded(self, console: tuple[str, ...]) -> tuple[tuple[str, tuple[Folded, ...]], ...] | None:
        calls = []
        for i in range(self.lib.lbw_log_count()):
            which, count = ctypes.c_uint8(), ctypes.c_uint16()
            args = self.lib.lbw_log_call(i, ctypes.byref(which), ctypes.byref(count))
            try:
                calls.append((console[which.value], tuple(self.read(args[j], set()) for j in range(count.value))))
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

    def results(self, run, args: tuple[Folded, ...]) -> tuple[Folded, ...] | None:
        values = (_Value * max(len(args), 1))()
        for i, arg in enumerate(args):
            values[i] = self.make(arg)
        results = run(values, len(args))
        for i in range(len(args)):
            self.lib.lbw_drop(values[i])
        if results is None:
            return None
        try:
            return tuple(self.read(value, set()) for value in results)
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
        bits = self.lib.rt_num_slow(value, default)
        self.lib.lbw_drop(value)
        return bits

    def evaluate(self, symbol: str, values, count: int) -> list[_Value] | None:
        # the results are held apart from the runtime's buffer, which reading a table calls into again
        results, given = ctypes.POINTER(_Value)(), ctypes.c_uint16()
        if not self.lib.lbw_evaluate(ctypes.cast(getattr(self.lib, symbol), ctypes.c_void_p), values, count,
                                     ctypes.byref(results), ctypes.byref(given)):
            return None
        return self.hold(results, given)

    def hold(self, results, given) -> list[_Value]:
        held = []
        for i in range(given.value):
            value = _Value()
            ctypes.memmove(ctypes.byref(value), ctypes.byref(results[i]), ctypes.sizeof(_Value))
            self.lib.lbw_hold(value)
            held.append(value)
        self.lib.lbw_release(results, given)
        return held

    def make(self, folded: Folded) -> _Value:
        """An owned runtime value for `folded`."""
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
            return self.lib.rt_str_new(folded, len(folded))
        assert isinstance(folded, FoldedTable), folded
        elements = self.lib.rt_array_begin(len(folded.array), SlotKind.BOXED.value, None, ctypes.byref(value))
        # the table takes the references made for its elements
        for i, element in enumerate(folded.array):
            elements[i] = self.make(element)
        for key, item in folded.hash:
            k, v = self.make(key), self.make(item)
            self.lib.rt_setindex(value, k, v)
            self.lib.lbw_drop(k)
            self.lib.lbw_drop(v)
        return value

    def read(self, value: _Value, seen: set[int]) -> Folded:
        match value.tag:
            case _Tag.NIL:
                return None
            case _Tag.BOOL:
                return value.b != 0
            case _Tag.NUM:
                return value.bits
            case _Tag.STR:
                return bytes(self.lib.rt_str_data(value)[:self.lib.rt_str_len(value)])
            case _Tag.TAB:
                return self.read_table(value, seen)
        raise _Unreadable(value.tag)

    def read_table(self, table: _Value, seen: set[int]) -> FoldedTable:
        if value_key(table) in seen:
            raise _Unreadable("a table reached twice")
        seen.add(value_key(table))
        metatable = self.evaluate("rt_bi_getmetatable", (_Value * 1)(table), 1)
        if metatable is None or any(m.tag != _Tag.NIL for m in metatable):
            raise _Unreadable("a metatable")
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
            pairs = [(self.read(k, seen), self.read(v, seen)) for k, v in entries]
        finally:
            for k, v in entries:
                self.lib.lbw_drop(k)
                self.lib.lbw_drop(v)
        positions = {k: v for k, v in pairs if type(k) is int}
        length = 0
        while (length + 1) << 16 in positions:
            length += 1
        array = tuple(positions[(i + 1) << 16] for i in range(length))
        rest = tuple((k, v) for k, v in pairs if not (type(k) is int and 0 < k <= length << 16 and k & 0xFFFF == 0))
        return FoldedTable(array, rest)


@dataclass(frozen=True)
class LoadedCart:
    evaluator: Evaluator
    globals: object     # its G
    console: tuple[str, ...]    # the console functions it records calls of, by the index it records them with

    def call(self, index: int, args: tuple[Folded, ...]) -> Evaluation | None:
        """Calling the function in global `index` on `args`, as Evaluator.call_function gives it."""
        return self.evaluator.call_function(self.globals[index], args, self.console)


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
