"""Which of a function's argument positions its contexts are told apart by, found from the IR before the solve.

A call of a cart function runs in a context keyed by what its arguments hold at the positions the function inspects
(valueflow._Solver.invoke_function): where a parameter can reach an access's owner or key, a callee, a branch, an
operator, a builtin, a return or a table the function builds. A position whose values only pass through to globals
the function doesn't read back, upvalues or tables the function did not build goes to destinations every caller
shares, so callers that differ there alone can share a context without any of them seeing more.

Functions handing back a table they built keep a context per call site instead: their callers each get a table of
their own, which a context shared by callers with the same arguments would give all of them.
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


@dataclass(frozen=True)
class Relevance:
    # by function, the argument positions its contexts are keyed by
    positions: Mapping[int, frozenset[int]]
    # functions some return of which can be a table the function itself built
    factories: frozenset[int]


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


def _graph(function: ir.Function) -> _Graph:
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


def relevance(functions: Mapping[int, ir.Function]) -> Relevance:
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
    return Relevance(positions, factories)
