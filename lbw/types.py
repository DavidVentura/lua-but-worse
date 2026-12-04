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
from collections import Counter
from typing import Callable, Optional

from . import ast, ir
from .resolve import FunctionInfo, GlobalRef, Resolution
from .effect_facts import builtin_effects
from .invocation import Invocations
from .lattice import ANY, NIL, NONE, TypeSummaries, ANY_SHAPE, NO_SHAPES, ANY_CONTENTS, Contents, Body, Parameters
from .typeflow import TypeFlow
from .flow_facts import FunctionFacts, freeze
from .results import ResultCount, VARYING
from .calls import Callees, resolve as resolve_callees


@dataclass(frozen=True)
class AnalysisInputs:
    generation: object
    revision: int
    parameters: Optional[Parameters]
    counts: tuple[tuple[int, ResultCount], ...]
    targets: Optional[tuple[tuple[ir.Value, Callees], ...]]
    results: tuple[tuple[int, Contents], ...]
    effects: Optional[tuple[tuple[bool, frozenset[GlobalRef]], ...]]


class FunctionAnalyses:
    def __init__(self, res: Resolution):
        self.res = res
        self.cache: dict[int, dict[AnalysisInputs, FunctionFacts]] = {}
        self.roles: dict[tuple[int, Body], list[AnalysisInputs]] = {}
        self.evicted: dict[tuple[int, Body], AnalysisInputs] = {}
        self.misses: Counter[str] = Counter()

    def update(self, generation: object, summaries: TypeSummaries):
        self.generation, self.summaries = generation, summaries

    def analyze(self, function: ir.Function, parameters: Optional[Parameters], role: Body = Body.GENERIC) -> FunctionFacts:
        if parameters is not None and len(parameters.types) == len(parameters.shapes) == len(function.params) \
                and all(t == ANY and shapes == ANY_SHAPE for t, shapes in zip(parameters.types, parameters.shapes)):
            parameters = None
        summaries = self.summaries
        operations = [op for block in function.blocks for op in block.operations if isinstance(op, ir.Call)]
        direct = {op.target.function for block in function.blocks + function.unreachable for op in block.operations
                  if isinstance(op, ir.Call) and isinstance(op.target, ir.Direct)}
        targets = None if summaries.flow is None else tuple(
            (op.result, resolve_callees(function.index, op, summaries.flow)) for op in operations)
        if targets is not None:
            direct.update(fid for _, callees in targets for fid in callees.functions)
        record = summaries.functions.get(function.index)
        own_counts = dict(record.counts) if record is not None else {}
        counts = tuple((source, own_counts.get(source, VARYING)) for source in sorted(function.calls))
        results = tuple((fid, summaries.functions[fid].result if fid in summaries.functions else ANY_CONTENTS)
                        for fid in sorted(direct))
        bindings = frozenset(op.binding for block in function.blocks for op in block.operations
                             if isinstance(op, (ir.Load, ir.Store)) and isinstance(op.binding, GlobalRef))
        if not operations:
            effects = ()
        elif summaries.effect_scans is None:
            effects = None
        else:
            effects = tuple((effect.invalidates_all_bindings,
                             frozenset() if effect.invalidates_all_bindings else effect.global_writes & bindings)
                            for effect in (summaries.effect_scans.call(function.index, op, summaries.functions)
                                           for op in operations))
        key = AnalysisInputs(self.generation, id(function), parameters, counts, targets, results, effects)
        cache = self.cache.setdefault(function.index, {})
        history = self.roles.setdefault((function.index, role), [])
        if key not in cache:
            if self.evicted.get((function.index, role)) == key:
                self.misses['eviction_miss'] += 1
            if history:
                previous = history[-1]
                for name in ('generation', 'revision', 'parameters', 'counts', 'targets', 'results', 'effects'):
                    if getattr(previous, name) != getattr(key, name):
                        self.misses[name] += 1
            else:
                self.misses['initial'] += 1
            cache[key] = freeze(TypeFlow(function, self.res, summaries, parameters).analyze())
        if key in history:
            history.remove(key)
        history.append(key)
        if len(history) > 2:
            evicted = history.pop(0)
            if not any(evicted in keys for (fid, _), keys in self.roles.items() if fid == function.index):
                del cache[evicted]
                self.evicted[function.index, role] = evicted
                self.misses['eviction'] += 1
        return cache[key]


