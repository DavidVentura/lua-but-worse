"""Which of a function's argument positions its contexts are told apart by, found from the IR before the solve.

A call of a cart function runs in a context keyed by what its arguments hold at the positions the function inspects
(valueflow._Solver.invoke_function): where a parameter can reach an access's owner or key, a callee, a branch, an
operator, a builtin, a return or a table the function builds. A position whose values only pass through to globals
the function doesn't read back, upvalues or tables the function did not build goes to destinations every caller
shares, so callers that differ there alone can share a context without any of them seeing more.

Functions handing back a table they built (factories) are keyed so too, and hand each call site a clone of the table
(valueflow._Solver.clone): their callers each get a table of their own, which a context shared by callers with the same
arguments would otherwise give all of them. A clone is one with its table once the table can be reached by another
route, which would give every call site what each wrote: factories whose tables can be kept anywhere but in what they
hand back keep a context per call site instead.
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass

from . import ir
from .resolve import EnvRef, GlobalRef, LocalRef

# the bundle positions a call's arguments are told apart at; every one past the last goes to the last (valueflow.REST)
POSITIONS = 8
REST = POSITIONS
# builtins whose results can be a table of the call's own (valueflow._Solver.builtin)
TABLE_BUILTINS = frozenset({"pack", "ls", "split"})
# by builtin, the argument positions it reads without keeping what they hold anywhere the call can't reach once it
# returned: a table there is one the builtin hands back at most, as setmetatable and assert do
UNKEPT_ARGUMENTS = {"setmetatable": frozenset({0}), "getmetatable": frozenset({0}), "rawget": frozenset({0, 1}),
                    "rawlen": frozenset({0}), "rawequal": frozenset({0, 1}), "type": frozenset({0}),
                    "count": frozenset({0, 1}), "all": frozenset({0}), "pairs": frozenset({0}),
                    "ipairs": frozenset({0}), "next": frozenset({0, 1}), "add": frozenset({0}),
                    "del": frozenset({0, 1}), "deli": frozenset({0}), "unpack": frozenset({0}),
                    "assert": frozenset({0}), "rawset": frozenset({0})}


@dataclass(frozen=True)
class Relevance:
    # by function, the argument positions its contexts are keyed by
    positions: Mapping[int, frozenset[int]]
    # functions some return of which can be a table the function itself built
    factories: frozenset[int]
    # factories a table of which can be kept by another route than what they hand back
    kept: frozenset[int]


@dataclass(frozen=True)
class _Variable:
    """A local the IR loads and stores by name, which a function's contexts each hold on their own."""
    key: object


@dataclass(frozen=True)
class _Position:
    """An argument position of the function, as the values loaded from its parameter or its varargs."""
    index: int


_Node = ir.Value | _Variable | _Position


def _position(index: int) -> int:
    return min(index, REST)


@dataclass
class _Graph:
    """What each value of one function comes from, and what it is used as."""
    sources: dict[_Node, set[_Node]]
    # values whose every possible value matters to the function
    inspected: set[_Node]
    # by direct call, its callee and the values it passes, each at the positions it lands on
    passed: list[tuple[int, list[tuple[ir.Value, frozenset[int]]]]]
    # values that can be a table this function built
    built: set[ir.Value]
    # stored values, with the table they are stored into
    stored: list[tuple[ir.Value, ir.Value]]
    returned: set[ir.Value]


