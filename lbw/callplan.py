"""How each call of a function is made, planned before the emitter runs: as a frame-leaving tail call of a resumable
function, a tonum of joined parts, straight into the caller's results, through a native entry whose nil stands for
no result, expanded for what takes every result, dispatched to the targets the flow found, through a native entry
where one fits, or into fixed result slots."""
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, AbstractSet, Mapping, Optional

from . import ir
from .flow_facts import FunctionFacts, OperationKey, operation_key
from .idioms import Idioms
from .lattice import NUM
from .results import ResultCount
from .uses import Bundle, Node

if TYPE_CHECKING:
    from .codegen import Dispatch, DirectCall


@dataclass(frozen=True)
class ResumableTail:
    """`return f(...)` that can suspend, which leaves the frame before f starts (resumable.resumable_tail_calls)."""


@dataclass(frozen=True)
class JoinedNumber:
    """tonum(a .. b), read from the parts' bytes (idioms.joined_numbers); None wanted: every result is taken, as an
    OptionalValue's are."""
    wanted: Optional[int]
    as_value: bool


@dataclass(frozen=True)
class TailCall:
    """A call whose results the function returns from its generic entry, which writes them into its caller's."""


@dataclass(frozen=True)
class OptionalValue:
    """A call through a native entry whose nil stands for no result, taken whole: handed on as the one value to a
    positional entry that reads a missing argument as nil, else expanded."""
    as_value: bool


@dataclass(frozen=True)
class Expanded:
    """Every result, into an array the consumer takes as its trailing arguments."""


@dataclass(frozen=True)
class Fixed:
    """The results something wants, each into a slot of its own."""
    wanted: int


@dataclass(frozen=True)
class Dispatched:
    """A call through a value made straight to what it can reach (codegen's Dispatch)."""
    dispatch: "Dispatch"
    wanted: int


@dataclass(frozen=True)
class NativeFirst:
    """A call through a native entry or straight to numeric code where one fits the call as the emitted values are,
    else as otherwise."""
    wanted: int
    otherwise: TailCall | Expanded | Fixed


CallPlan = ResumableTail | JoinedNumber | TailCall | OptionalValue | Expanded | Fixed | Dispatched | NativeFirst


def wanted(op: ir.Call[ir.Lowered], bundles: Mapping[ir.Value, Bundle], facts: FunctionFacts) -> ResultCount:
    bundle = bundles[op.result]
    if bundle.consumer is not None:
        return facts.count(op.result)
    return ResultCount(bundle.picks)


@dataclass(frozen=True)
class _Planner:
    facts: FunctionFacts
    bundles: Mapping[ir.Value, Bundle]
    direct: AbstractSet[str]
    # the function's own native entry, when this body is it
    native_entry: bool

    def returns_straight(self, consumer: Optional[Node]) -> bool:
        """Whether a consumer returns a call's results, and nothing before them, from this function's generic
        entry."""
        return isinstance(consumer, ir.Return) and not consumer.values.prefix and not self.native_entry

    def takes_results_packed(self, consumer: Optional[Node]) -> bool:
        """Whether a consumer of a call's results takes them all as one array of arguments, which an expansion
        can be: a call's or add()'s trailing arguments, a constructor's list, or what a function returns. A native
        entry of this function returns only the first value, read where it is."""
        match consumer:
            case None:
                return False
            case ir.Return():
                return not self.native_entry
            case ir.Call() | ir.Append() | ir.AppendResults():
                return True
        raise AssertionError(f"a call's results consumed by {consumer!r}")

    def optional_entry(self, op: ir.Call[ir.Lowered]) -> Optional["DirectCall"]:
        """The native entry of a call whose nil stands for no result, if it has one."""
        from .codegen import NATIVE_BUILTINS
        if not isinstance(op.target, ir.Builtin) or op.target.name in self.direct \
                or op.target.name not in NATIVE_BUILTINS:
            return None
        native = self.facts.fitting_entry(NATIVE_BUILTINS[op.target.name], op.arguments)
        if native is None or not native.entry.nil_for_none:
            return None
        return native

    def takes_missing_as_nil(self, consumer: Optional[Node], bundle: ir.Value) -> bool:
        """Whether the call consuming `bundle` as its tail goes through a builtin's positional entry taking no
        numbers, where a nil argument and a missing one are the same."""
        from .codegen import NATIVE_BUILTINS, ArgumentLayout
        if not isinstance(consumer, ir.Call) or consumer.arguments.tail != bundle or not isinstance(consumer.target, ir.Builtin):
            return False
        count = wanted(consumer, self.bundles, self.facts).value
        if count is None or count > 1 or consumer.result_storage != ir.HEAP_STORAGE:
            return False
        name = consumer.target.name
        if name in self.direct:
            found = self.facts.direct_entry(name, consumer.arguments)
        elif name in NATIVE_BUILTINS:
            found = self.facts.fitting_entry(NATIVE_BUILTINS[name], consumer.arguments)
        else:
            return False
        if found is None:
            return False
        entry = found.entry
        return entry.layout == ArgumentLayout.POSITIONAL and not entry.vararg and entry.words is None \
            and not entry.storage and NUM not in entry.params and not entry.counted

    def plan(self, op: ir.Call[ir.Lowered], idioms: Idioms, resumable_tails: AbstractSet[OperationKey],
             dispatch: Optional["Dispatch"]) -> CallPlan:
        from .codegen import ReturnKind
        count = wanted(op, self.bundles, self.facts).value
        consumer = self.bundles[op.result].consumer
        if operation_key(op) in resumable_tails:
            return ResumableTail()
        if operation_key(op) in idioms.joined_numbers:
            return JoinedNumber(count, count is None and self.takes_missing_as_nil(consumer, op.result))
        if count is None:
            if self.returns_straight(consumer):
                return TailCall()
            optional = self.optional_entry(op)
            if optional is not None:
                # a value the entry gives owned is the expansion's to release
                return OptionalValue(optional.entry.result != ReturnKind.VALUE
                                     and self.takes_missing_as_nil(consumer, op.result))
            return Expanded()
        # storage planned for the one result can only be passed through the native entry, and the values past it
        # are nil
        if dispatch is not None and (count <= 1 or op.result_storage != ir.HEAP_STORAGE):
            return Dispatched(dispatch, count)
        otherwise: TailCall | Expanded | Fixed = Fixed(count)
        if count > 1 and self.takes_results_packed(consumer):
            # results in fixed slots would each be copied into the consumer's array and released after, C that
            # grows with their count; expanded, they move into the array, which the consumer releases at once
            otherwise = TailCall() if self.returns_straight(consumer) else Expanded()
        if count <= 1 or op.result_storage != ir.HEAP_STORAGE:
            return NativeFirst(count, otherwise)
        return otherwise


def call_plans(function: ir.Function[ir.Lowered], facts: FunctionFacts, bundles: Mapping[ir.Value, Bundle],
               idioms: Idioms, resumable_tails: AbstractSet[OperationKey], dispatches: Mapping[ir.Value, "Dispatch"],
               direct: AbstractSet[str], native_entry: bool) -> Mapping[ir.Value, CallPlan]:
    """By result, how each call of the function is made."""
    planner = _Planner(facts, bundles, direct, native_entry)
    return MappingProxyType({op.result: planner.plan(op, idioms, resumable_tails, dispatches.get(op.result))
                             for block in function.blocks for op in block.operations if isinstance(op, ir.Call)})
