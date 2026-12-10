from collections import defaultdict
"""Type inference for a function's locals: the set of Lua types each one can hold.

A type is a set of the runtime's tags (nil, boolean, number, ...), as a bitmask; the empty set is "nothing
seen yet" and ANY is every tag. Booleans are split into true and false, so `c and x or y` knows the false
that `c and x` can give is replaced by y. Each local's type is the union of the types of everything assigned to it,
worked out to a fixed point starting from the empty set, so self-referencing updates like `x = x + 1` keep
the type the rest of their assignments give them. Locals that only ever hold numbers live in raw fixed-point
C variables.

Expressions whose type isn't known here are ANY: parameters, upvalues, globals, table fields and the results
of calls into Lua code.
"""
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Callable, Iterable, Iterator as Iterating, Mapping, Optional

from . import ast, ir
from .resolve import FunctionInfo, GlobalRef, Resolution
from .effect_facts import builtin_effects
from .invocation import Invocations
from .lattice import ANY, TypeSummaries, ANY_SHAPE, Body
from .flow_facts import FunctionFacts, OperationKey, Reach, operation_key, project_body
from .function_index import FunctionIndex
from .layout import MAX_KEYS
from .valueflow import EveryGlobal, Fn, GlobalReads, Iterator, Native, Reached


class FunctionAnalyses:
    def __init__(self, res: Resolution, functions: dict[int, ir.Function[ir.Lowered]], summaries: TypeSummaries,
                 reach: Mapping[int, Reach]):
        valid = {res.main.index} | {info.index for info in res.functions.values()}
        if functions.keys() - valid:
            raise ValueError('function is not part of the resolution')
        self.summaries = summaries
        # what the solve ran of each function, which every rewrite of the lowered code keeps (flow_facts.Reach)
        self.reach = reach
        self.functions: dict[int, ir.Function[ir.Lowered]] = {}
        self.bodies: dict[tuple[int, Body], FunctionFacts] = {}
        self.rewrite(functions)

    def rewrite(self, functions: dict[int, ir.Function[ir.Lowered]]) -> None:
        flow = self.summaries.flow
        if flow is None:
            raise ValueError('function projection requires a solved control-flow graph')
        if functions.keys() != self.functions.keys() and self.functions:
            raise ValueError('rewritten functions must preserve the compilation function set')
        for fid, function in functions.items():
            if self.functions.get(fid) is function:
                continue
            generic = flow.body_contexts(fid, Body.GENERIC)
            direct = flow.body_contexts(fid, Body.DIRECT)
            index = FunctionIndex(function)
            self.bodies[fid, Body.GENERIC] = project_body(index, self.summaries, Body.GENERIC, self.reach[fid])
            if direct:
                self.bodies[fid, Body.DIRECT] = self.bodies[fid, Body.GENERIC] if direct == generic \
                    else project_body(index, self.summaries, Body.DIRECT, self.reach[fid])
            else:
                self.bodies.pop((fid, Body.DIRECT), None)
        self.functions = dict(functions)

    def grown(self, functions: dict[int, ir.Function[ir.Lowered]], summaries: TypeSummaries) -> None:
        """The analyses once constructors grew slots, given the summaries with the keys they now have: only the
        functions with grown constructors are projected again, as nothing but the keys their facts carry changed for
        the others."""
        self.summaries = summaries
        shape_keys = MappingProxyType(summaries.shape_keys)
        kept = {id(facts): replace(facts, shape_keys=shape_keys) for facts in self.bodies.values()}
        self.bodies = {key: kept[id(facts)] for key, facts in self.bodies.items()}
        self.rewrite(functions)

    def body(self, function: int, role: Body = Body.GENERIC) -> FunctionFacts:
        return self.bodies[function, role]

    def index(self, function: int) -> FunctionIndex:
        return self.bodies[function, Body.GENERIC].index


@dataclass(frozen=True)
class _Step:
    """What an operation does to the start order: the globals it can read, the one it assigns and the functions it
    calls."""
    reads: frozenset[str]
    store: Optional[str]
    called: tuple[int, ...]


@dataclass(frozen=True)
class _Operation:
    # how many callees or handlers the solve had found for it, which only grow, and what it read through the global
    # table: its step is asked again only once either changes
    asked: int
    through: frozenset[str]
    step: _Step