def _graph(function: ir.Function[ir.Solved]) -> _Graph:
    sources: dict[_Node, set[_Node]] = defaultdict(set)
    inspected: set[_Node] = set()
    passed: list[tuple[int, list[tuple[ir.Value, frozenset[int]]]]] = []
    allocated: set[ir.Value] = set()
    stored: list[tuple[ir.Value, ir.Value]] = []
    returned: set[ir.Value] = set()
    params = {binding: index for index, binding in enumerate(function.params) if not binding.var.boxed}

    def variable(binding: object) -> _Node | None:
        # a boxed local or an upvalue is one node for every context, so nothing told apart reaches it
        if isinstance(binding, LocalRef) and not binding.var.boxed:
            if binding in params:
                return _Position(_position(params[binding]))
            return _Variable(binding)
        # a global read after the function writes it reads what the context wrote (valueflow's global writes)
        if isinstance(binding, (ir.Cell, GlobalRef)):
            return _Variable(binding)
        return None

    def spread(arguments: ir.Arguments) -> list[tuple[ir.Value, frozenset[int]]]:
        found = [(value, frozenset({_position(index)})) for index, value in enumerate(arguments.prefix)]
        if arguments.tail is not None:
            found.append((arguments.tail, frozenset(range(_position(len(arguments.prefix)), REST + 1))))
        return found

    for block in function.blocks:
        for op in block.operations:
            match op:
                case ir.Load(result, binding):
                    node = variable(binding)
                    if node is not None:
                        sources[result].add(node)
                    elif isinstance(binding, EnvRef):
                        inspected.update(_env_owner(binding, variable))
                case ir.Store(binding, value):
                    node = variable(binding)
                    if node is not None:
                        sources[node].add(value)
                    elif isinstance(binding, EnvRef):
                        inspected.update(_env_owner(binding, variable))
                case ir.Variadic(result):
                    sources[result].update(_Position(index) for index in range(_position(len(function.params)), REST + 1))
                case ir.FoldedAllocate(result, held=held, contents=contents):
                    # its stores, as a constructor's own
                    allocated.add(result)
                    if len(contents):
                        inspected.add(result)
                    stored.extend((value, result) for value in held)
                case ir.Allocate(result):
                    allocated.add(result)
                case ir.LoadIndex(_, owner, key):
                    inspected.update((owner, key))
                case ir.StoreIndex(owner, key, value):
                    inspected.update((owner, key))
                    stored.append((value, owner))
                case ir.Compute(result, _, inputs):
                    sources[result].update(inputs)
                    inspected.update(inputs)
                case ir.Phi(result, incoming):
                    sources[result].update(value for _, value in incoming)
                case ir.Alias(result, value) | ir.Pick(result, value):
                    sources[result].add(value)
                case ir.Append(owner, value, position, _):
                    inspected.add(owner)
                    if position is not None:
                        inspected.add(position)
                    stored.append((value, owner))
                case ir.AppendResults(owner, _, bundle):
                    inspected.add(owner)
                    stored.append((bundle, owner))
                case ir.Random(_, owner):
                    inspected.add(owner)
                case ir.SetMetatable(result, owner, metatable):
                    sources[result].add(owner)
                    inspected.update((owner, metatable))
                case ir.Call(result, ir.Direct(callee), arguments):
                    passed.append((callee, spread(arguments)))
                case ir.Call(result, ir.Builtin(name), arguments):
                    # what a builtin gives can be what it was given (setmetatable, rawset, assert)
                    sources[result].update(arguments.values())
                    inspected.update(arguments.values())
                    if name in TABLE_BUILTINS:
                        allocated.add(result)
                case ir.Call(_, target, arguments):
                    inspected.update(arguments.values())
                    if isinstance(target, ir.Indirect):
                        inspected.add(target.value)
                case ir.Constant() | ir.Line() | ir.Closure() | ir.Retain():
                    # a closure's captures go to variables every context shares
                    pass
                case _:
                    inspected.update(ir.operands(op))
        match block.end:
            case ir.Branch(value):
                inspected.add(value)
            case ir.Return(values):
                returned.update(values.values())
    built = _reaching(allocated, sources)
    return _Graph(sources, inspected, passed, {value for value in built if isinstance(value, ir.Value)}, stored,
                  returned)


