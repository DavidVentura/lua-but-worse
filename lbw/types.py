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
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Callable, Iterable, Mapping, Optional

from . import ast, ir
from .resolve import FunctionInfo, GlobalRef, Resolution
from .effect_facts import builtin_effects
from .invocation import Invocations
from .lattice import ANY, TypeSummaries, ANY_SHAPE, Body
from .flow_facts import FunctionFacts, OperationKey, Reach, operation_key, project_body
from .layout import MAX_KEYS
from .valueflow import AbstractValue, EveryGlobal, Fn, GlobalReads, Iterator, Native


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
            self.bodies[fid, Body.GENERIC] = project_body(function, self.summaries, Body.GENERIC, self.reach[fid])
            if direct:
                self.bodies[fid, Body.DIRECT] = self.bodies[fid, Body.GENERIC] if direct == generic \
                    else project_body(function, self.summaries, Body.DIRECT, self.reach[fid])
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
class _Active:
    reads: frozenset[str]


@dataclass(frozen=True)
class _Summary:
    writes: frozenset[str]
    reads: frozenset[str]
    returns: bool
    # the globals it assigns anywhere it gets to, which a main chunk that never returns leaves assigned
    assigns: frozenset[str]
    # what each function it calls gave it, in the order it first asked them: a function still being followed
    # further up gives only what it can read, so which of a cycle's functions is followed first changes what the
    # others sum up to, and a summary holds in a later round only where each gives what it gave
    given: tuple[tuple[int, '_Summary | _Active'], ...]


# builtins that run the cart's own code before they return, through the functions they're given. menuitem
# only keeps its callback for the pause menu, which can't open before _init.
class _StartOrder:
    """Kept across the rounds of the solve, as each round only adds callees, handlers and global reads: a round asks
    again only the operations those changed, and sums up again only the functions whose operations changed or whose
    callees gave something else."""

    def __init__(self, functions: dict[int, ir.Function[ir.Solved]], summaries: TypeSummaries, tracked: frozenset[str],
                 callees: dict[tuple[int, ir.Value], set[AbstractValue]],
                 handled: dict[tuple[int, OperationKey], set[AbstractValue]]):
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
        self.changed: set[int] = set()
        self.cache: dict[int, _Summary] = {}
        self.active: set[int] = set()
        self.read: set[str] = set()
        self.given: dict[int, _Summary | _Active] = {}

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
                {value: op for block in function.blocks for op in block.operations for value in ir.results(op)},
                function.constants)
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
            return [handler.function for handler in self.handled.get((fid, operation_key(op)), ())
                    if isinstance(handler, Fn)]
        if isinstance(op, ir.IterationStep):
            return [callee.function for callee in self.callees.get((fid, op.result), ()) if isinstance(callee, Fn)]
        if not isinstance(op, ir.Call):
            return []
        if isinstance(op.target, ir.Direct):
            return [op.target.function]
        if isinstance(op.target, (ir.Indirect, ir.Method)):
            # a call the solve never reached runs nothing before a read that finds a global nil
            return [callee.function for callee in self.callees.get((fid, op.result), ()) if isinstance(callee, Fn)]
        return []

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
            found = self.cache[fid] = self.reused(fid) or self.summarize(fid)
        return found

    def reused(self, fid: int) -> Optional[_Summary]:
        """fid's summary from the last round, if it holds again: following its callees in the order it first asked
        them, as summarizing it again would, each gives what it gave."""
        previous = self.previous.get(fid)
        if previous is None or fid in self.changed:
            return None
        self.active.add(fid)
        holds = True
        for callee, given in previous.given:
            if callee in self.active:
                holds = _gives(self.reads_of(callee), given)
            else:
                # asked here rather than through summary(), as the calls of a cart's deepest chain each take a frame
                # less
                found = self.cache.get(callee)
                if found is None:
                    found = self.cache[callee] = self.reused(callee) or self.summarize(callee)
                holds = _gives(found, given)
            if not holds:
                break
        self.active.remove(fid)
        return previous if holds else None

    def call_all(self, called: tuple[int, ...], initial: set[str]) -> set[str]:
        """What surely holds after one of called, each as a call of it takes it: what each of them reads goes from
        initial once, and what all of them write joins it once, as a call can reach hundreds of functions."""
        reads: set[str] = set()
        written: list[frozenset[str]] = []
        for fid in called:
            if fid in self.active:
                found = self.reads_of(fid)
                if fid not in self.given:
                    self.given[fid] = _Active(found)
                reads |= found
                written.append(frozenset())
                continue
            summary = self.cache.get(fid)
            if summary is None:
                summary = self.cache[fid] = self.reused(fid) or self.summarize(fid)
            if fid not in self.given:
                self.given[fid] = summary
            reads |= summary.reads
            written.append(summary.writes)
        self.read |= reads - initial
        return initial | frozenset.intersection(*written)

    def summarize(self, fid: int) -> _Summary:
        """The globals a call of fid surely assigns, and those it reads before it assigns them, from a start
        where none are. What a call starts with only adds to the first and takes from the second, so one summary
        serves every call: told apart by what each starts with, a cart whose calls start with many different
        sets would follow each function again for every one."""
        outer, self.read = self.read, set()
        outer_given, self.given = self.given, {}
        self.active.add(fid)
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
                    self.read |= step.reads - done
                    if step.store is not None:
                        done.add(step.store)
                        assigns.add(step.store)
                    if step.called:
                        done = self.call_all(step.called, done)
                match block.end:
                    case ir.Jump(target):
                        edges[block.index, target] = done
                    case ir.Branch(_, yes, no):
                        edges[block.index, yes] = done
                        edges[block.index, no] = done
                    case ir.Return():
                        exits[block.index] = done
            changed = previous != (edges, exits)
        self.active.remove(fid)
        writes = frozenset(set.intersection(*(set(p) for p in exits.values()))) if exits else frozenset()
        summary = _Summary(writes, frozenset(self.read), bool(exits), frozenset(assigns), tuple(self.given.items()))
        self.read, self.given = outer, outer_given
        return summary

    def initialized(self, main: int, init: Optional[int],
                    global_reads: Callable[[int, ir.Operation[ir.Solved]], GlobalReads]) -> set[str]:
        self.global_reads = global_reads
        self.refresh()
        self.cache, self.active, self.read, self.given = {}, set(), set(), {}
        started = self.summary(main)
        self.read |= started.reads
        done: set[str] = set(started.writes)
        if not started.returns:
            written: set[str] = set().union(*(summary.assigns for summary in self.cache.values()))
            found = written - self.read
        else:
            if init is not None:
                ran = self.summary(init)
                self.read |= ran.reads - done
                done |= ran.writes
            found = done - self.read
        self.previous = self.cache
        return found


def _gives(found: '_Summary | frozenset[str]', given: _Summary | _Active) -> bool:
    if isinstance(found, _Summary):
        return isinstance(given, _Summary) and (found is given or found.writes == given.writes
                                                and found.reads == given.reads)
    return isinstance(given, _Active) and (found is given.reads or found == given.reads)


def escaping_functions(res: Resolution, chunk: ast.Block, known_globals: dict[str, FunctionInfo],
                       entry_points: tuple[str, ...], uses_env: bool) -> set[str]:
    """Known global functions that can be called other than directly: named anywhere but as a call's function,
    called by the engine, or reachable through the global _ENV."""
    if uses_env:
        return set(known_globals)
    escaping = {name for name in entry_points if name in known_globals}
    called: set[int] = set()

    # parents come before what's inside them, so a call's callee and an assignment's targets are marked first
    for node in ast.nodes(chunk.stmts):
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