@dataclass(frozen=True)
class _Summary:
    writes: frozenset[str]
    reads: frozenset[str]
    returns: bool
    # the globals it assigns anywhere it gets to, which a main chunk that never returns leaves assigned
    assigns: frozenset[str]
    # what each function it calls outside its own cycle of calls gave it: a summary holds in a later round only
    # where each gives what it gave
    given: tuple[tuple[int, '_Summary'], ...]


@dataclass(frozen=True)
class _Joined:
    """What a step's callees read, and what all of them surely write (call_all)."""
    reads: frozenset[str]
    writes: frozenset[str]
    # the summaries of those outside the caller's cycle, which the caller's summary records as given
    given: tuple[tuple[int, _Summary], ...]


@dataclass(frozen=True)
class _Cycle:
    """The summaries the functions of a cycle gave last, and the steps' callees joined while they hold, as the
    same tuple of callees is called from many steps."""
    summaries: Mapping[int, _Summary]
    joined: dict[tuple[int, ...], _Joined] = field(default_factory=dict)


# builtins that run the cart's own code before they return, through the functions they're given. menuitem
# only keeps its callback for the pause menu, which can't open before _init.
class _StartOrder:
    """Kept across the rounds of the solve, as each round only adds callees, handlers and global reads: a round asks
    again only the operations those changed, and sums up again only the functions whose operations changed or whose
    callees gave something else."""

    def __init__(self, functions: dict[int, ir.Function[ir.Solved]], summaries: TypeSummaries, tracked: frozenset[str],
                 callees: dict[tuple[int, ir.Value], Reached],
                 handled: dict[tuple[int, OperationKey], Reached]):
        self.functions, self.summaries, self.tracked = functions, summaries, tracked
        self.callees, self.handled = callees, handled
        self.global_reads: Callable[[int, ir.Operation[ir.Solved]], GlobalReads]
        self.invocations: dict[int, Invocations[ir.Solved]] = {}
        # an operation is asked again whenever its callees grow, and an operator a cart's degenerate values reach can
        # run every builtin as its metamethod
        self.builtin_runs: dict[str, bool] = {}
        self.operations: dict[int, list[_Operation]] = {}
        # by block, the steps that do anything
        self.programs: dict[int, tuple[tuple[_Step, ...], ...]] = {}
        # each function's own part of reads_of, which every function that reaches it shares
        self.own: dict[int, tuple[frozenset[str], frozenset[int]]] = {}
        self.callers: dict[int, set[int]] = defaultdict(set)
        self.local_reads: dict[int, frozenset[str]] = {}
        self.previous: dict[int, _Summary] = {}
        # the cart's functions among the part merged operations reach, which they share (Reached), by the set and its
        # size: it only grows, and is most of what a cart's operations reach once calls are merged
        self.merged_functions: dict[tuple[int, int], list[int]] = {}
        self.changed: set[int] = set()
        self.cache: dict[int, _Summary] = {}
        # by a step's callees none of which is in the caller's cycle, their join from cache while it holds
        self.joined: dict[tuple[int, ...], _Joined] = {}

    def runs_builtin_code(self, name: str) -> bool:
        runs = self.builtin_runs.get(name)
        if runs is None:
            effect = builtin_effects(name, self.summaries)
            runs = self.builtin_runs[name] = effect.callbacks or effect.unknown
        return runs

    def runs_unknown(self, fid: int, op: ir.Operation[ir.Solved]) -> bool:
        if isinstance(op, ir.IterationStep):
            # what the loop turns out to be is only known once solved: a builtin's walk can take __pairs, __ipairs
            # or __eq, and a call runs what it reached
            return self.summaries.may_define("__pairs", "__ipairs", "__eq") or any(
                isinstance(callee, Native) and self.runs_builtin_code(callee.name)
                or isinstance(callee, Iterator) and self.summaries.may_define("__eq")
                for callee in self.callees.get((fid, op.result), ()))
        if isinstance(op, ir.Call):
            if isinstance(op.target, (ir.Indirect, ir.Method)):
                # a table's __call handlers are among what the call reached, so the table itself runs nothing
                return any(isinstance(callee, Native) and self.runs_builtin_code(callee.name)
                           or isinstance(callee, Iterator) and self.summaries.may_define("__eq")
                           for callee in self.callees.get((fid, op.result), ()))
            if isinstance(op.target, ir.Builtin):
                return self.runs_builtin_code(op.target.name)
        if isinstance(op, (ir.Compute, ir.LoadIndex, ir.StoreIndex)):
            # an operator or index runs the metamethods the solve found it ran, as a call runs what it reached
            return any(isinstance(handler, Native) and self.runs_builtin_code(handler.name)
                       for handler in self.handled.get((fid, operation_key(op)), ()))
        invocations = self.invocations.get(fid)
        if invocations is None:
            function = self.functions[fid]
            invocations = self.invocations[fid] = Invocations(
                self.summaries, lambda _: ANY, lambda _: ANY_SHAPE,
                {value: op for block in function.blocks for op in block.operations for value in ir.results(op)})
        return invocations.runs_code(op)

    def asked(self, fid: int, op: ir.Operation[ir.Solved]) -> int:
        """How many callees or handlers the solve has found for op, which is all of the solve its step asks but
        what it reads through the global table."""
        if isinstance(op, ir.IterationStep) or isinstance(op, ir.Call) and isinstance(op.target, (ir.Indirect, ir.Method)):
            return len(self.callees.get((fid, op.result), ()))
        if isinstance(op, (ir.Compute, ir.LoadIndex, ir.StoreIndex)):
            return len(self.handled.get((fid, operation_key(op)), ()))
        return 0

    def through_table(self, fid: int, op: ir.Operation[ir.Solved]) -> frozenset[str]:
        """The globals op reads through the global table held as a value."""
        reads = self.global_reads(fid, op)
        return self.tracked if reads is EveryGlobal.EVERY else reads

    def called(self, fid: int, op: ir.Operation[ir.Solved]) -> list[int]:
        if isinstance(op, (ir.Compute, ir.LoadIndex, ir.StoreIndex)):
            return self.reached_functions(self.handled.get((fid, operation_key(op))))
        if isinstance(op, ir.IterationStep):
            return self.reached_functions(self.callees.get((fid, op.result)))
        if not isinstance(op, ir.Call):
            return []
        if isinstance(op.target, ir.Direct):
            return [op.target.function]
        if isinstance(op.target, (ir.Indirect, ir.Method)):
            # a call the solve never reached runs nothing before a read that finds a global nil
            return self.reached_functions(self.callees.get((fid, op.result)))
        return []

    def reached_functions(self, reached: Optional[Reached]) -> list[int]:
        """The cart's functions among what reached holds, in its order."""
        if reached is None:
            return []
        merged = reached.merged
        key = (id(merged), len(merged))
        shared = self.merged_functions.get(key)
        if shared is None:
            shared = self.merged_functions[key] = [value.function for value in merged if isinstance(value, Fn)]
        return shared + [value.function for value in reached.apart if value not in merged and isinstance(value, Fn)]

    def step(self, fid: int, op: ir.Operation[ir.Solved], through: frozenset[str]) -> _Step:
        reads = self.tracked | through if self.runs_unknown(fid, op) else through
        if isinstance(op, ir.Load) and isinstance(op.binding, GlobalRef) and op.binding.name not in reads:
            reads = reads | {op.binding.name}
        store = op.binding.name if isinstance(op, ir.Store) and isinstance(op.binding, GlobalRef) else None
        return _Step(reads, store, tuple(self.called(fid, op)))

    def build(self, fid: int) -> None:
        """Asks again each operation of fid whose callees, handlers or global reads changed since it was last
        asked, and records fid as changed if any of their steps did."""
        previous = self.operations.get(fid)
        operations: list[_Operation] = []
        changed = previous is None
        for op in (op for block in self.functions[fid].blocks for op in block.operations):
            asked, through = self.asked(fid, op), self.through_table(fid, op)
            before = previous[len(operations)] if previous is not None else None
            if before is not None and before.asked == asked and before.through == through:
                operations.append(before)
                continue
            step = self.step(fid, op, through)
            changed = changed or before is None or step != before.step
            operations.append(_Operation(asked, through, step))
        self.operations[fid] = operations
        if not changed:
            return
        self.changed.add(fid)
        steps = iter(operation.step for operation in operations)
        program = []
        for block in self.functions[fid].blocks:
            block_steps = (next(steps) for _ in block.operations)
            program.append(tuple(step for step in block_steps if step.reads or step.store is not None or step.called))
        self.programs[fid] = tuple(program)
        calls = frozenset(called for operation in operations for called in operation.step.called)
        if fid in self.own:
            for callee in self.own[fid][1] - calls:
                self.callers[callee].discard(fid)
        for callee in calls:
            self.callers[callee].add(fid)
        self.own[fid] = (frozenset(read for operation in operations for read in operation.step.reads), calls)

    def program(self, fid: int) -> tuple[tuple[_Step, ...], ...]:
        if fid not in self.operations:
            self.build(fid)
        return self.programs[fid]

    def refresh(self) -> None:
        """Asks again the functions followed so far, and forgets what the functions reaching those that changed
        read: the rest read what they did."""
        self.changed = set()
        for fid in list(self.operations):
            self.build(fid)
        pending = list(self.changed)
        reaching = set(pending)
        while pending:
            for caller in self.callers[pending.pop()]:
                if caller not in reaching:
                    reaching.add(caller)
                    pending.append(caller)
        for fid in reaching:
            self.local_reads.pop(fid, None)

    def own_reads(self, fid: int) -> tuple[frozenset[str], frozenset[int]]:
        """The globals fid's own operations can read, and the functions they call."""
        if fid not in self.operations:
            self.build(fid)
        return self.own[fid]

    def reads_of(self, fid: int) -> frozenset[str]:
        found = self.local_reads.get(fid)
        if found is None:
            pending = [fid]
            seen: set[int] = set()
            reads: set[str] = set()
            while pending:
                current = pending.pop()
                if current in seen:
                    continue
                seen.add(current)
                own, calls = self.own_reads(current)
                reads |= own
                pending.extend(calls)
            found = self.local_reads[fid] = frozenset(reads)
        return found

    def summary(self, fid: int) -> _Summary:
        found = self.cache.get(fid)
        if found is None:
            self.summarize_reaching(fid)
            found = self.cache[fid]
        return found

    def summarize_reaching(self, fid: int) -> None:
        """Sums up fid and every function it reaches that isn't yet, a cycle of functions calling each other at a
        time, each after the functions it calls (Tarjan's components, with a stack of its own as a cart's call
        chains can be deeper than Python's)."""
        index: dict[int, int] = {}
        low: dict[int, int] = {}
        stack: list[int] = []
        on_stack: set[int] = set()
        walk: list[tuple[int, Iterating[int]]] = []

        def visit(node: int) -> None:
            index[node] = low[node] = len(index)
            stack.append(node)
            on_stack.add(node)
            walk.append((node, iter(sorted(self.own_reads(node)[1]))))
        visit(fid)
        while walk:
            node, callees = walk[-1]
            callee = next(callees, None)
            if callee is not None:
                if callee in self.cache:
                    continue
                if callee not in index:
                    visit(callee)
                elif callee in on_stack:
                    low[node] = min(low[node], index[callee])
                continue
            walk.pop()
            if walk:
                caller = walk[-1][0]
                low[caller] = min(low[caller], low[node])
            if low[node] != index[node]:
                continue
            members: list[int] = []
            while True:
                member = stack.pop()
                on_stack.discard(member)
                members.append(member)
                if member == node:
                    break
            self.summarize_component(sorted(members))

    def summarize_component(self, members: list[int]) -> None:
        """The summaries of functions that call each other, each sure of no more than the others are: a call of
        one of them starts out writing nothing and reading all it can, and the summaries are taken again from the
        last ones until none changes. Each only gains writes and loses reads, so whichever of them a cart enters
        first, they come to the same."""
        if self.reused(members):
            return
        inside = set(members)
        if len(members) == 1 and members[0] not in self.own_reads(members[0])[1]:
            self.cache[members[0]] = self.summarize(members[0], _Cycle({}))
            return
        current = {fid: _Summary(frozenset(), self.reads_of(fid), True, frozenset(), ()) for fid in members}
        while True:
            cycle = _Cycle(current)
            found = {fid: self.summarize(fid, cycle) for fid in members}
            if all(found[fid].writes == current[fid].writes and found[fid].reads == current[fid].reads
                   for fid in inside):
                break
            current = found
        self.cache.update(found)

    def reused(self, members: list[int]) -> bool:
        """Whether the summaries of a cycle of functions from the last round hold again: none of them changed, and
        each function they call outside it gives what it gave."""
        previous = [self.previous.get(fid) for fid in members]
        if any(summary is None or fid in self.changed for fid, summary in zip(members, previous)):
            return False
        if not all(_gives(self.cache[callee], given) for summary in previous if summary is not None
                   for callee, given in summary.given):
            return False
        for fid, summary in zip(members, previous):
            assert summary is not None
            self.cache[fid] = summary
        return True

    def call_all(self, called: tuple[int, ...], initial: set[str], read: set[str], cycle: _Cycle,
                 given: dict[int, _Summary]) -> set[str]:
        """What surely holds after one of called, each as a call of it takes it: what each of them reads goes from
        initial once, and what all of them write joins it once, as a call can reach hundreds of functions. A function
        of the caller's own cycle gives what it gave last."""
        inside = cycle.summaries
        joins = cycle.joined if any(fid in inside for fid in called) else self.joined
        joined = joins.get(called)
        if joined is None:
            summaries = [inside[fid] if fid in inside else self.cache[fid] for fid in called]
            joined = joins[called] = _Joined(
                frozenset().union(*(summary.reads for summary in summaries)),
                frozenset.intersection(*(summary.writes for summary in summaries)),
                tuple((fid, self.cache[fid]) for fid in called if fid not in inside))
        for fid, summary in joined.given:
            given.setdefault(fid, summary)
        read |= joined.reads - initial
        return initial | joined.writes

    def summarize(self, fid: int, cycle: _Cycle) -> _Summary:
        """The globals a call of fid surely assigns, and those it reads before it assigns them, from a start
        where none are. What a call starts with only adds to the first and takes from the second, so one summary
        serves every call: told apart by what each starts with, a cart whose calls start with many different
        sets would follow each function again for every one."""
        read: set[str] = set()
        given: dict[int, _Summary] = {}
        assigns: set[str] = set()
        initial: set[str] = set()
        edges: dict[tuple[int, int], set[str]] = {}
        exits: dict[int, set[str]] = {}
        # by block, the edges into it
        entering: dict[int, list[tuple[int, int]]] = defaultdict(list)
        for block in self.functions[fid].blocks:
            match block.end:
                case ir.Jump(target):
                    entering[target].append((block.index, target))
                case ir.Branch(_, yes, no):
                    entering[yes].append((block.index, yes))
                    entering[no].append((block.index, no))
        program = self.program(fid)
        changed = True
        while changed:
            previous = dict(edges), dict(exits)
            for block, steps in zip(self.functions[fid].blocks, program):
                paths = [edges[edge] for edge in entering[block.index] if edge in edges]
                if block.index == 0:
                    paths.append(initial)
                if not paths:
                    continue
                done = set.intersection(*(set(p) for p in paths))
                for step in steps:
                    read |= step.reads - done
                    if step.store is not None:
                        done.add(step.store)
                        assigns.add(step.store)
                    if step.called:
                        done = self.call_all(step.called, done, read, cycle, given)
                match block.end:
                    case ir.Jump(target):
                        edges[block.index, target] = done
                    case ir.Branch(_, yes, no):
                        edges[block.index, yes] = done
                        edges[block.index, no] = done
                    case ir.Return():
                        exits[block.index] = done
            changed = previous != (edges, exits)
        writes = frozenset(set.intersection(*(set(p) for p in exits.values()))) if exits else frozenset()
        return _Summary(writes, frozenset(read), bool(exits), frozenset(assigns), tuple(sorted(given.items())))

    def initialized(self, main: int, init: Optional[int],
                    global_reads: Callable[[int, ir.Operation[ir.Solved]], GlobalReads]) -> set[str]:
        self.global_reads = global_reads
        self.refresh()
        self.cache = {}
        self.joined = {}
        started = self.summary(main)
        read = set(started.reads)
        done: set[str] = set(started.writes)
        if not started.returns:
            written: set[str] = set().union(*(summary.assigns for summary in self.cache.values()))
            found = written - read
        else:
            if init is not None:
                ran = self.summary(init)
                read |= ran.reads - done
                done |= ran.writes
            found = done - read
        self.previous = self.cache
        return found


