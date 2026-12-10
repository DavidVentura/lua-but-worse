"""Where the tables each function builds are kept: in its frame, in the arena its loops share, in the storage its
caller passes for its result, or on the heap.

A table doesn't choose its place: what is done with it after it is built asks for one, and that demand flows back
along the values it moves through to the operation building it. A store into a binding that outlasts the call
(heap.binding_lasts), a capture, a call that can keep what it is handed, or a metamethod asks for the heap; a return
asks for what the caller asks of the call's result; a store into a table asks for what that table is asked. Through a
call, a demand reaches what the callee builds at that call site alone: what the callee hands back takes the storage
the call passes, and each caller asks of its own call's result. Each function sums up what it asks of its arguments
for its callers, bottom up."""
from collections import deque
from dataclasses import dataclass
from enum import Enum
from functools import cached_property
from typing import AbstractSet, Callable, Iterator, Mapping, Optional, Sequence

from . import ir
from .builtin_facts import Builtin, Retains
from .calls import Callees, Invocation, call_components, passed
from .flow_facts import FunctionFacts, operation_key
from .heap import binding_lasts
from .lattice import Body
from .layout import MAX_KEYS
from .resolve import Binding, LocalRef
from .flow_facts import Reach
from .valueflow import REST, Context, Table, ValueFlow

Region = tuple[int, ...]
# by builtin whose results can be what it was handed, the first argument position they can be and the one past the
# last, None where they can be any after it
HANDING = {"setmetatable": (0, 1), "rawset": (0, 1), "assert": (0, None), "select": (1, None)}


def _handed(name: str, arguments: ir.Arguments) -> tuple[ir.Value, ...]:
    first, last = HANDING[name]
    if last is not None:
        return arguments.prefix[first:last]
    return arguments.prefix[first:] + ((arguments.tail,) if arguments.tail is not None else ())


@dataclass(frozen=True)
class FunctionStorage:
    local: Mapping[int, int]
    # objects that outlive the iteration of the loop building them while staying in the frame, which take new
    # storage each time they're built
    arena: Mapping[int, int]
    returned: frozenset[int]
    result_fields: int
    disabled: bool


# how deep in what a value holds a demand is asked: the tables it can be, the tables they hold, and every table
# deeper, which are asked together
DEPTHS = range(3)
DEEPEST = DEPTHS[-1]


def _deeper(depth: int, by: int = 1) -> int:
    return min(depth + by, DEEPEST)


@dataclass(frozen=True)
class Demand:
    """What the uses of a value ask of the place of the tables at some depth in it: the heap, to last as long as
    the tables at some depths of the function's result, or as long as those at some depth of what its caller passes
    at some argument positions."""
    heap: bool = False
    results: frozenset[int] = frozenset()
    holders: frozenset[tuple[int, int]] = frozenset()

    def join(self, other: "Demand") -> "Demand":
        if other.heap and not self.heap or not other.results <= self.results or not other.holders <= self.holders:
            return Demand(self.heap or other.heap, self.results | other.results, self.holders | other.holders)
        return self

    def deeper(self) -> "Demand":
        """What is asked of the tables held by those this is asked of: they last at least as long."""
        return Demand(self.heap, frozenset(_deeper(depth) for depth in self.results),
                      frozenset((position, _deeper(depth)) for position, depth in self.holders))

    def framed(self) -> bool:
        return not self.heap and not self.results and not self.holders


NOTHING = Demand()
HEAP = Demand(heap=True)
RESULT = Demand(results=frozenset({0}))


def _at_depth(held: Mapping[int, AbstractSet[int]], tables: AbstractSet[int], depth: int) -> set[int]:
    """The tables at depth in what tables are, by what each holds: at DEEPEST, every table that deep or deeper."""
    found = set(tables)
    for _ in range(depth):
        found = set().union(*(held.get(table, set()) for table in found))
    if depth < DEEPEST:
        return found
    pending = list(found)
    while pending:
        for table in held.get(pending.pop(), ()):
            if table not in found:
                found.add(table)
                pending.append(table)
    return found




@dataclass(frozen=True)
class Origin:
    """Where a value can come from: a table this run builds, by an Allocate or by a call building it in storage the
    run passes; an argument position; a binding that outlasts every call; or anything else, which this function
    doesn't place."""
    op: Optional[ir.Allocate[ir.Lowered] | ir.Call[ir.Lowered] | ir.Compute[ir.Lowered]] = None
    position: Optional[int] = None
    lasting: bool = False


ELSEWHERE = Origin()
# what a global or a captured variable holds, which no frame can keep, as storing it there asked the heap of it
LASTING = Origin(lasting=True)


@dataclass(frozen=True)
class Summary:
    """What a function asks of each argument position, and what it hands back: tables built while it ran, its
    arguments at some positions, or anything else."""
    # by position, what is asked at each depth of what is passed there
    demands: tuple[tuple[Demand, ...], ...] = ((NOTHING,) * len(DEPTHS),) * (REST + 1)
    # by depth, what the function asks itself of the tables it hands back besides handing them back: a caller storing
    # into one it built stores into a table kept that long
    kept: tuple[Demand, ...] = (NOTHING,) * len(DEPTHS)
    fresh: bool = False
    handed: frozenset[int] = frozenset()
    elsewhere: bool = False


def _positions(arguments: ir.Arguments) -> Iterator[tuple[ir.Value, range]]:
    for index, value in enumerate(arguments.prefix):
        yield value, range(min(index, REST), min(index, REST) + 1)
    if arguments.tail is not None:
        yield arguments.tail, range(min(len(arguments.prefix), REST), REST + 1)


