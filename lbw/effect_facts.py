from dataclasses import dataclass
from typing import Callable

from . import ir
from .builtin_facts import BUILTINS, Calls
from .lattice import BITWISE, OPERATOR_METAMETHODS, TypeSummaries, UNARY_METAMETHODS
from .resolve import GlobalRef, Var


@dataclass(frozen=True)
class Parameter:
    index: int


@dataclass(frozen=True)
class Reached:
    """A table reached through the fields of the one passed as parameter index."""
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


TableOrigin = Parameter | Reached | GlobalTable | CapturedTable | FreshTable | UnknownTable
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


def builtin_effects(name: str, summaries: TypeSummaries) -> Effects:
    builtin = BUILTINS.get(name)
    if builtin is None:
        return Effects(unknown=True, may_error=True)
    first = frozenset({Parameter(0)})
    match builtin.calls:
        case Calls.NEVER:
            callbacks = False
        case Calls.EQUALITY:
            callbacks = summaries.may_define("__eq")
        case Calls.ITERATION:
            callbacks = custom_iteration(ir.ITERATORS[name], summaries)
        case Calls.ALWAYS:
            callbacks = True
    return Effects(table_reads=first if builtin.reads else frozenset(),
                   table_writes=first if builtin.writes else frozenset(),
                   array_writes=first if builtin.array_writes else frozenset(),
                   allocates=builtin.allocates, external=builtin.external, suspends=builtin.suspends,
                   callbacks=callbacks, may_error=True)