def _gives(found: _Summary, given: _Summary) -> bool:
    return found is given or found.writes == given.writes and found.reads == given.reads


def escaping_functions(res: Resolution, chunk: ast.Block, known_globals: dict[str, FunctionInfo],
                       entry_points: tuple[str, ...], uses_env: bool) -> set[str]:
    """Known global functions that can be called other than directly: named anywhere but as a call's function,
    called by the engine, or reachable through the global _ENV."""
    if uses_env:
        return set(known_globals)
    escaping = {name for name in entry_points if name in known_globals}
    called: set[int] = set()

    # parents come before what's inside them, so a call's callee and an assignment's targets are marked first
    for node in res.syntax.nodes(chunk):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            called.add(id(node.func))
        # a known global's one assignment is its definition, not a use
        if isinstance(node, ast.Assign):
            called.update(id(t) for t in node.targets if isinstance(t, ast.Name))
        if isinstance(node, ast.Name) and node.name in known_globals and id(node) not in called \
                and isinstance(res.bindings.get(id(node)), GlobalRef):
            escaping.add(node.name)
    return escaping


def constructor_keys(functions: dict[int, ir.Function[ir.Lowered]]) -> dict[int, tuple[bytes, ...]]:
    # an empty constructor is a shape with no keys yet, which writes after it can grow
    return {op.source.expression: op.keys + op.grown for function in functions.values()
            for block in function.blocks + function.unreachable for op in block.operations
            if isinstance(op, ir.Allocate) and (op.keys or op.array == op.hash == 0)}