# what a demand is asked of: a value, a local binding, or an argument position
Node = ir.Value | LocalRef | ir.Cell | int


class _Start(Enum):
    """What a local holds as its function starts: its parameter, or nothing."""
    ENTRY = "entry"


ENTRY = _Start.ENTRY


def _reaching(function: ir.Function[ir.Lowered]) -> dict[ir.Value, frozenset[ir.Value | _Start]]:
    """By load of a local binding, the values stored to it that the load can read, and ENTRY where it can read what
    the binding held as the function started."""
    blocks = {block.index: block for block in function.blocks}
    entry = function.blocks[0].index
    # the blocks the function's start leads to, by the predecessors among them
    predecessors: dict[int, list[int]] = {entry: []}
    pending = [entry]
    while pending:
        index = pending.pop()
        for successor in ir.successors(blocks[index].end):
            if successor not in blocks:
                continue
            if successor not in predecessors:
                predecessors[successor] = []
                pending.append(successor)
            predecessors[successor].append(index)
    found: dict[ir.Value, frozenset[ir.Value | _Start]] = {}
    # by block, the last value it stores to each binding; by binding, the loads reading what it held as their block
    # began, with their blocks
    last: dict[int, dict[Binding | ir.Cell, ir.Value]] = {}
    exposed: dict[Binding | ir.Cell, list[tuple[ir.Value, int]]] = {}
    for index in predecessors:
        stored: dict[Binding | ir.Cell, ir.Value] = {}
        for op in blocks[index].operations:
            match op:
                case ir.Load(result, binding) if not binding_lasts(binding):
                    if binding in stored:
                        found[result] = frozenset({stored[binding]})
                    else:
                        exposed.setdefault(binding, []).append((result, index))
                case ir.Store(binding, value) if not binding_lasts(binding):
                    stored[binding] = value
        last[index] = stored
    # each binding apart, over the blocks between its loads and the stores reaching them: a state of every binding at
    # every block costs the bindings times the blocks, which a long main chunk of many locals makes too much
    for binding, loads in exposed.items():
        held: dict[int, set[ir.Value | _Start]] = {}
        successors: dict[int, list[int]] = {}
        pending = [index for _, index in loads]
        while pending:
            index = pending.pop()
            if index in held:
                continue
            held[index] = {ENTRY} if index == entry else set()
            for predecessor in predecessors[index]:
                stores = last[predecessor]
                if binding in stores:
                    held[index].add(stores[binding])
                    continue
                successors.setdefault(predecessor, []).append(index)
                pending.append(predecessor)
        pending = list(held)
        while pending:
            index = pending.pop()
            for successor in successors.get(index, ()):
                if not held[index] <= held[successor]:
                    held[successor] |= held[index]
                    pending.append(successor)
        for result, index in loads:
            found[result] = frozenset(held[index])
    # a block the function's start doesn't lead to never runs, so its loads read nothing
    for block in function.blocks:
        if block.index not in predecessors:
            for op in block.operations:
                if isinstance(op, ir.Load) and not binding_lasts(op.binding):
                    found[op.result] = frozenset()
    return found


class _Demands:
    """What one function's operations ask of its values, and how what each is asked passes on to others."""

    def __init__(self, origins: Mapping[ir.Value, frozenset["Origin"]], tables: Callable[[ir.Value], bool]):
        self.origins = origins
        # whether a value can be a table at all
        self.tables = tables
        # by node and depth, the nodes and depths that take on what it is asked, and what each is asked by its own
        # uses
        self.takers: dict[tuple[int, Node], list[tuple[int, Node]]] = {}
        self.asked: dict[tuple[int, Node], Demand] = {}

    def ask(self, node: Node, demand: Demand, depth: int = 0) -> None:
        self.asked[depth, node] = self.asked.get((depth, node), NOTHING).join(demand)

    def take(self, node: Node, depth: int, other: Node, other_depth: int) -> None:
        """What is asked of other at other_depth, and at each depth below, is asked of node at depth and below."""
        for below in range(DEEPEST - max(depth, other_depth) + 1):
            self.takers.setdefault((other_depth + below, other), []).append((depth + below, node))
        if other_depth != depth:
            self.takers.setdefault((DEEPEST, other), []).append((DEEPEST, node))

    def copy(self, node: Node, other: Node) -> None:
        """node can be what other is."""
        self.take(node, 0, other, 0)

    def read(self, owner: Node, result: Node) -> None:
        """result can be what owner holds."""
        self.take(owner, 1, result, 0)

    def tie(self, value: Node, depth: int, owner: ir.Value, owner_depth: int) -> None:
        """The tables at depth in value are among those at owner_depth in owner: one this run builds is asked what
        its building is, one the caller passes what the caller's is, and any other the heap."""
        for origin in self.origins.get(owner, frozenset({ELSEWHERE})):
            if origin.op is not None:
                self.take(value, depth, origin.op.result, owner_depth)
            elif origin.position is not None:
                self.ask(value, Demand(holders=frozenset({(origin.position, owner_depth)})), depth)
            elif self.tables(owner):
                self.ask(value, HEAP, depth)

    def store(self, value: Node, owner: ir.Value) -> None:
        self.tie(value, 0, owner, 1)

    def solve(self) -> dict[tuple[int, Node], Demand]:
        found = dict(self.asked)
        pending = list(self.asked)

        def reach(taker: tuple[int, Node], demand: Demand) -> None:
            before = found.get(taker)
            joined = demand if before is None else before.join(demand)
            if joined is not before:
                found[taker] = joined
                pending.append(taker)

        while pending:
            node = pending.pop()
            demand = found[node]
            for taker in self.takers.get(node, ()):
                reach(taker, demand)
            depth, held = node
            if depth < DEEPEST:
                reach((depth + 1, held), demand.deeper())
        return found


