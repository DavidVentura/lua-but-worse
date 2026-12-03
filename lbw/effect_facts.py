from dataclasses import dataclass
from typing import Callable

from . import ir
from .lattice import BITWISE, OPERATOR_METAMETHODS, TypeSummaries, UNARY_METAMETHODS
from .resolve import GlobalRef, Var


@dataclass(frozen=True)
class Parameter:
    index: int


@dataclass(frozen=True)
class GlobalTable:
    binding: GlobalRef


@dataclass(frozen=True)
class CapturedTable:
    var: Var


@dataclass(frozen=True)
class FreshTable:
    site: int


@dataclass(frozen=True)
class UnknownTable:
    pass


TableOrigin = Parameter | GlobalTable | CapturedTable | FreshTable | UnknownTable
Origins = frozenset[TableOrigin]
UNKNOWN_TABLE = UnknownTable()


@dataclass(frozen=True)
class Effects:
    global_reads: frozenset[GlobalRef] = frozenset()
    global_writes: frozenset[GlobalRef] = frozenset()
    captured_reads: frozenset[Var] = frozenset()
    captured_writes: frozenset[Var] = frozenset()
    table_reads: Origins = frozenset()
    table_writes: Origins = frozenset()
    # the writes among those that can reach integer keys, the part all() walks; a field write by name can't
    array_writes: Origins = frozenset()
    callbacks: bool = False
    suspends: bool = False
    unknown: bool = False
    external: bool = False
    allocates: bool = False
    may_error: bool = False

    @property
    def invalidates_all_bindings(self) -> bool:
        return self.callbacks or self.suspends or self.unknown

    @property
    def preserves_values(self) -> bool:
        return not (self.invalidates_all_bindings or self.global_writes or self.captured_writes
                    or any(not isinstance(origin, FreshTable) for origin in self.table_writes))

    def join(self, other: "Effects") -> "Effects":
        return Effects(
            global_reads=self.global_reads | other.global_reads, global_writes=self.global_writes | other.global_writes,
            captured_reads=self.captured_reads | other.captured_reads,
            captured_writes=self.captured_writes | other.captured_writes,
            table_reads=self.table_reads | other.table_reads, table_writes=self.table_writes | other.table_writes,
            array_writes=self.array_writes | other.array_writes,
            callbacks=self.callbacks or other.callbacks, suspends=self.suspends or other.suspends,
            unknown=self.unknown or other.unknown, external=self.external or other.external,
            allocates=self.allocates or other.allocates, may_error=self.may_error or other.may_error)


def custom_iteration(kind: ir.IteratorKind, summaries: TypeSummaries) -> bool:
    """Whether a pairs or ipairs loop may iterate with what the table's __pairs or __ipairs gave instead."""
    return kind == ir.IteratorKind.PAIRS and summaries.may_define("__pairs") \
        or kind == ir.IteratorKind.IPAIRS and summaries.may_define("__ipairs")


def operator_may_invoke(op: ir.Compute, summaries: TypeSummaries) -> bool:
    """Whether an operator may call a metamethod, whatever its operands; bitwise ones never do in pico-8."""
    operator = op.operator.value
    names = (UNARY_METAMETHODS if len(op.inputs) == 1 else OPERATOR_METAMETHODS).get(operator, ())
    return bool(names) and operator not in BITWISE and operator != "~" and summaries.may_define(*names)


def runs_code(op, summaries: TypeSummaries, invokes: Callable[[ir.Compute], bool]) -> bool:
    """Whether an operation other than a call may run the cart's own code; `invokes` answers for operators, as
    precisely as its caller knows the operand types."""
    match op:
        case ir.Compute():
            return invokes(op)
        case ir.LoadIndex(_, _, _, mode):
            return mode == ir.IndexMode.LUA and summaries.may_call_index()
        case ir.StoreIndex(_, _, _, mode):
            return mode == ir.IndexMode.LUA and summaries.may_define("__newindex")
        case ir.IteratorState(_, kind, _):
            return custom_iteration(kind, summaries)
        case ir.IteratorNext(_, kind, _, _, invokes_equality, _):
            return custom_iteration(kind, summaries) or invokes_equality and summaries.may_define("__eq")
    return False


VALUE_BUILTINS = frozenset({
    "flr", "ceil", "abs", "sgn", "min", "max", "mid", "sqrt", "sin", "cos", "atan2",
    "band", "bor", "bxor", "bnot", "shl", "shr", "lshr", "rotl", "rotr",
    "tonum", "type", "assert", "rawequal", "select", "__internal_debug_assert_eq",
})
READ_BUILTINS = frozenset({"count", "next", "rawget", "rawlen", "getmetatable", "unpack", "inext"})
ALLOCATING_BUILTINS = frozenset({"tostring", "tostr", "sub", "chr", "ord", "split", "pack", "cocreate",
                                "all", "pairs", "ipairs"})
EXTERNAL_BUILTINS = frozenset({
    "printh", "srand", "rnd", "costatus", "__internal_debug_tables_used", "__internal_debug_str_used",
    "btn", "btnp", "camera", "cartdata", "circ", "circfill", "clip", "cls", "color", "cstore", "cursor",
    "dget", "dset", "fget", "fillp", "fset", "line", "ls", "map", "memcpy", "memset", "mget", "mset",
    "music", "oval", "ovalfill", "pal", "palt", "peek", "peek2", "peek4", "pget", "poke", "poke2",
    "poke4", "print", "pset", "rect", "rectfill", "reload", "reset", "rrect", "rrectfill", "sfx", "sget",
    "spr", "sset", "sspr", "stat", "tline", "t", "time",
})


def builtin_effects(name: str, summaries: TypeSummaries) -> Effects:
    if name in VALUE_BUILTINS:
        return Effects(may_error=True)
    if name in READ_BUILTINS:
        # count compares with ==, which can call __eq
        return Effects(table_reads=frozenset({Parameter(0)}), may_error=True,
                       callbacks=name == "count" and summaries.may_define("__eq"))
    if name in ALLOCATING_BUILTINS:
        return Effects(table_reads=frozenset({Parameter(0)}), allocates=True, may_error=True,
                       callbacks=name in ir.ITERATORS and custom_iteration(ir.ITERATORS[name], summaries))
    if name in EXTERNAL_BUILTINS:
        return Effects(external=True, may_error=True,
                       table_reads=frozenset({Parameter(0)}) if name == "rnd" else frozenset())
    if name in ("add", "del", "deli", "rawset", "setmetatable"):
        return Effects(table_reads=frozenset({Parameter(0)}), table_writes=frozenset({Parameter(0)}),
                       array_writes=frozenset() if name == "setmetatable" else frozenset({Parameter(0)}),
                       callbacks=name == "del" and summaries.may_define("__eq"), may_error=True)
    if name == "yield":
        return Effects(suspends=True, may_error=True)
    if name in ("foreach", "coresume", "menuitem", "load", "run", "flip", "extcmd"):
        return Effects(callbacks=True, suspends=name in ("coresume", "flip"), external=True, may_error=True)
    return Effects(unknown=True, may_error=True)
