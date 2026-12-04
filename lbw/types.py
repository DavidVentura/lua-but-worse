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
from typing import Callable, Optional

from . import ast, ir
from .resolve import FunctionInfo, GlobalRef, Resolution
from .effect_facts import builtin_effects
from .invocation import Invocations
from .lattice import ANY, NIL, NONE, NUM, SCALAR, TypeSummaries, constant_type, only, ANY_SHAPE, NO_SHAPES, Body, Parameters
from .typeflow import TypeFlow


class TypeAnalysis:
    def __init__(self, res: Resolution, is_builtin: Callable[[str], bool],
                 summaries: TypeSummaries, known_globals: dict[str, FunctionInfo]):
        self.res = res
        self.is_builtin = is_builtin
        self.summaries = summaries
        self.known_globals = known_globals
        self.var_types: dict[int, int] = {}
        self.read_types: dict[int, int] = {}

    def analyze(self, function: ir.Function, parameters: Optional[Parameters] = None) -> "TypeAnalysis":
        self.flow = TypeFlow(function, self.res, self.summaries, parameters).analyze()
        self.var_types = self.flow.var_types
        self.expression_types = {source: self.flow.get(value) for source, value in function.expressions.items()}
        self.read_types = {source: self.flow.get(value) for source, value in function.expressions.items()
                           if isinstance(self.flow.definitions.get(value), ir.Load)}
        return self

    def numeric_vars(self) -> set[int]:
        """ids of the locals that only ever hold numbers."""
        return {vid for vid, t in self.var_types.items() if t == NUM}

    def scalar_vars(self) -> set[int]:
        """ids of the other locals that never hold a reference: booleans, nil, and numbers mixed with those."""
        return {vid for vid, t in self.var_types.items() if only(t, SCALAR) and t != NUM}

    def type_of(self, e: ast.Expr) -> int:
        if isinstance(e, (ast.Nil, ast.Bool, ast.Number, ast.String)):
            return constant_type(None if isinstance(e, ast.Nil) else e.bits if isinstance(e, ast.Number) else e.value)
        return self.expression_types[id(e)]


class AnalysisCache:
    def __init__(self, res: Resolution, is_builtin: Callable[[str], bool], summaries: TypeSummaries,
                 known_globals: dict[str, FunctionInfo]):
        self.res = res
        self.is_builtin = is_builtin
        self.summaries = summaries
        self.known_globals = known_globals
        self.analyses: dict[int, tuple[ir.Function, dict[Optional[Parameters], TypeAnalysis]]] = {}

    def analyze(self, function: ir.Function, parameters: Optional[Parameters]) -> TypeAnalysis:
        key = id(function)
        if key not in self.analyses:
            self.analyses[key] = (function, {})
        original, analyses = self.analyses[key]
        assert original is function
        if parameters not in analyses:
            analyses[parameters] = TypeAnalysis(self.res, self.is_builtin, self.summaries, self.known_globals).analyze(
                function, parameters)
        return analyses[parameters]


class Analyses:
    def __init__(self, res: Resolution, is_builtin: Callable[[str], bool], known_globals: dict[str, FunctionInfo]):
        self.res = res
        self.is_builtin = is_builtin
        self.known_globals = known_globals
        self.owners: list[AnalysisCache] = []

    def for_summaries(self, summaries: TypeSummaries) -> AnalysisCache:
        for owner in self.owners:
            if owner.summaries == summaries:
                return owner
        owner = AnalysisCache(self.res, self.is_builtin, summaries, self.known_globals)
        self.owners.append(owner)
        return owner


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


def argument_types(analysis: TypeAnalysis, call: ast.Call, nparams: int) -> list[int]:
    return analysis.flow.arguments(analysis.flow.function.calls[id(call)].arguments, nparams)


def constructor_keys(functions: dict[int, ir.Function]) -> dict[int, tuple[bytes, ...]]:
    # an empty constructor is a shape with no keys yet, which writes after it can grow
    return {op.source.expression: op.keys for function in functions.values()
            for block in function.blocks + function.unreachable for op in block.operations
            if isinstance(op, ir.Allocate) and (op.keys or op.array == op.hash == 0)}


def grown_keys(functions: dict[int, ir.Function], analyses: AnalysisCache) -> dict[int, set[bytes]]:
    summaries = analyses.summaries
    found: dict[int, set[bytes]] = {}
    for fid, function in functions.items():
        direct = summaries.parameters(fid, Body.DIRECT)
        # calls naming a function also called through values pass what its direct parameters say, which can
        # show the shapes its writes land on
        bodies = [summaries.parameters(fid, Body.GENERIC)]
        if fid in summaries.indirect and direct is not None and direct.precise():
            bodies.append(direct)
        for parameters in bodies:
            flow = analyses.analyze(function, parameters).flow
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


def narrowed(functions: dict[int, ir.Function], analyses: AnalysisCache) -> TypeSummaries:
    """The summaries after one pass of every function's flow under them: what calls naming a function pass, and
    what its returns give, narrowed along the paths to them (a test like `if x then f(x)`), which the cart-wide
    sets can't tell apart. Each flow holds under the summaries it ran with, so what it finds holds too.

    Calls through values aren't followed here, so these are what a direct body gets; a generic body of a function
    reached through a value keeps what the cart-wide flow gives over every call (all_params)."""
    summaries = analyses.summaries
    flow = summaries.flow
    assert flow is not None
    params = {fid: [NONE] * len(types) for fid, types in summaries.params.items()}
    param_shapes = {fid: [NO_SHAPES] * len(shapes) for fid, shapes in summaries.param_shapes.items()}
    results = {fid: NONE for fid in summaries.results}
    result_shapes = {fid: NO_SHAPES for fid in summaries.result_shapes}
    for fid, function in functions.items():
        analysis = analyses.analyze(function, summaries.parameters(fid, Body.GENERIC))
        current = analysis.flow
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
    return replace(summaries,
                   params={fid: [t or ANY for t in types] for fid, types in params.items()},
                   param_shapes={fid: [s if t else ANY_SHAPE for t, s in zip(params[fid], shapes)]
                                 for fid, shapes in param_shapes.items()},
                   results={fid: t or ANY for fid, t in results.items()},
                   result_shapes={fid: s if results[fid] else ANY_SHAPE for fid, s in result_shapes.items()})