class _Body:
    """One function's values in some of its contexts, those whose calls enter the same contexts: where they come
    from, and what their uses ask of them, given the summaries of the contexts its calls enter."""

    def __init__(self, analysis: "StorageAnalysis", function: ir.Function[ir.Lowered], contexts: frozenset[Context],
                 entered: Mapping[ir.Value, frozenset[int]]):
        self.analysis = analysis
        self.function = function
        self.contexts = contexts
        self.facts = analysis.invocations[function.index]
        self.callees = analysis.callees[function.index]
        # by call, the bodies of the contexts it enters in these contexts: none where it doesn't run in them
        self.entered = entered
        self.operations = self.facts.index.operations
        self.returns = [block.end for block in function.blocks if isinstance(block.end, ir.Return)]
        self.params = {binding: min(index, REST) for index, binding in enumerate(function.params)}
        self.variadic = range(min(len(function.params), REST), REST + 1)
        self.reaching = _reaching(function)
        # the values read out of a table or a bundle that can be tables, which alone ask anything of what they were
        # read from: the solve's facts, the same at every round of the summaries
        self.read_tables = frozenset(op.result for op in self.operations
                                     if isinstance(op, (ir.Pick, ir.LoadIndex, ir.Random))
                                     and analysis.context_constructors(contexts, op.result))
        self.origins: dict[ir.Value, frozenset[Origin]] = {}
        self.demands: dict[tuple[int, Node], Demand] = {}

    def lookup(self, op: Invocation[ir.Lowered]) -> bool:
        return isinstance(op, ir.Call) and bool(self.facts.operation_facts[operation_key(op)].lookup)

    def known(self, op: Invocation[ir.Lowered]) -> Optional[frozenset[int]]:
        """The bodies of the contexts a call enters, where it reaches nothing but cart functions."""
        callees = self.callees[op.result]
        if callees.unknown or callees.builtins or self.lookup(op) or passed(op) is None:
            return None
        return self.entered[op.result]

    def retaining(self, op: Invocation[ir.Lowered]) -> bool:
        """Whether a call can keep what it is handed where the solve doesn't follow."""
        callees = self.callees[op.result]
        return callees.unknown or self.lookup(op) or any(
            self.analysis.facts[name].retains == Retains.EVERYTHING for name in callees.builtins)

    def find_origins(self, summaries: Sequence[Summary]) -> None:
        sources: dict[ir.Value, list[ir.Value]] = {}
        fixed: dict[ir.Value, set[Origin]] = {}
        # by value read raw from a table, the table: what a lasting table holds lasts as well, as storing it there
        # asked the heap of it
        reads: dict[ir.Value, ir.Value] = {}
        for op in self.operations:
            match op:
                case ir.LoadIndex(result, owner) | ir.Random(result, owner) \
                        if not self.facts.operation_facts[operation_key(op)].invokes:
                    reads[result] = owner
                case ir.IteratorState(result, _, table) \
                        if not self.facts.operation_facts[operation_key(op)].custom_iteration:
                    sources[result] = [table]
                case ir.IteratorNext(result, _, state) | ir.IteratorControl(result, _, state) \
                        if not self.facts.operation_facts[operation_key(op)].custom_iteration \
                        and not self.facts.operation_facts[operation_key(op)].invokes:
                    reads[result] = state
                case ir.Allocate(result):
                    fixed[result] = {Origin(op)}
                case ir.Load(result, binding) if not binding_lasts(binding):
                    stores = self.reaching[result]
                    position = self.params.get(binding) if isinstance(binding, LocalRef) else None
                    fixed[result] = {Origin(position=position)} if position is not None and ENTRY in stores else set()
                    sources[result] = [value for value in stores if isinstance(value, ir.Value)]
                case ir.Load(result, _):
                    fixed[result] = {LASTING}
                case ir.Variadic(result):
                    fixed[result] = {Origin(position=position) for position in self.variadic}
                case ir.Phi(result, incoming):
                    sources[result] = [value for _, value in incoming]
                case ir.Alias(result, value) | ir.Pick(result, value):
                    sources[result] = [value]
                case ir.SetMetatable(result, owner, _):
                    sources[result] = [owner]
                case ir.Call(result, ir.Builtin(name), arguments) if name in HANDING:
                    sources[result] = list(_handed(name, arguments))
                case ir.Call() | ir.Compute() if op.result in self.callees:
                    fixed[op.result] = self.given(op, summaries, sources)
                case _:
                    for result in ir.results(op):
                        fixed[result] = {ELSEWHERE}
        origins = {value: frozenset(found) for value, found in fixed.items()}
        changed = True
        while changed:
            changed = False
            for value, found in sources.items():
                gathered = set(origins.get(value, ()))
                for source in found:
                    gathered |= origins.get(source, frozenset())
                if frozenset(gathered) != origins.get(value):
                    origins[value] = frozenset(gathered)
                    changed = True
            for value, owner in reads.items():
                held = frozenset(LASTING if origin.lasting else ELSEWHERE for origin in origins.get(owner, ()))
                if not held <= origins.get(value, frozenset()):
                    origins[value] = origins.get(value, frozenset()) | held
                    changed = True
        self.origins = origins

    def given(self, op: Invocation[ir.Lowered], summaries: Sequence[Summary], sources: dict[ir.Value, list[ir.Value]]) \
            -> set[Origin]:
        """Where a call's result comes from: the tables its callees build, as this call's, and what they hand back
        of what the call passes."""
        bodies = self.known(op)
        arguments = passed(op)
        if bodies is None or arguments is None:
            return {ELSEWHERE}
        found: set[Origin] = set()
        handed: list[ir.Value] = []
        for body in bodies:
            summary = summaries[body]
            if summary.fresh:
                found.add(Origin(op))
            if summary.elsewhere:
                found.add(ELSEWHERE)
            handed.extend(value for value, positions in _positions(arguments) if summary.handed & set(positions))
        sources[op.result] = handed
        return found

    def find_demands(self, summaries: Sequence[Summary]) -> None:
        demands = _Demands(self.origins, lambda value: bool(self.analysis.context_constructors(self.contexts, value)))
        for binding, position in self.params.items():
            if binding.var.captured:
                demands.ask(position, HEAP)
        for op in self.operations:
            self.operation(op, summaries, demands)
        for end in self.returns:
            for value in end.values.values():
                demands.ask(value, RESULT)
        self.demands = demands.solve()

    def demand(self, node: Node, depth: int = 0) -> Demand:
        return self.demands.get((depth, node), NOTHING)

    def operation(self, op: ir.Operation[ir.Lowered], summaries: Sequence[Summary], demands: _Demands) -> None:
        ask, copy, read, store = demands.ask, demands.copy, demands.read, demands.store
        match op:
            case ir.Load(result, binding) if not binding_lasts(binding):
                for value in self.reaching[result]:
                    if isinstance(value, ir.Value):
                        copy(value, result)
                    elif isinstance(binding, LocalRef) and binding in self.params:
                        copy(self.params[binding], result)
            case ir.Store(binding, value) if binding_lasts(binding):
                ask(value, HEAP)
            case ir.Variadic(result):
                for position in self.variadic:
                    copy(position, result)
            case ir.Phi(result, incoming):
                for _, value in incoming:
                    copy(value, result)
            case ir.Alias(result, value):
                copy(value, result)
            case ir.Pick(result, bundle):
                # only a table picked asks anything of the bundle, which can be what a table holds
                if result in self.read_tables:
                    copy(bundle, result)
            case ir.SetMetatable(result, owner, metatable):
                copy(owner, result)
                # the table reaches the cart's code only through the operations that may run a metamethod, which
                # each keep what they hand it
                ask(metatable, HEAP)
            case ir.LoadIndex(result, owner, key):
                # only a table read asks anything of what it was read from
                if result in self.read_tables:
                    read(owner, result)
                # an __index function is handed the table and the key, and can keep them
                if self.facts.operation_facts[operation_key(op)].invokes:
                    ask(owner, HEAP)
                    ask(key, HEAP)
            case ir.StoreIndex(owner, key, value):
                chain = self.facts.operation_facts[operation_key(op)].chain
                assert chain is not None
                if chain.invokes or chain.redirected:
                    for each in (owner, key, value):
                        ask(each, HEAP)
                else:
                    store(key, owner)
                    store(value, owner)
            case ir.FoldedAllocate(result, held=held):
                # its stores, as a constructor's own, which nothing redirects
                for value in held:
                    store(value, result)
            case ir.Append(owner, value):
                store(value, owner)
            case ir.AppendResults(owner, _, bundle):
                store(bundle, owner)
            case ir.Random(result, owner):
                if result in self.read_tables:
                    read(owner, result)
            case ir.Closure(_, captures):
                # a captured variable outlasts the call
                for capture in captures:
                    if isinstance(capture, ir.CaptureValue):
                        ask(capture.value, HEAP)
            case ir.Retain(values):
                for value in values:
                    ask(value, HEAP)
            case ir.IteratorState(result, _, table):
                copy(table, result)
                # the loop kinds that may iterate with what __pairs or __ipairs gave: the cart's own code, handed
                # the table
                if self.facts.operation_facts[operation_key(op)].custom_iteration:
                    ask(table, HEAP)
            case ir.IteratorControl(result, _, state):
                read(state, result)
            case ir.IteratorNext(result, _, state, control):
                read(state, result)
                facts = self.facts.operation_facts[operation_key(op)]
                if facts.custom_iteration:
                    ask(control, HEAP)
                elif facts.invokes:
                    # the elements go to the cart's __eq, the table itself to nothing
                    ask(state, HEAP, 1)
            case ir.Call(result, ir.Builtin(name), arguments) if name in HANDING:
                if self.retaining(op):
                    for value in arguments.values():
                        ask(value, HEAP)
                for value in _handed(name, arguments):
                    copy(value, result)
            case ir.Call() | ir.Compute() if op.result in self.callees:
                self.call(op, summaries, demands)

    def call(self, op: Invocation[ir.Lowered], summaries: Sequence[Summary], demands: _Demands) -> None:
        ask = demands.ask
        arguments = passed(op)
        bodies = self.known(op)
        if bodies is None or arguments is None:
            if not self.retaining(op):
                # a builtin handing back what the table it was handed holds
                callees = self.callees[op.result]
                if arguments is not None and arguments.prefix and any(
                        self.analysis.facts[name].retains == Retains.CONTENTS for name in callees.builtins):
                    demands.read(arguments.prefix[0], op.result)
                return
            if isinstance(op, ir.Call) and isinstance(op.target, ir.Indirect):
                ask(op.target.value, HEAP)
            if arguments is not None:
                handed = arguments.values()
            else:
                assert isinstance(op, ir.Compute), "a call passes its arguments"
                # what a chain of concatenations passes is its operands and what its steps gave
                handed = op.inputs
            for value in handed:
                ask(value, HEAP)
            return
        spread = list(_positions(arguments))
        at = {position: value for value, positions in spread for position in positions}
        for body in bodies:
            summary = summaries[body]
            if summary.fresh:
                for depth, demand in zip(DEPTHS, summary.kept):
                    if demand.heap:
                        ask(op.result, HEAP, depth)
                    for holder, held in demand.holders:
                        if holder in at:
                            demands.tie(op.result, depth, at[holder], held)
            asks = summary.demands
            for value, positions in spread:
                for position in positions:
                    for depth, demand in zip(DEPTHS, asks[position]):
                        if demand.heap:
                            ask(value, HEAP, depth)
                        # the callee hands back the tables at depth in what it was handed here at some depth in its
                        # result, and keeps them as long as those at some depth in what it was handed there
                        for result in demand.results:
                            demands.take(value, depth, op.result, result)
                        for holder, held in demand.holders:
                            if holder in at:
                                demands.tie(value, depth, at[holder], held)

    def stores(self) -> Iterator[tuple[ir.Value, ir.Value, int]]:
        """The holders the function's operations, and the functions it calls, store values into, with the values,
        and the depth in each value of the tables stored."""
        for op in self.operations:
            match op:
                case ir.StoreIndex(owner, _, value) | ir.Append(owner, value) | ir.AppendResults(owner, _, value):
                    yield owner, value, 0
                case ir.FoldedAllocate(result, held=tables):
                    for value in tables:
                        yield result, value, 0
                case ir.Call() | ir.Compute() if op.result in self.callees:
                    # a callee storing what it is handed into what it hands back, or into what else it is handed
                    arguments = passed(op)
                    bodies = self.known(op)
                    if arguments is None or bodies is None:
                        continue
                    spread = list(_positions(arguments))
                    at = {position: value for value, positions in spread for position in positions}
                    for body in bodies:
                        demands = self.analysis.call_summaries[body].demands
                        for value, positions in spread:
                            for position in positions:
                                # a table handed back or found at the top of what was handed elsewhere is that
                                # value itself, which nothing holds
                                for depth, demand in zip(DEPTHS, demands[position]):
                                    if any(demand.results):
                                        yield op.result, value, depth
                                    for holder, held in demand.holders:
                                        if held and holder in at:
                                            yield at[holder], value, depth

    def summary(self) -> Summary:
        demands = tuple(tuple(self.demand(position, depth) for depth in DEPTHS) for position in range(REST + 1))
        fresh, elsewhere = False, False
        handed: set[int] = set()
        kept = [NOTHING] * len(DEPTHS)
        for end in self.returns:
            for value in end.values.values():
                for origin in self.origins.get(value, frozenset({ELSEWHERE})):
                    if origin.op is not None:
                        fresh = True
                        for depth in DEPTHS:
                            asked = self.demand(origin.op.result, depth)
                            kept[depth] = kept[depth].join(Demand(heap=asked.heap, holders=asked.holders))
                    elif origin.position is not None:
                        handed.add(origin.position)
                    else:
                        elsewhere = True
        return Summary(demands, tuple(kept), fresh, frozenset(handed), elsewhere)