def grown_keys(functions: dict[int, ir.Function[ir.Lowered]], analyses: FunctionAnalyses) -> dict[int, set[bytes]]:
    summaries = analyses.summaries
    found: dict[int, set[bytes]] = {}
    for fid in functions:
        # the generic body includes both direct and indirect contexts, so its writes cover every reached entry
        flow = analyses.body(fid)
        for op in flow.operations:
            if not isinstance(op, ir.StoreIndex):
                continue
            key, shapes = flow.constants.get(op.key), flow.shape(op.owner)
            if not isinstance(key, bytes) or shapes.unknown:
                continue
            for site in shapes.sites:
                keys = summaries.shape_keys.get(site)
                if keys is not None and key not in keys:
                    found.setdefault(site, set()).add(key)
    return found


def named_accesses(functions: dict[int, ir.Function[ir.Lowered]], analyses: FunctionAnalyses) -> Iterable[frozenset[int]]:
    """The constructor sites of the tables each access by a constant string key can find, method calls' receivers
    among them, for the accesses whose tables are all known."""
    for fid in functions:
        flow = analyses.body(fid)
        for op in flow.operations:
            if isinstance(op, (ir.LoadIndex, ir.StoreIndex)) and isinstance(flow.constants.get(op.key), bytes):
                shapes = flow.shape(op.owner)
            elif isinstance(op, ir.Call) and isinstance(op.target, ir.Method) and op.arguments.prefix:
                shapes = flow.shape(op.arguments.prefix[0])
            else:
                continue
            if not shapes.unknown:
                yield shapes.sites