def _env_owner(binding: EnvRef, variable: Callable[[object], _Node | None]) -> Iterable[_Node]:
    # an _ENV local's free names are fields of its value, read and written as an access's owner would be
    node = variable(binding.env)
    return () if node is None else (node,)


def _reaching(starts: Iterable[_Node], sources: Mapping[_Node, set[_Node]]) -> set[_Node]:
    """What starts can flow to, following sources forward."""
    uses: dict[_Node, set[_Node]] = defaultdict(set)
    for node, found in sources.items():
        for source in found:
            uses[source].add(node)
    reached = set(starts)
    pending = list(reached)
    while pending:
        for use in uses.get(pending.pop(), ()):
            if use not in reached:
                reached.add(use)
                pending.append(use)
    return reached


def _origins(ends: Iterable[_Node], sources: Mapping[_Node, set[_Node]]) -> set[_Node]:
    """What can flow to ends, following sources backward."""
    reached = set(ends)
    pending = list(reached)
    while pending:
        for source in sources.get(pending.pop(), ()):
            if source not in reached:
                reached.add(source)
                pending.append(source)
    return reached


def relevance(functions: Mapping[int, ir.Function[ir.Solved]]) -> Relevance:
    graphs = {index: _graph(function) for index, function in functions.items()}
    factories = frozenset(index for index, graph in graphs.items() if graph.returned & graph.built)
    # what each function inspects of its own, before what it passes to the functions it calls directly
    own: dict[int, set[_Node]] = {}
    for index, graph in graphs.items():
        ends: set[_Node] = set(graph.inspected) | set(graph.returned)
        ends.update(value for value, owner in graph.stored if owner in graph.built)
        own[index] = ends
    positions: dict[int, frozenset[int]] = {index: frozenset() for index in graphs}
    changed = True
    while changed:
        changed = False
        for index, graph in graphs.items():
            ends = set(own[index])
            for callee, arguments in graph.passed:
                wanted = positions.get(callee, frozenset(range(REST + 1)))
                ends.update(value for value, landing in arguments if landing & wanted)
            found = frozenset(node.index for node in _origins(ends, graph.sources) if isinstance(node, _Position))
            if found != positions[index]:
                positions[index] = found
                changed = True
    return Relevance(positions, factories, _kept(functions, factories))


@dataclass
class _Keeping:
    """How one function's values reach where they outlast its call: what each value comes from, the values kept, and
    by direct call, its callee and the value passed at each position."""
    sources: dict[_Node, set[_Node]]
    kept: set[_Node]
    passed: list[tuple[int, list[tuple[ir.Value, frozenset[int]]]]]
    allocated: set[ir.Value]
    returned: set[ir.Value]