class _Function:
    """One function's values over all its contexts, as its frame keeps the tables it builds in each: where they
    can come from in any, and what any asks of them."""

    def __init__(self, analysis: "StorageAnalysis", bodies: list[_Body]):
        self.analysis = analysis
        self.bodies = bodies
        first = bodies[0]
        self.function = first.function
        self.operations = first.operations
        self.returns = first.returns
        self.callees = first.callees
        self.origins: Mapping[ir.Value, frozenset[Origin]] = first.origins
        if len(bodies) > 1:
            origins: dict[ir.Value, frozenset[Origin]] = {}
            for body in bodies:
                for value, found in body.origins.items():
                    origins[value] = origins.get(value, frozenset()) | found
            self.origins = origins

    def demand(self, node: Node, depth: int = 0) -> Demand:
        found = NOTHING
        for body in self.bodies:
            found = found.join(body.demand(node, depth))
        return found

    def known(self, op: Invocation[ir.Lowered]) -> Optional[frozenset[int]]:
        """The cart functions a call reaches in any context, where it reaches nothing else."""
        found: set[int] = set()
        for body in self.bodies:
            entered = body.known(op)
            if entered is None:
                return None
            found.update(self.analysis.body_functions[each] for each in entered)
        return frozenset(found)

    @cached_property
    def stores(self) -> tuple[tuple[ir.Value, ir.Value, int], ...]:
        """The holders the function's operations, and the functions it calls, store values into in any context: the
        same for each round of the frames, which ask it for the tables they hold."""
        if len(self.bodies) == 1:
            return tuple(self.bodies[0].stores())
        return tuple(dict.fromkeys(store for body in self.bodies for store in body.stores()))