def own_calls(body: ast.Block) -> list[ast.Call | ast.MethodCall]:
    """The calls of this function's own body; nested functions have theirs."""
    return [node for node in ast.own_nodes(body.stmts) if isinstance(node, (ast.Call, ast.MethodCall))]


# builtins that run the cart's own code before they return, through the functions they're given. menuitem
# only keeps its callback for the pause menu, which can't open before _init.
class _StartOrder:
    def __init__(self, functions: dict[int, ir.Function], summaries: TypeSummaries, tracked: set[str]):
        self.functions, self.summaries, self.tracked = functions, summaries, tracked
        self.invocations = {fid: Invocations(summaries, lambda _: ANY, lambda _: ANY_SHAPE,
                                            {value: op for block in function.blocks for op in block.operations
                                             for value in ir.results(op)}, function.constants)
                            for fid, function in functions.items()}
        self.read: set[str] = set()
        self.active: set[int] = set()
        self.local_reads = {}
        self.cache = {}
        self.written: set[str] = set()
        self.nonreturning: set[int] = set()

    def unknown(self, fid, op):
        if isinstance(op, ir.Call):
            if isinstance(op.target, (ir.Indirect, ir.Method)):
                return True
            if isinstance(op.target, ir.Builtin):
                effect = builtin_effects(op.target.name, self.summaries)
                return effect.callbacks or effect.unknown
        if isinstance(op, ir.Load) and isinstance(op.binding, GlobalRef) and op.binding.name == '_ENV':
            return True
        # without the operand types the flow would give, any operator that can call a metamethod might
        return self.invocations[fid].runs_code(op)

    def reads_of(self, fid):
        if fid not in self.local_reads:
            pending, seen, reads = [fid], set(), set()
            while pending:
                current = pending.pop()
                if current in seen:
                    continue
                seen.add(current)
                for block in self.functions[current].blocks:
                    for op in block.operations:
                        if self.unknown(current, op):
                            reads |= self.tracked
                        if isinstance(op, ir.Load) and isinstance(op.binding, GlobalRef):
                            reads.add(op.binding.name)
                        if isinstance(op, ir.Call) and isinstance(op.target, ir.Direct):
                            pending.append(op.target.function)
            self.local_reads[fid] = reads
        return self.local_reads[fid]

    def call(self, fid, initial):
        if fid in self.active:
            self.read |= self.reads_of(fid) - initial
            return initial
        key = fid, frozenset(initial)
        if key in self.cache:
            done, reads = self.cache[key]
            self.read |= reads
            return set(done)
        self.active.add(fid)
        before = set(self.read)
        edges, exits = {}, {}
        changed = True
        while changed:
            previous = dict(edges), dict(exits)
            for block in self.functions[fid].blocks:
                paths = [done for (pred, target), done in edges.items() if target == block.index]
                if block.index == 0:
                    paths.append(initial)
                if not paths:
                    continue
                done = set.intersection(*(set(p) for p in paths))
                for op in block.operations:
                    if self.unknown(fid, op):
                        self.read |= self.tracked - done
                    if isinstance(op, ir.Load) and isinstance(op.binding, GlobalRef) and op.binding.name not in done:
                        self.read.add(op.binding.name)
                    if isinstance(op, ir.Store) and isinstance(op.binding, GlobalRef):
                        done.add(op.binding.name)
                        self.written.add(op.binding.name)
                    if isinstance(op, ir.Call) and isinstance(op.target, ir.Direct):
                        done = self.call(op.target.function, done)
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
        result = set.intersection(*(set(p) for p in exits.values())) if exits else set(initial)
        self.cache[key] = frozenset(result), self.read - before
        return result

    def initialized(self, main: int, init: Optional[int]):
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


