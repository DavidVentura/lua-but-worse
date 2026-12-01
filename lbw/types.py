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
from typing import Callable, Optional

from . import ast, ir
from .resolve import FunctionInfo, GlobalRef, LocalRef, Resolution
from .summaries import ZERO_RESULT_BUILTINS
from .lattice import (ANY, ARITHMETIC, ARITHMETIC_METAMETHODS, BOOL, COMPARISON, FALSE, FALSY, FUN, METAMETHODS, NIL, NONE, NUM, NUMERIC_BUILTINS, OPERATOR_METAMETHODS, SCALAR, STR, TAB, THREAD, TRUE, TypeSummaries, UNARY_METAMETHODS, constant_type, only, ANY_SHAPE, NO_SHAPES, ANY_CONTENTS, NO_CONTENTS, Body, Contents, Parameters, Shapes)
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


def _own_calls_and_returns(body: ast.Block) -> tuple[list[ast.Call | ast.MethodCall], list[ast.Return]]:
    """The calls and returns of this function's own body; nested functions have theirs."""
    calls: list[ast.Call | ast.MethodCall] = []
    returns: list[ast.Return] = []

    def walk(node):
        if isinstance(node, ast.Function):
            return
        if isinstance(node, (list, tuple)):
            for x in node:
                walk(x)
            return
        if isinstance(node, (ast.Call, ast.MethodCall)):
            calls.append(node)
        if isinstance(node, ast.Return):
            returns.append(node)
        if hasattr(node, "__dataclass_fields__"):
            for f in node.__dataclass_fields__:
                walk(getattr(node, f))

    walk(body.stmts)
    return calls, returns


# builtins that run the cart's own code before they return, through the functions they're given. menuitem
# only keeps its callback for the pause menu, which can't open before _init.
_CALLING_BUILTINS = {"foreach", "coresume", "load", "run", "sort"}


class _StartOrder:
    def __init__(self, functions: dict[int, ir.Function], summaries: TypeSummaries, tracked: set[str]):
        self.functions, self.summaries, self.tracked = functions, summaries, tracked
        self.read: set[str] = set()
        self.active: set[int] = set()
        self.local_reads = {}
        self.cache = {}
        self.written: set[str] = set()
        self.nonreturning: set[int] = set()

    def unknown(self, op):
        may = self.summaries.may_define
        if isinstance(op, ir.Call):
            if isinstance(op.target, (ir.Indirect, ir.Method)):
                return True
            if isinstance(op.target, ir.Builtin):
                return op.target.name in _CALLING_BUILTINS or op.target.name in ('count', 'del') and may('__eq')
        if isinstance(op, ir.Load) and isinstance(op.binding, GlobalRef) and op.binding.name == '_ENV':
            return True
        if isinstance(op, ir.LoadIndex):
            return op.mode == ir.IndexMode.LUA and self.summaries.may_call_index()
        if isinstance(op, ir.StoreIndex):
            return op.mode == ir.IndexMode.LUA and may('__newindex')
        if isinstance(op, ir.Compute):
            names = (UNARY_METAMETHODS if len(op.inputs) == 1 else OPERATOR_METAMETHODS).get(op.operator.value, ())
            return bool(names) and may(*names)
        if isinstance(op, ir.IteratorNext):
            return may('__pairs') or op.invokes_equality and may('__eq')
        return False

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
                        if self.unknown(op):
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
                    if self.unknown(op):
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

    def walk(node):
        if isinstance(node, (list, tuple)):
            for x in node:
                walk(x)
            return
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            called.add(id(node.func))
        # a known global's one assignment is its definition, not a use
        if isinstance(node, ast.Assign):
            called.update(id(t) for t in node.targets if isinstance(t, ast.Name))
        if isinstance(node, ast.Name) and node.name in known_globals and id(node) not in called \
                and isinstance(res.bindings.get(id(node)), GlobalRef):
            escaping.add(node.name)
        if hasattr(node, "__dataclass_fields__"):
            for f in node.__dataclass_fields__:
                walk(getattr(node, f))

    walk(chunk.stmts)
    return escaping