def _cyclic(holds: Mapping[int, AbstractSet[int]]) -> frozenset[int]:
    """The nodes of holds that what they hold leads back to, by its strongly connected components (Tarjan's,
    iteratively): a component of more than one, or one holding itself."""
    order: dict[int, int] = {}
    low: dict[int, int] = {}
    stack: list[int] = []
    on_stack: set[int] = set()
    found: set[int] = set()
    for root in sorted(holds):
        if root in order:
            continue
        work = [(root, iter(sorted(holds.get(root, ()))))]
        order[root] = low[root] = len(order)
        stack.append(root)
        on_stack.add(root)
        while work:
            node, children = work[-1]
            child = next(children, None)
            if child is not None:
                if child not in order:
                    order[child] = low[child] = len(order)
                    stack.append(child)
                    on_stack.add(child)
                    work.append((child, iter(sorted(holds.get(child, ())))))
                elif child in on_stack:
                    low[node] = min(low[node], order[child])
                continue
            work.pop()
            if work:
                low[work[-1][0]] = min(low[work[-1][0]], low[node])
            if low[node] != order[node]:
                continue
            component = []
            while True:
                member = stack.pop()
                on_stack.discard(member)
                component.append(member)
                if member == node:
                    break
            if len(component) > 1 or node in holds.get(node, ()):
                found.update(component)
    return frozenset(found)


