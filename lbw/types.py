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
from dataclasses import replace
from types import MappingProxyType
from typing import Callable, Iterable, Optional

from . import ast, ir
from .resolve import FunctionInfo, GlobalRef, Resolution
from .effect_facts import builtin_effects
from .invocation import Invocations
from .lattice import ANY, TypeSummaries, ANY_SHAPE, Body
from .flow_facts import FunctionFacts, OperationKey, operation_key, project_body
from .layout import MAX_KEYS
from .valueflow import AbstractValue, EveryGlobal, Fn, GlobalReads, Iterator, Native


class FunctionAnalyses:
    def __init__(self, res: Resolution, functions: dict[int, ir.Function], summaries: TypeSummaries):
        valid = {res.main.index} | {info.index for info in res.functions.values()}
        if functions.keys() - valid:
            raise ValueError('function is not part of the resolution')
        self.summaries = summaries
        self.functions: dict[int, ir.Function] = {}
        self.bodies: dict[tuple[int, Body], FunctionFacts] = {}
        self.rewrite(functions)

    def rewrite(self, functions: dict[int, ir.Function]) -> None:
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
            self.bodies[fid, Body.GENERIC] = project_body(function, self.summaries, Body.GENERIC)
            if direct:
                self.bodies[fid, Body.DIRECT] = self.bodies[fid, Body.GENERIC] if direct == generic \
                    else project_body(function, self.summaries, Body.DIRECT)
            else:
                self.bodies.pop((fid, Body.DIRECT), None)
        self.functions = dict(functions)

    def grown(self, functions: dict[int, ir.Function], summaries: TypeSummaries) -> None:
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


# builtins that run the cart's own code before they return, through the functions they're given. menuitem
# only keeps its callback for the pause menu, which can't open before _init.
class _StartOrder:
    def __init__(self, functions: dict[int, ir.Function], summaries: TypeSummaries, tracked: set[str],
                 callees: dict[tuple[int, ir.Value], set[AbstractValue]],
                 handled: dict[tuple[int, OperationKey], set[AbstractValue]],
                 global_reads: Callable[[int, ir.Operation], GlobalReads]):
        self.functions, self.summaries, self.tracked, self.callees = functions, summaries, tracked, callees
        self.handled, self.global_reads = handled, global_reads
        self.table_reads: dict[tuple[int, int], frozenset[str]] = {}
        self.invocations = {fid: Invocations(summaries, lambda _: ANY, lambda _: ANY_SHAPE,
                                            {value: op for block in function.blocks for op in block.operations
                                             for value in ir.results(op)}, function.constants)
                            for fid, function in functions.items()}
        self.read: set[str] = set()
        self.active: set[int] = set()
        self.local_reads: dict[int, set[str]] = {}
        self.cache: dict[int, tuple[frozenset[str], frozenset[str]]] = {}
        self.written: set[str] = set()
        self.nonreturning: set[int] = set()
        # an operation is asked again on every pass over its function, and an operator a cart's degenerate values
        # reach can run every builtin as its metamethod
        self.builtin_runs: dict[str, bool] = {}
        self.unknowns: dict[tuple[int, int], bool] = {}
        # each function's own part of reads_of, which every function that reaches it shares
        self.own: dict[int, tuple[frozenset[str], frozenset[int]]] = {}

    def runs_builtin_code(self, name: str) -> bool:
        runs = self.builtin_runs.get(name)
        if runs is None:
            effect = builtin_effects(name, self.summaries)
            runs = self.builtin_runs[name] = effect.callbacks or effect.unknown
        return runs

    def unknown(self, fid: int, op: ir.Operation) -> bool:
        key = (fid, id(op))
        found = self.unknowns.get(key)
        if found is None:
            found = self.unknowns[key] = self.runs_unknown(fid, op)
        return found

    def runs_unknown(self, fid: int, op: ir.Operation) -> bool:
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
        return self.invocations[fid].runs_code(op)

    def through_table(self, fid: int, op: ir.Operation) -> frozenset[str]:
        """The globals op reads through the global table held as a value."""
        key = (fid, id(op))
        found = self.table_reads.get(key)
        if found is None:
            reads = self.global_reads(fid, op)
            found = self.table_reads[key] = frozenset(self.tracked) if reads is EveryGlobal.EVERY else reads
        return found

    def called(self, fid: int, op: ir.Operation) -> list[int]:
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

    def own_reads(self, fid: int) -> tuple[frozenset[str], frozenset[int]]:
        """The globals fid's own operations can read, and the functions they call."""
        found = self.own.get(fid)
        if found is None:
            reads: set[str] = set()
            calls: set[int] = set()
            for block in self.functions[fid].blocks:
                for op in block.operations:
                    if self.unknown(fid, op):
                        reads |= self.tracked
                    reads |= self.through_table(fid, op)
                    if isinstance(op, ir.Load) and isinstance(op.binding, GlobalRef):
                        reads.add(op.binding.name)
                    calls.update(self.called(fid, op))
            found = self.own[fid] = (frozenset(reads), frozenset(calls))
        return found

    def reads_of(self, fid: int) -> set[str]:
        if fid not in self.local_reads:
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
            self.local_reads[fid] = reads
        return self.local_reads[fid]

    def call(self, fid: int, initial: set[str]) -> set[str]:
        if fid in self.active:
            self.read |= self.reads_of(fid) - initial
            return initial
        summary = self.cache.get(fid)
        if summary is None:
            summary = self.cache[fid] = self.summarize(fid)
        writes, reads = summary
        self.read |= reads - initial
        return initial | writes

    def call_all(self, called: list[int], initial: set[str]) -> set[str]:
        """What surely holds after one of called, each as call() takes it: what each of them reads goes from
        initial once, and what all of them write joins it once, as a call can reach hundreds of functions."""
        reads: set[str] = set()
        written: list[frozenset[str]] = []
        for fid in called:
            if fid in self.active:
                reads |= self.reads_of(fid)
                written.append(frozenset())
                continue
            summary = self.cache.get(fid)
            if summary is None:
                summary = self.cache[fid] = self.summarize(fid)
            reads |= summary[1]
            written.append(summary[0])
        self.read |= reads - initial
        return initial | frozenset.intersection(*written)

    def summarize(self, fid: int) -> tuple[frozenset[str], frozenset[str]]:
        """The globals a call of fid surely assigns, and those it reads before it assigns them, from a start
        where none are. What a call starts with only adds to the first and takes from the second, so one summary
        serves every call: told apart by what each starts with, a cart whose calls start with many different
        sets would follow each function again for every one."""
        outer, self.read = self.read, set()
        self.active.add(fid)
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
        changed = True
        while changed:
            previous = dict(edges), dict(exits)
            for block in self.functions[fid].blocks:
                paths = [edges[edge] for edge in entering[block.index] if edge in edges]
                if block.index == 0:
                    paths.append(initial)
                if not paths:
                    continue
                done = set.intersection(*(set(p) for p in paths))
                for op in block.operations:
                    if self.unknown(fid, op):
                        self.read |= self.tracked - done
                    self.read |= self.through_table(fid, op) - done
                    if isinstance(op, ir.Load) and isinstance(op.binding, GlobalRef) and op.binding.name not in done:
                        self.read.add(op.binding.name)
                    if isinstance(op, ir.Store) and isinstance(op.binding, GlobalRef):
                        done.add(op.binding.name)
                        self.written.add(op.binding.name)
                    called = self.called(fid, op)
                    if called:
                        done = self.call_all(called, done)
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
        if not exits:
            self.nonreturning.add(fid)
        writes = frozenset(set.intersection(*(set(p) for p in exits.values()))) if exits else frozenset()
        reads, self.read = frozenset(self.read), outer
        return writes, reads

    def initialized(self, main: int, init: Optional[int]) -> set[str]:
        done = self.call(main, set())
        if main in self.nonreturning:
            return self.written - self.read
        if init is not None:
            done = self.call(init, done)
        return done - self.read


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