def argument_types(analysis: TypeAnalysis, call: ast.Call, nparams: int) -> list[int]:
    return analysis.flow.arguments(analysis.flow.function.calls[id(call)].arguments, nparams)


def constructor_keys(functions: dict[int, ir.Function]) -> dict[int, tuple[bytes, ...]]:
    found = {}
    for function in functions.values():
        operations = [op for block in function.blocks + function.unreachable for op in block.operations]
        constants = {op.result: op.value for op in operations if isinstance(op, ir.Constant)}
        built = {op.result: op for op in operations if isinstance(op, ir.Allocate) and op.fields}
        for op in operations:
            # the constructor's own stores come first, one per key; a later rawset on the same value isn't one
            if isinstance(op, ir.StoreIndex) and op.owner in built and op.mode == ir.IndexMode.RAW:
                site = built[op.owner].source.expression
                if len(found.get(site, ())) < built[op.owner].fields:
                    found[site] = found.get(site, ()) + (constants[op.key],)
    return found


def argument_shapes(flow: TypeFlow, arguments: ir.Arguments, count: int) -> list[Shapes]:
    result = []
    for i in range(count):
        if i < len(arguments.prefix):
            result.append(flow.shape(arguments.prefix[i]))
        elif arguments.tail is not None:
            result.append(flow.shape(arguments.tail) if i == len(arguments.prefix) else ANY_SHAPE)
        else:
            result.append(NO_SHAPES)
    return result


def grown_keys(res: Resolution, functions: dict[int, ir.Function], known_globals: dict[str, FunctionInfo],
               is_builtin: Callable[[str], bool], summaries: TypeSummaries) -> dict[int, set[bytes]]:
    found: dict[int, set[bytes]] = {}
    for fid, function in functions.items():
        direct = summaries.parameters(fid, Body.DIRECT)
        # calls naming a function also called through values pass what its direct parameters say, which can
        # show the shapes its writes land on
        bodies = [summaries.parameters(fid, Body.GENERIC)]
        if fid in summaries.indirect and direct is not None and direct.precise():
            bodies.append(direct)
        for parameters in bodies:
            flow = TypeAnalysis(res, is_builtin, summaries, known_globals).analyze(function, parameters).flow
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


# builtins that put values into a table they are given; called through a value, nothing shows where
TABLE_WRITERS = ("add", "rawset")


def table_writers_as_values(functions: dict[int, ir.Function], is_builtin: Callable[[str], bool]) -> bool:
    for function in functions.values():
        blocks = function.blocks + function.unreachable
        writers = {op.result for block in blocks for op in block.operations if isinstance(op, ir.Load)
                   and isinstance(op.binding, GlobalRef) and op.binding.name in TABLE_WRITERS and is_builtin(op.binding.name)}
        if not writers:
            continue
        used = {value for block in blocks for item in block.operations + (block.end,) for value in ir.operands(item)}
        if writers & used:
            return True
    return False