def argument_types(analysis: FunctionFacts, call: ast.Call, nparams: int) -> list[int]:
    return analysis.arguments(analysis.function.calls[id(call)].arguments, nparams)


def constructor_keys(functions: dict[int, ir.Function]) -> dict[int, tuple[bytes, ...]]:
    # an empty constructor is a shape with no keys yet, which writes after it can grow
    return {op.source.expression: op.keys for function in functions.values()
            for block in function.blocks + function.unreachable for op in block.operations
            if isinstance(op, ir.Allocate) and (op.keys or op.array == op.hash == 0)}


def grown_keys(functions: dict[int, ir.Function], analyses: FunctionAnalyses) -> dict[int, set[bytes]]:
    summaries = analyses.summaries
    found: dict[int, set[bytes]] = {}
    for fid, function in functions.items():
        direct = summaries.functions[fid].parameters(Body.DIRECT)
        # calls naming a function also called through values pass what its direct parameters say, which can
        # show the shapes its writes land on
        bodies = [summaries.functions[fid].parameters(Body.GENERIC)]
        if summaries.functions[fid].indirect and direct is not None and direct.precise():
            bodies.append(direct)
        for index, parameters in enumerate(bodies):
            flow = analyses.analyze(function, parameters, Body.GENERIC if index == 0 else Body.DIRECT)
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


def narrowed(functions: dict[int, ir.Function], analyses: FunctionAnalyses) -> TypeSummaries:
    """The summaries after one pass of every function's flow under them: what calls naming a function pass, and
    what its returns give, narrowed along the paths to them (a test like `if x then f(x)`), which the cart-wide
    sets can't tell apart. Each flow holds under the summaries it ran with, so what it finds holds too.

    Calls through values aren't followed here, so these are what a direct body gets; a generic body of a function
    reached through a value keeps what the cart-wide flow gives over every call (all_params)."""
    summaries = analyses.summaries
    flow = summaries.flow
    assert flow is not None
    params = {fid: [NONE] * len(record.direct.types) for fid, record in summaries.functions.items()
              if record.direct is not None}
    param_shapes = {fid: [NO_SHAPES] * len(record.direct.shapes) for fid, record in summaries.functions.items()
                    if record.direct is not None}
    results = {fid: NONE for fid in summaries.functions}
    result_shapes = {fid: NO_SHAPES for fid in summaries.functions}
    for fid, function in functions.items():
        current = analyses.analyze(function, summaries.functions[fid].parameters(Body.GENERIC))
        for call in function.calls.values():
            if not isinstance(call.target, ir.Direct) or call.target.function not in params:
                continue
            callee = call.target.function
            for i, t in enumerate(current.arguments(call.arguments, len(params[callee]))):
                params[callee][i] |= t
            for i, shapes in enumerate(current.spread(call.arguments, len(params[callee]), current.shape, ANY_SHAPE, NO_SHAPES)):
                param_shapes[callee][i] |= shapes
        for block in function.blocks:
            if isinstance(block.end, ir.Return):
                values = block.end.values
                first = values.prefix[0] if values.prefix else values.tail
                results[fid] |= NIL if first is None else current.get(first)
                result_shapes[fid] |= NO_SHAPES if first is None else current.shape(first)
    # nothing seen means never called or never returning: nothing to rely on
    records = {fid: replace(record,
                            direct=Parameters(tuple(t or ANY for t in params[fid]),
                                              tuple(s if t else ANY_SHAPE for t, s in zip(params[fid], param_shapes[fid])))
                            if fid in params else None,
                            result=Contents(results[fid] or ANY, result_shapes[fid] if results[fid] else ANY_SHAPE))
               for fid, record in summaries.functions.items()}
    return replace(summaries, functions=records)