def grow_constructors(functions: dict[int, ir.Function[ir.Lowered]], grown: dict[int, set[bytes]]) -> dict[int,
                      ir.Function[ir.Lowered]]:
    """The functions with each constructor given slots for the keys written after it. Only the allocations
    change, so every value and program point keeps its identity, and what the value flow found still holds."""
    def grow(op: ir.Operation[ir.Lowered]) -> ir.Operation[ir.Lowered]:
        if not isinstance(op, ir.Allocate) or op.source.expression not in grown:
            return op
        keys = op.keys + tuple(sorted(grown[op.source.expression]))
        if len(keys) > MAX_KEYS:
            return op
        return replace(op, fields=len(keys), grown=keys[len(op.keys):])

    def block(b: ir.Block[ir.Lowered]) -> ir.Block[ir.Lowered]:
        operations = tuple(grow(op) for op in b.operations)
        return b if operations == b.operations else replace(b, operations=operations)

    result: dict[int, ir.Function[ir.Lowered]] = {}
    for fid, function in functions.items():
        blocks, unreachable = tuple(map(block, function.blocks)), tuple(map(block, function.unreachable))
        changed = blocks != function.blocks or unreachable != function.unreachable
        result[fid] = replace(function, blocks=blocks, unreachable=unreachable) if changed else function
    return result
