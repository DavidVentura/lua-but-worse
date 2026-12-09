"""How each call of a function is made, planned before the emitter runs: as a frame-leaving tail call of a resumable
function, a tonum of joined parts, straight into the caller's results, through a native entry whose nil stands for
no result, expanded for what takes every result, dispatched to the targets the flow found, through a native entry
where one fits, or into fixed result slots; and the native entry or numeric code a call or a target a dispatch
reaches goes through (route), which reads how its arguments are emitted, so representation.py asks it in program
order."""
from dataclasses import dataclass
from enum import Enum, auto
from types import MappingProxyType
from typing import TYPE_CHECKING, AbstractSet, Mapping, Optional

from . import ir
from .builtin_facts import NUMERIC
from .calls import Invocation, known_passed
from .definitions import Definitions
from .flow_facts import FunctionFacts, OperationKey, operation_key
from .idioms import Idioms
from .lattice import NUM, only
from .results import ResultCount
from .uses import Bundle, Node

if TYPE_CHECKING:
    from .codegen import Dispatch, DirectCall, NativeEntry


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
    """A call through a native entry or straight to numeric code where route finds one as the emitted values are
    (representation.py), else as otherwise."""
    wanted: int
    otherwise: TailCall | Expanded | Fixed


@dataclass(frozen=True)
class NumericRoute:
    """A builtin computed as numeric C: a fix32 function (fixed), or min, max or mid over the bits."""
    symbol: str
    fixed: bool


@dataclass(frozen=True)
class EntryRoute:
    """A call through a native entry: a cart function's, by index, or a builtin's, by its symbol."""
    callee: int | str
    entry: "NativeEntry"
    # the trailing values as the entry is passed them: none, the one value an optional call hands on, or the flow's
    count: ResultCount
    # the trailing values are an expansion already made
    expanded: bool
    # the entry is handed the function's own varargs as they are
    forward_varargs: bool
    # the arguments are read from an array rather than passed one by one
    packed: bool


NativeRoute = NumericRoute | EntryRoute


class Handing(Enum):
    """How the results of what gives a call its trailing values reach it."""
    # each where it is, as many as the flow counts
    COUNTED = auto()
    # the one value, nil for none, of a call whose nil stands for no result
    ONE_VALUE = auto()
    # in an expansion made before
    EXPANDED = auto()


@dataclass(frozen=True)
class Routing:
    """What routing a call reads of the function and the cart."""
    facts: FunctionFacts
    defined: Definitions
    direct: AbstractSet[str]
    native_functions: Mapping[int, "NativeEntry"]


def numeric_route(op: ir.Call[ir.Lowered], facts: FunctionFacts, numbers: AbstractSet[ir.Value]) \
        -> Optional[NumericRoute]:
    """The numeric code of a call of a numeric builtin given only numbers, the emitted ones or those the flow types
    as nothing else."""
    if not isinstance(op.target, ir.Builtin) or op.arguments.tail is not None:
        return None
    name = op.target.name
    if name in NUMERIC and NUMERIC[name].fix32 is not None:
        symbol, arity, fixed = NUMERIC[name].fix32, NUMERIC[name].arity, True
    elif name in ("min", "max", "mid"):
        symbol, arity, fixed = name, NUMERIC[name].arity, False
    else:
        return None
    values = op.arguments.prefix
    if len(values) != arity or any(value not in numbers and not only(facts.get(value), NUM) for value in values):
        return None
    assert symbol is not None
    return NumericRoute(symbol, fixed)


def route(op: Invocation[ir.Lowered], target: ir.Direct | ir.Indirect | ir.Method | ir.Builtin, routing: Routing,
          handing: Handing, numbers: AbstractSet[ir.Value]) -> Optional[NativeRoute]:
    """How a call reaching target is made through a native entry or as numeric code, if it can be: `handing` is how
    its trailing values reach it, `numbers` the values before it emitted as numbers."""
    from .codegen import NATIVE_BUILTINS, ArgumentLayout
    facts = routing.facts
    arguments = known_passed(op)
    if isinstance(op, ir.Call):
        numeric = numeric_route(op, facts, numbers)
        if numeric is not None:
            return numeric
    stored = False
    callee: int | str
    match target:
        case ir.Direct(function):
            stored = op.result_storage != ir.HEAP_STORAGE
            found_entry = routing.native_functions.get(function)
            if found_entry is None:
                assert not stored, "planned storage call has no native entry"
                return None
            callee, entry = function, found_entry
        case ir.Builtin(name) if name in routing.direct:
            direct = facts.direct_entry(name, arguments)
            if direct is None:
                return None
            callee, entry = direct.symbol, direct.entry
        case ir.Builtin(name) if name in NATIVE_BUILTINS:
            native = facts.fitting_entry(NATIVE_BUILTINS[name], arguments)
            if native is None:
                return None
            callee, entry = native.symbol, native.entry
            if name == "getmetatable" and op.result in facts.unprotected:
                callee = "rt_raw_getmetatable"
        case _:
            return None
    tail = arguments.tail
    forward_varargs = entry.vararg and tail is not None and isinstance(routing.defined.operation(tail), ir.Variadic) \
        and len(arguments.prefix) == len(entry.params)
    count = ResultCount(0) if tail is None else ResultCount(1) if handing == Handing.ONE_VALUE else facts.count(tail)
    input_types = facts.arguments(arguments, max(len(entry.params), len(arguments.prefix)))
    known = len(arguments.prefix) + (count.value if count.value is not None else 0)
    if entry.layout == ArgumentLayout.POSITIONAL:
        for i, t in enumerate(entry.params):
            if t != NUM:
                continue
            if i >= known and count.value is not None or i >= len(arguments.prefix) and count.value is None:
                if i < len(entry.params) - len(entry.defaults):
                    assert not stored, "planned storage call has a missing numeric argument"
                    return None
            elif input_types[i] != NUM:
                assert not stored, "planned storage call has an unproven numeric argument"
                return None
    expanded = tail is not None and handing == Handing.EXPANDED
    if expanded and entry.words is not None:
        # words read one by one would be C for each result; the generic entry takes the expansion as it is
        assert not stored, "planned storage call has an entry taking words"
        return None
    packed = entry.layout == ArgumentLayout.PACKED or expanded or (count.value is None and not forward_varargs)
    return EntryRoute(callee, entry, count, expanded, forward_varargs, packed)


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
        if not isinstance(op.target, ir.Builtin):
            return None
        name = op.target.name
        if name in self.direct:
            native = self.facts.direct_entry(name, op.arguments)
        elif name in NATIVE_BUILTINS:
            native = self.facts.fitting_entry(NATIVE_BUILTINS[name], op.arguments)
        else:
            return None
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