class _Frame:
    """Where one function keeps the tables it builds and those its calls build for it."""

    def __init__(self, body: _Function, storages: Mapping[int, FunctionStorage]):
        analysis = body.analysis
        self.body = body
        function = body.function
        self.disabled = function.index in analysis.resumable or function.has_goto
        # by expression, the operations building tables this frame can keep, with the fields they take
        self.builds: dict[int, tuple[ir.Allocate[ir.Lowered] | ir.Call[ir.Lowered] | ir.Compute[ir.Lowered], int]] = {}
        for op in body.operations:
            if isinstance(op, ir.Allocate):
                self.builds[op.source.expression] = (op, op.fields if op.fields <= MAX_KEYS else 0)
            elif isinstance(op, (ir.Call, ir.Compute)) and self.is_direct(op):
                self.builds[op.source.expression] = (op, self.taken(op, storages))
        # a table in a cycle of tables holding each other is one of many at once, which one frame's storage for it
        # can't hold
        self.cyclic = self.find_cyclic()
        self.returned, self.result_fields = self.results()
        # the tables nothing keeps past the frame, whether or not their size lets the frame hold them
        unkept = [expression for expression, (op, _) in self.builds.items() if body.demand(op.result).framed()]
        framed = [expression for expression in unkept
                  if self.builds[expression][1] and not self.disabled and expression not in self.cyclic]
        lingering = self.linger(unkept)
        self.local = {expression: self.builds[expression][1] for expression in framed if expression not in lingering}
        self.arena = {expression: self.builds[expression][1] for expression in framed if expression in lingering}

    def find_cyclic(self) -> frozenset[int]:
        """The expressions building tables of the frame's that can hold, through what they hold, a table of their
        own constructor."""
        body = self.body
        made = {expression: {expression} if isinstance(op, ir.Allocate)
                else body.analysis.constructors(body.function.index, op.result)
                for expression, (op, _) in self.builds.items()}

        def built(value: ir.Value) -> set[int]:
            found: set[int] = set()
            for origin in body.origins.get(value, frozenset()):
                if origin.op is not None and origin.op.source.expression in made:
                    found |= made[origin.op.source.expression]
            return found

        holds: dict[int, set[int]] = {}
        contents: list[tuple[set[int], set[int], int]] = []
        for owner, value, depth in body.stores:
            holders = built(owner)
            if depth:
                contents.append((holders, built(value), depth))
                continue
            held = built(value)
            for holder in holders if held else ():
                holds.setdefault(holder, set()).update(held)
        # a holder of the tables at some depth in a table holds them, as of every store
        changed = bool(contents)
        while changed:
            changed = False
            for holders, tables, depth in contents:
                held = _at_depth(holds, tables, depth)
                for holder in holders if held else ():
                    if not held <= holds.get(holder, set()):
                        holds.setdefault(holder, set()).update(held)
                        changed = True
        cyclic = _cyclic(holds)
        return frozenset(expression for expression, constructors in made.items() if constructors & cyclic)

    def is_direct(self, op: Invocation[ir.Lowered]) -> bool:
        return isinstance(op, ir.Call) and isinstance(op.target, ir.Direct) \
            or op.result in self.body.analysis.direct_calls[self.body.function.index]

    def taken(self, op: Invocation[ir.Lowered], storages: Mapping[int, FunctionStorage]) -> int:
        """The fields the storage a call passes for its result takes, 0 where its callee takes none."""
        functions = self.body.known(op)
        if functions is None or len(functions) != 1:
            return 0
        (function,) = functions
        storage = storages.get(function)
        return storage.result_fields if storage is not None else 0

    def results(self) -> tuple[frozenset[int], int]:
        """The expressions building the tables the function returns, where its caller can pass storage for them,
        and the fields that storage takes."""
        if self.disabled:
            return frozenset(), 0
        body = self.body
        sites: set[int] = set()
        for end in body.returns:
            for value in end.values.values():
                sites.update(origin.op.source.expression for origin in body.origins.get(value, frozenset())
                             if origin.op is not None)
        # a table one of them holds lasts as long as the caller's storage, which it doesn't take itself: it is the
        # heap's
        if not sites or not sites <= self.builds.keys():
            return frozenset(), 0
        for expression in sites:
            op, fields = self.builds[expression]
            demand = body.demand(op.result)
            if not fields or demand != RESULT or op.source.region != () \
                    or expression in self.cyclic:
                return frozenset(), 0
        tail_sites = {end.source for end in body.returns}
        if len(sites) != 1 and not sites <= tail_sites:
            return frozenset(), 0
        return frozenset(sites), max(self.builds[expression][1] for expression in sites)

    def linger(self, unkept: list[int]) -> set[int]:
        """The tables nothing keeps past the frame that outlive the iteration of the loop building them."""
        body = self.body
        regions = {expression: self.builds[expression][0].source.region for expression in unkept}
        lingering = {expression for expression in unkept if self.builds[expression][0].source.repeated}

        def built(value: ir.Value) -> Iterator[int]:
            for origin in body.origins.get(value, frozenset()):
                if origin.op is not None and origin.op.source.expression in regions:
                    yield origin.op.source.expression

        def outlives(expression: int, region: Region) -> bool:
            own = regions[expression]
            return bool(own) and region[:len(own)] != own

        held: dict[int, set[int]] = {}

        def hold(holders: Iterator[int], values: Iterator[int]) -> None:
            found = list(values)
            for holder in holders:
                for expression in found:
                    held.setdefault(holder, set()).add(expression)
                    # a table held by one of another region outlives its own loop's iteration as long as the holder
                    # lasts
                    if outlives(expression, regions[holder]):
                        lingering.add(expression)

        for op in body.operations:
            match op:
                case ir.Store(binding, value) if isinstance(binding, (LocalRef, ir.Cell)):
                    region = body.function.regions.get(binding, ())
                    lingering.update(expression for expression in built(value) if outlives(expression, region))
        def outside(owner: ir.Value) -> bool:
            """Whether owner can be a table the frame doesn't keep: a store into what can be no table stores
            nothing."""
            for origin in body.origins.get(owner, frozenset({ELSEWHERE})):
                if origin.op is not None:
                    if origin.op.source.expression not in regions:
                        return True
                elif origin.position is not None or body.analysis.constructors(body.function.index, owner):
                    return True
            return False

        # by holder, the tables some depth into which it holds as well
        contents: list[tuple[ir.Value, ir.Value, int]] = []
        for owner, value, depth in body.stores:
            if depth:
                contents.append((owner, value, depth))
                continue
            # a table held by one the frame doesn't keep outlives its loop's iteration
            if outside(owner):
                lingering.update(expression for expression in built(value) if regions[expression])
            hold(built(owner), built(value))
        changed = bool(contents)
        while changed:
            changed = False
            for owner, value, depth in contents:
                each = _at_depth(held, set(built(value)), depth)
                if outside(owner) and not each <= lingering:
                    lingering.update(expression for expression in each if regions[expression])
                holders = list(built(owner))
                if any(not each <= held.get(holder, set()) for holder in holders):
                    hold(iter(holders), iter(each))
                    changed = True
        # what a lingering table holds lingers with it
        pending = list(lingering)
        while pending:
            for expression in held.get(pending.pop(), ()):
                if expression not in lingering:
                    lingering.add(expression)
                    pending.append(expression)
        return lingering