def constructor_keys(functions: dict[int, ir.Function]) -> dict[int, tuple[bytes, ...]]:
    # an empty constructor is a shape with no keys yet, which writes after it can grow
    return {op.source.expression: op.keys + op.grown for function in functions.values()
            for block in function.blocks + function.unreachable for op in block.operations
            if isinstance(op, ir.Allocate) and (op.keys or op.array == op.hash == 0)}


def grown_keys(functions: dict[int, ir.Function], analyses: FunctionAnalyses) -> dict[int, set[bytes]]:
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


def named_accesses(functions: dict[int, ir.Function], analyses: FunctionAnalyses) -> Iterable[frozenset[int]]:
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


def grow_constructors(functions: dict[int, ir.Function], grown: dict[int, set[bytes]]) -> dict[int, ir.Function]:
    """The functions with each constructor given slots for the keys written after it. Only the allocations
    change, so every value and program point keeps its identity, and what the value flow found still holds."""
    def grow(op: ir.Operation) -> ir.Operation:
        if not isinstance(op, ir.Allocate) or op.source.expression not in grown:
            return op
        keys = op.keys + tuple(sorted(grown[op.source.expression]))
        if len(keys) > MAX_KEYS:
            return op
        return replace(op, fields=len(keys), grown=keys[len(op.keys):])

    def block(b: ir.Block) -> ir.Block:
        operations = tuple(grow(op) for op in b.operations)
        return b if operations == b.operations else replace(b, operations=operations)

    result: dict[int, ir.Function] = {}
    for fid, function in functions.items():
        blocks, unreachable = tuple(map(block, function.blocks)), tuple(map(block, function.unreachable))
        changed = blocks != function.blocks or unreachable != function.unreachable
        result[fid] = replace(function, blocks=blocks, unreachable=unreachable) if changed else function
    return result