def _keeping(function: ir.Function[ir.Solved]) -> _Keeping:
    sources: dict[_Node, set[_Node]] = defaultdict(set)
    kept: set[_Node] = set()
    passed: list[tuple[int, list[tuple[ir.Value, frozenset[int]]]]] = []
    allocated: set[ir.Value] = set()
    params = {binding: index for index, binding in enumerate(function.params)}
    kept.update(_Position(_position(index)) for binding, index in params.items() if binding.var.captured)

    def variable(binding: object) -> _Node:
        if isinstance(binding, LocalRef) and binding in params:
            return _Position(_position(params[binding]))
        return _Variable(binding)

    def spread(arguments: ir.Arguments) -> list[tuple[ir.Value, frozenset[int]]]:
        found = [(value, frozenset({_position(index)})) for index, value in enumerate(arguments.prefix)]
        if arguments.tail is not None:
            found.append((arguments.tail, frozenset(range(_position(len(arguments.prefix)), REST + 1))))
        return found

    for block in function.blocks:
        for op in block.operations:
            match op:
                case ir.Load(result, binding):
                    sources[result].add(variable(binding))
                case ir.Store(binding, value):
                    sources[variable(binding)].add(value)
                    # a local a closure captures, a global, an upvalue or a field of _ENV outlasts the call
                    if not isinstance(binding, LocalRef) or binding.var.captured:
                        kept.add(value)
                case ir.Variadic(result):
                    sources[result].update(_Position(index) for index in range(_position(len(function.params)), REST + 1))
                case ir.FoldedAllocate(result, held=held):
                    allocated.add(result)
                    kept.update(held)
                case ir.Allocate(result):
                    allocated.add(result)
                case ir.Phi(result, incoming):
                    sources[result].update(value for _, value in incoming)
                case ir.Alias(result, value) | ir.Pick(result, value):
                    sources[result].add(value)
                case ir.LoadIndex() | ir.Random() | ir.Constant() | ir.Line() | ir.ReadMemory() | ir.NumericState() \
                        | ir.NumericNext() | ir.CallsSelf() | ir.IteratorNext() | ir.IteratorState() \
                        | ir.IteratorControl() | ir.IterationStep():
                    pass
                case ir.StoreIndex(_, key, value):
                    kept.update((key, value))
                case ir.Append(_, value):
                    kept.add(value)
                case ir.AppendResults(_, _, bundle):
                    kept.add(bundle)
                case ir.SetMetatable(result, owner, metatable):
                    sources[result].add(owner)
                    kept.add(metatable)
                case ir.Closure(_, captures):
                    kept.update(capture.value for capture in captures if isinstance(capture, ir.CaptureValue))
                case ir.Call(result, ir.Direct(callee), arguments):
                    # what the callee hands back can be what it was given
                    sources[result].update(arguments.values())
                    passed.append((callee, spread(arguments)))
                case ir.Call(result, ir.Builtin(name), arguments):
                    sources[result].update(arguments.values())
                    unkept = UNKEPT_ARGUMENTS.get(name, frozenset())
                    kept.update(value for index, value in enumerate(arguments.prefix) if index not in unkept)
                    if arguments.tail is not None:
                        kept.add(arguments.tail)
                    if name in TABLE_BUILTINS:
                        allocated.add(result)
                case ir.IterationStart(_, _, _, _, call) if call is not None:
                    # the call that gave the loop's function is a call of its own, which keeps what it keeps
                    pass
                case _:
                    kept.update(ir.operands(op))
    returned = {value for block in function.blocks if isinstance(block.end, ir.Return)
                for value in block.end.values.values()}
    return _Keeping(sources, kept, passed, allocated, returned)


def _kept(functions: Mapping[int, ir.Function[ir.Solved]], factories: frozenset[int]) -> frozenset[int]:
    """The factories a table of which can be kept where it outlasts their call, by the function or by a function it
    passes the table to, as far as their code alone tells: these keep a context per call site, as the solve would make
    each call site's clone one with the table (valueflow._Solver.escape). The solve finds the tables kept by routes
    only it sees, such as metamethods."""
    keeping = {index: _keeping(function) for index, function in functions.items()}
    # by function, the argument positions whose values it can keep
    keeps: dict[int, frozenset[int]] = {index: frozenset() for index in keeping}

    def kept_values(index: int) -> set[_Node]:
        found = set(keeping[index].kept)
        for callee, arguments in keeping[index].passed:
            wanted = keeps.get(callee, frozenset(range(REST + 1)))
            found.update(value for value, landing in arguments if landing & wanted)
        return found

    changed = True
    while changed:
        changed = False
        for index, keeper in keeping.items():
            positions = frozenset(node.index for node in _origins(kept_values(index), keeper.sources)
                                  if isinstance(node, _Position))
            if positions != keeps[index]:
                keeps[index] = positions
                changed = True
    found: set[int] = set()
    for index in factories:
        keeper = keeping[index]
        handed = [value for value in keeper.allocated if _reaching({value}, keeper.sources) & keeper.returned]
        if _reaching(handed, keeper.sources) & kept_values(index):
            found.add(index)
    return frozenset(found)