class StorageAnalysis:
    def __init__(self, functions: dict[int, ir.Function[ir.Lowered]], resumable: AbstractSet[int],
                 invocations: dict[int, FunctionFacts],
                 callees: dict[int, dict[ir.Value, Callees]], facts: dict[str, Builtin],
                 direct_calls: dict[int, dict[ir.Value, int]], flow: ValueFlow, reach: Mapping[int, Reach]):
        self.functions = functions
        # calls through a value, and operators, that surely reach one cart function straight through its native
        # entry, by their result
        self.direct_calls = direct_calls
        self.facts = facts
        self.resumable = resumable
        self.invocations = invocations
        self.callees = callees
        self.flow = flow
        bodies = self.contexts_bodies(reach)
        self.body_functions = [body.function.index for body in bodies]
        self.call_summaries = self.summarise(bodies)
        by_function: dict[int, list[_Body]] = {}
        for body in bodies:
            by_function.setdefault(body.function.index, []).append(body)
        self.bodies = {index: _Function(self, found) for index, found in by_function.items()}
        storages: dict[int, FunctionStorage] = {}
        # a callee taking storage for its result lets its callers pass theirs in turn, until none changes
        while True:
            frames = {index: _Frame(body, storages) for index, body in self.bodies.items()}
            found = {index: FunctionStorage(frame.local, frame.arena, frame.returned, frame.result_fields,
                                            frame.disabled) for index, frame in frames.items()}
            if found == storages:
                break
            storages = found
        self.summaries = storages
        self.frame_holders = self.holders(frames)

    def contexts_bodies(self, reach: Mapping[int, Reach]) -> list[_Body]:
        """A body for each set of a function's contexts whose calls enter the same contexts, which sum up alike:
        what a call passes and hands back follows the contexts the solve found it enters there, rather than every
        function its callee can be in any. A function no context ran has one body, whose calls enter nothing."""
        ran = {context for contexts in reach.values() for context in contexts}
        grouped: dict[int, dict[tuple[frozenset[Context], ...], list[Context]]] = {}
        calls = {index: list(self.callees[index]) for index in self.functions}
        for index in self.functions:
            groups = grouped[index] = {}
            for context in reach[index]:
                # a retired context's calls are another's now, and one that ran nothing has no calls
                signature = tuple(frozenset(each for each in self.flow.entered.get((context, result), ())
                                            if each in ran) for result in calls[index])
                groups.setdefault(signature, []).append(context)
            if not groups:
                groups[tuple(frozenset() for _ in calls[index])] = []
        number = {context: body for body, contexts in enumerate(
            contexts for groups in grouped.values() for contexts in groups.values()) for context in contexts}
        bodies: list[_Body] = []
        for index, groups in grouped.items():
            for signature, contexts in groups.items():
                entered = {result: frozenset(number[each] for each in found)
                           for result, found in zip(calls[index], signature)}
                bodies.append(_Body(self, self.functions[index], frozenset(contexts), entered))
        return bodies

    def summarise(self, bodies: list[_Body]) -> list[Summary]:
        """Each body's summary, from its callees' up, until none changes."""
        summaries = [Summary()] * len(bodies)
        calling = {index: [callee for callees in body.entered.values() for callee in callees]
                   for index, body in enumerate(bodies)}
        callers: dict[int, set[int]] = {}
        for index, callees in calling.items():
            for callee in callees:
                callers.setdefault(callee, set()).add(index)
        # callees before their callers, each call cycle in rounds: a body is summed up again only after a change
        # of a callee on its cycle, and once for all the changes of a round, rather than at once for each, which on a
        # cycle of most of the cart's functions sums each up again for every other
        for component in call_components({index: body.function for index, body in enumerate(bodies)}, calling):
            members = frozenset(component.members)
            pending = deque(component.members)
            queued = set(members)
            while pending:
                index = pending.popleft()
                queued.discard(index)
                body = bodies[index]
                body.find_origins(summaries)
                body.find_demands(summaries)
                summary = body.summary()
                if summary == summaries[index]:
                    continue
                summaries[index] = summary
                for caller in sorted(callers.get(index, set()) & members - queued):
                    queued.add(caller)
                    pending.append(caller)
        return summaries

    def holders(self, frames: Mapping[int, _Frame]) -> frozenset[int]:
        """The constructors of the tables that can hold one kept in a frame, or in the storage a caller passes:
        their slots keep what they hold as values, as the frame's end doesn't free it."""
        builds: dict[int, set[int]] = {}
        for index, frame in frames.items():
            builds[index] = {*frame.local, *frame.arena, *frame.returned}

        def constructors(index: int, expression: int, seen: frozenset[tuple[int, int]]) -> set[int]:
            # an Allocate's expression is its constructor; a call's, what its callee builds in the storage passed
            op = frames[index].builds[expression][0]
            if isinstance(op, ir.Allocate):
                return {expression}
            found: set[int] = set()
            for callee in frames[index].body.known(op) or ():
                for each in frames[callee].returned:
                    if (callee, each) not in seen:
                        found |= constructors(callee, each, seen | {(callee, each)})
            return found

        framed: set[int] = set()
        for index, expressions in builds.items():
            for expression in expressions:
                framed |= constructors(index, expression, frozenset())
        # by function, the argument positions a caller can pass a table kept in a frame at
        passes: dict[int, set[int]] = {index: set() for index in frames}

        def may_be_framed(index: int, value: ir.Value) -> bool:
            for origin in frames[index].body.origins.get(value, frozenset({ELSEWHERE})):
                if origin.op is not None:
                    if origin.op.source.expression in builds[index]:
                        return True
                elif origin.position is not None:
                    if origin.position in passes[index]:
                        return True
                elif not origin.lasting and self.constructors(index, value) & framed:
                    return True
            return False

        changed = True
        while changed:
            changed = False
            for index, frame in frames.items():
                body = frame.body
                for op in body.operations:
                    if not isinstance(op, (ir.Call, ir.Compute)) or op.result not in body.callees:
                        continue
                    arguments = passed(op)
                    functions = body.known(op)
                    if arguments is None or functions is None:
                        continue
                    for value, positions in _positions(arguments):
                        if not may_be_framed(index, value):
                            continue
                        for function in functions:
                            if not passes[function].issuperset(positions):
                                passes[function].update(positions)
                                changed = True
        stores = {index: frame.body.stores for index, frame in frames.items()}
        found: set[int] = set()
        changed = True
        while changed:
            changed = False
            for index, frame in frames.items():
                for owner, value, depth in stores[index]:
                    # what a table holds can be kept in a frame where the table is one of the holders found
                    if not (may_be_framed(index, value) if not depth
                            else self.constructors(index, value) & found):
                        continue
                    # a holder outliving the frame would have made what it holds outlive it too
                    for origin in frame.body.origins.get(owner, frozenset()):
                        if origin.op is None or not frame.body.demand(origin.op.result).framed():
                            continue
                        holders = {origin.op.source.expression} if isinstance(origin.op, ir.Allocate) \
                            else self.constructors(index, origin.op.result)
                        if not holders <= found:
                            found |= holders
                            changed = True
        return frozenset(found)

    def context_constructors(self, contexts: frozenset[Context], value: ir.Value) -> frozenset[int]:
        """The constructors of the tables the solve finds value can be in these contexts."""
        return frozenset(each.site for context in contexts for each in self.flow.context_value(context, value)
                         if isinstance(each, Table))

    def constructors(self, function: int, value: ir.Value) -> set[int]:
        """The constructors of the tables the solve finds value can be."""
        return {each.site for body in Body for each in self.flow.body_value(function, body, value)
                if isinstance(each, Table)}

    def function_id(self, ident: int) -> FunctionStorage:
        return self.summaries[ident]