def infer_summaries(res: Resolution, functions: dict[int, ir.Function],
                    known_globals: dict[str, FunctionInfo], is_builtin: Callable[[str], bool],
                    escaping: set[str], call_counts: dict[int, int],
                    main: Optional[int] = None, uses_env: bool = False,
                    init: Optional[FunctionInfo] = None) -> TypeSummaries:
    """Each directly called function's result type and its parameters' types: what the calls naming it pass. A
    fixed point over the whole cart, since what a function gets decides what it passes on and returns;
    everything starts as nothing seen and only grows."""
    infos = {id(info): info for info in known_globals.values()}
    indirect = frozenset(id(info) for name, info in known_globals.items() if name in escaping)
    # the cart's own globals: everything assigned that isn't one of its functions. Through the global _ENV any
    # name can be written with anything, so then none is tracked.
    operations = {fid: [op for block in function.blocks + function.unreachable for op in block.operations]
                  for fid, function in functions.items()}
    assigned = {fid: [op for op in ops if isinstance(op, ir.Store) and isinstance(op.binding, GlobalRef)]
                for fid, ops in operations.items()}
    tracked = set() if uses_env else {op.binding.name for found in assigned.values() for op in found} - set(known_globals)
    # through the global _ENV the cart could replace _init itself
    if uses_env:
        init = None
    current = TypeSummaries(
        params={fid: [NONE] * len(infos[fid].params) for fid in infos},
        results={fid: NONE for fid in infos},
        globals={name: NONE for name in tracked},
        shape_keys=constructor_keys(functions),
        param_shapes={fid: [NO_SHAPES] * len(infos[fid].params) for fid in infos},
        result_shapes={fid: NO_SHAPES for fid in infos}, indirect=indirect,
        global_shapes={name: NO_SHAPES for name in tracked})
    unseen_writes = table_writers_as_values(functions, is_builtin)
    # through the global _ENV a missing field can come from any global, which aren't tracked as fields
    if uses_env:
        current.fields = None
    while True:
        current.call_counts = call_counts
        params = {fid: list(types) for fid, types in current.params.items()}
        results = dict(current.results)
        globals_ = dict(current.globals)
        # until it's first assigned, a global reads as nil. What can run cart code depends on what the summaries
        # know so far, so this only shrinks as they grow.
        start = _StartOrder(functions, current, tracked).initialized(main, id(init) if init is not None else None) \
            if main is not None else set()
        for name in globals_:
            if name not in start:
                globals_[name] |= NIL
        fields = None if current.fields is None else dict(current.fields)
        any_field = current.any_field
        field_shapes = dict(current.field_shapes)
        any_field_shapes = current.any_field_shapes
        shape_fields: dict[int, dict[bytes, int]] = {}
        loose_fields: dict[bytes, int] = {}
        copied = NO_SHAPES
        param_shapes = {fid: list(shapes) for fid, shapes in current.param_shapes.items()}
        result_shapes = dict(current.result_shapes)
        global_shapes = dict(current.global_shapes)
        elements: dict[int, Contents] = {}
        loose_elements = ANY_CONTENTS if unseen_writes else NO_CONTENTS
        for fid, function in functions.items():
            analysis = TypeAnalysis(res, is_builtin, current, known_globals).analyze(
                function, current.parameters(fid, Body.GENERIC))
            flow = analysis.flow
            for op in assigned[fid]:
                if op.binding.name in globals_:
                    globals_[op.binding.name] |= flow.get(op.value)
                    global_shapes[op.binding.name] |= flow.shape(op.value)
            for op in operations[fid]:
                match op:
                    case ir.StoreIndex(owner, key, value, _) if not isinstance(flow.constants.get(key), bytes) \
                            and (flow.get(key) & NUM or flow.get(key) == NONE):
                        written = [(owner, Contents(flow.get(value), flow.shape(value)))]
                    case ir.Append(owner, value, _, _):
                        written = [(owner, Contents(flow.get(value), flow.shape(value)))]
                    case ir.AppendResults(owner, _, bundle):
                        single = flow.count(bundle) == 1
                        written = [(owner, Contents(flow.get(bundle), flow.shape(bundle)) if single else ANY_CONTENTS)]
                    case _:
                        written = []
                for owner, contents in written:
                    shapes = flow.shape(owner)
                    if shapes.unknown:
                        loose_elements |= contents
                    for site in shapes.sites:
                        elements[site] = elements.get(site, NO_CONTENTS) | contents
            if fields is not None:
                for op in operations[fid]:
                    if not isinstance(op, ir.StoreIndex):
                        continue
                    key = flow.constants.get(op.key)
                    if isinstance(key, bytes):
                        name = key.decode('latin1')
                        fields[name] = fields.get(name, NIL) | flow.get(op.value)
                        field_shapes[name] = field_shapes.get(name, NO_SHAPES) | flow.shape(op.value)
                        # a write straight into the table a constructor just built can only reach that shape
                        built = flow.definitions.get(op.owner)
                        if isinstance(built, ir.Allocate) and built.fields:
                            found = shape_fields.setdefault(built.source.expression, {})
                            found[key] = found.get(key, NONE) | flow.get(op.value)
                        else:
                            loose_fields[key] = loose_fields.get(key, NONE) | flow.get(op.value)
                    elif flow.get(op.key) & STR:
                        if not flow.copies_fields(op.key, op.value):
                            any_field |= flow.get(op.value)
                            any_field_shapes |= flow.shape(op.value)
                        else:
                            copied |= flow.shape(op.owner)
                for call in function.calls.values():
                    if isinstance(call.target, ir.Builtin) and call.target.name == 'pack':
                        fields['n'] = fields.get('n', NIL) | NUM
            for call in function.calls.values():
                if not isinstance(call.target, ir.Direct) or call.target.function not in params:
                    continue
                for i, t in enumerate(flow.arguments(call.arguments, len(params[call.target.function]))):
                    params[call.target.function][i] |= t
                for i, shapes in enumerate(argument_shapes(flow, call.arguments, len(params[call.target.function]))):
                    param_shapes[call.target.function][i] |= shapes
            if fid in results:
                # only calls naming the function use these, and they pass what its direct parameters say; a
                # direct body passes on and stores less than the generic one, which already counted all of that
                direct = current.parameters(fid, Body.DIRECT)
                returning = TypeFlow(function, res, current, direct).analyze() \
                    if fid in indirect and direct is not None and direct.precise() else flow
                for block in function.blocks:
                    if isinstance(block.end, ir.Return):
                        args = block.end.values
                        first = args.prefix[0] if args.prefix else args.tail
                        results[fid] |= NIL if first is None else returning.get(first)
                        result_shapes[fid] |= NO_SHAPES if first is None else returning.shape(first)
        # an __index function can answer for any missing field with anything
        if fields is not None and (fields.get("__index", NIL) | any_field) & FUN:
            fields = None
        # the metamethods named anywhere; a computed write that could store a function might define any
        metamethods = frozenset() if fields is None else \
            frozenset(n for n in fields if n in METAMETHODS) | (frozenset(METAMETHODS) if any_field & (FUN | TAB) else frozenset())
        if params == current.params and results == current.results and globals_ == current.globals \
                and fields == current.fields and any_field == current.any_field and metamethods == current.metamethods \
                and shape_fields == current.shape_fields and loose_fields == current.loose_fields \
                and copied == current.copied_shapes and param_shapes == current.param_shapes \
                and result_shapes == current.result_shapes and global_shapes == current.global_shapes \
                and elements == current.elements and loose_elements == current.loose_elements \
                and field_shapes == current.field_shapes and any_field_shapes == current.any_field_shapes:
            break
        current = TypeSummaries(params, results, globals_, fields, any_field, metamethods,
                                shape_keys=current.shape_keys, shape_fields=shape_fields, loose_fields=loose_fields,
                                copied_shapes=copied, param_shapes=param_shapes, result_shapes=result_shapes,
                                indirect=indirect, elements=elements, loose_elements=loose_elements,
                                global_shapes=global_shapes, field_shapes=field_shapes,
                                any_field_shapes=any_field_shapes)
    # nothing seen means never called or never returning: nothing to rely on
    return TypeSummaries(
        params={fid: [t or ANY for t in types] for fid, types in current.params.items()},
        results={fid: t or ANY for fid, t in current.results.items()},
        globals={name: t or ANY for name, t in current.globals.items()},
        fields=current.fields, any_field=current.any_field, metamethods=current.metamethods, call_counts=call_counts,
        shape_keys=current.shape_keys, shape_fields=current.shape_fields, loose_fields=current.loose_fields,
        copied_shapes=current.copied_shapes, param_shapes=current.param_shapes, result_shapes=current.result_shapes,
        indirect=indirect, elements=current.elements, loose_elements=current.loose_elements,
        global_shapes=current.global_shapes, field_shapes=current.field_shapes,
        any_field_shapes=current.any_field_shapes)
