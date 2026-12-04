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
from collections import Counter
from dataclasses import replace
from enum import Enum, auto
from types import MappingProxyType
from typing import TYPE_CHECKING, Callable, Mapping, Optional

from . import ast, ir
from .resolve import FunctionInfo, GlobalRef, LocalRef, Resolution
from .effect_facts import builtin_effects, operator_may_invoke, runs_code
from .lattice import (ANY, ARITHMETIC, ARITHMETIC_METAMETHODS, BOOL, COMPARISON, FALSE, FALSY, FUN, METAMETHODS, NIL, NONE, NUM, SCALAR, STR, TAB, THREAD, TRUE, TypeSummaries, constant_type, only, ANY_SHAPE, NO_SHAPES, ANY_CONTENTS, NO_CONTENTS, Body, Contents, Parameters, Shapes, Entries, ANY_ENTRIES, NO_ENTRIES)
from .typeflow import TypeFlow

if TYPE_CHECKING:
    from .effects import EffectSummaries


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


def own_calls(body: ast.Block) -> list[ast.Call | ast.MethodCall]:
    """The calls of this function's own body; nested functions have theirs."""
    return [node for node in ast.own_nodes(body.stmts) if isinstance(node, (ast.Call, ast.MethodCall))]


# builtins that run the cart's own code before they return, through the functions they're given. menuitem
# only keeps its callback for the pause menu, which can't open before _init.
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
        if isinstance(op, ir.Call):
            if isinstance(op.target, (ir.Indirect, ir.Method)):
                return True
            if isinstance(op.target, ir.Builtin):
                effect = builtin_effects(op.target.name, self.summaries)
                return effect.callbacks or effect.unknown
        if isinstance(op, ir.Load) and isinstance(op.binding, GlobalRef) and op.binding.name == '_ENV':
            return True
        # without the operand types the flow would give, any operator that can call a metamethod might
        return runs_code(op, self.summaries, lambda compute: operator_may_invoke(compute, self.summaries))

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


def builtins_as_values(functions: dict[int, ir.Function], is_builtin: Callable[[str], bool], names: tuple[str, ...]) -> bool:
    for function in functions.values():
        blocks = function.blocks + function.unreachable
        writers = {op.result for block in blocks for op in block.operations if isinstance(op, ir.Load)
                   and isinstance(op.binding, GlobalRef) and op.binding.name in names and is_builtin(op.binding.name)}
        if not writers:
            continue
        used = {value for block in blocks for item in block.operations + (block.end,) for value in ir.operands(item)}
        if writers & used:
            return True
    return False


class Unnamed(Enum):
    """A write with a string key that isn't a constant."""
    COMPUTED = auto()
    # a loop copying every field of one table into another
    COPIED = auto()


def metatable_fields(metatables: Shapes, string_writes: list[tuple[Shapes, str | Unnamed, int]],
                     fields: Optional[dict[str, int]], any_field: int, unseen: bool) -> tuple[dict[str, int], int]:
    """What the writes that can land in a metatable store by name, and what those with a computed key store."""
    named: dict[str, int] = {}
    computed = ANY if unseen else NONE
    for shapes, name, t in string_writes:
        # a table of unknown origin can be any table, a metatable among them once there is one
        if not (metatables.unknown or shapes.sites & metatables.sites
                or shapes.unknown and (metatables.unknown or metatables.sites)):
            continue
        if name == Unnamed.COMPUTED:
            computed |= t
        elif name == Unnamed.COPIED:
            # a copy can bring any table's fields, metamethods included
            for n, ft in (fields or {}).items():
                named[n] = named.get(n, NONE) | ft
            computed |= any_field
        else:
            named[name] = named.get(name, NONE) | t
    return named, computed


class Growth(Enum):
    """How a pass over the cart builds the next summaries from the current ones."""
    # joined with them: passes only grow, so they settle
    ACCUMULATE = auto()
    # from nothing: only what the current summaries lead to
    RECOMPUTE = auto()


def _types_within(a: dict, b: dict, default: int) -> bool:
    return all(t & ~b.get(k, default) == 0 for k, t in a.items())


def _shapes_within(a: Shapes, b: Shapes) -> bool:
    return b.unknown or not a.unknown and a.sites <= b.sites


def _contents_within(a: Contents, b: Contents) -> bool:
    return a.types & ~b.types == 0 and _shapes_within(a.shapes, b.shapes)


def _entries_within(a: Entries, b: Entries) -> bool:
    return _contents_within(a.keys, b.keys) and _contents_within(a.values, b.values)


def within(a: TypeSummaries, b: TypeSummaries) -> bool:
    """Whether everything a holds, b holds too."""
    if a.fields is None and b.fields is not None:
        return False
    return all(_types_within(dict(enumerate(t)), dict(enumerate(b.params[f])), NONE) for f, t in a.params.items()) \
        and _types_within(a.results, b.results, NONE) and _types_within(a.globals, b.globals, NONE) \
        and (b.fields is None or _types_within(a.fields, b.fields, NIL) and a.any_field & ~b.any_field == 0) \
        and a.metamethods <= b.metamethods \
        and all(_types_within(found, b.shape_fields.get(site, {}), NONE) for site, found in a.shape_fields.items()) \
        and _types_within(a.loose_fields, b.loose_fields, NONE) and _shapes_within(a.copied_shapes, b.copied_shapes) \
        and all(_shapes_within(x, y) for f, shapes in a.param_shapes.items() for x, y in zip(shapes, b.param_shapes[f])) \
        and all(_shapes_within(x, b.result_shapes.get(f, NO_SHAPES)) for f, x in a.result_shapes.items()) \
        and all(_shapes_within(x, b.global_shapes.get(n, NO_SHAPES)) for n, x in a.global_shapes.items()) \
        and all(_contents_within(x, b.elements.get(site, NO_CONTENTS)) for site, x in a.elements.items()) \
        and _contents_within(a.loose_elements, b.loose_elements) \
        and all(_entries_within(x, b.entries.get(site, NO_ENTRIES)) for site, x in a.entries.items()) \
        and _entries_within(a.loose_entries, b.loose_entries) \
        and all(_shapes_within(x, b.field_shapes.get(n, NO_SHAPES)) for n, x in a.field_shapes.items()) \
        and _shapes_within(a.any_field_shapes, b.any_field_shapes) \
        and _types_within(a.captured, b.captured, NONE) \
        and all(_shapes_within(x, b.captured_shapes.get(v, NO_SHAPES)) for v, x in a.captured_shapes.items())


def foreach_callbacks(functions: dict[int, ir.Function]) -> dict[int, list[tuple[int, ir.Call]]]:
    """By the function handing them over: the closures passed straight to foreach and used nowhere else, with
    that call. foreach is all that calls them, with one argument, each element of its table."""
    found: dict[int, list[tuple[int, ir.Call]]] = {}
    for fid, function in functions.items():
        blocks = function.blocks + function.unreachable
        closures = {op.result: op.function for block in blocks for op in block.operations if isinstance(op, ir.Closure)}
        uses = Counter(value for block in blocks for item in block.operations + (block.end,)
                       if not isinstance(item, ir.Retain) for value in ir.operands(item))
        for block in blocks:
            for op in block.operations:
                if not (isinstance(op, ir.Call) and isinstance(op.target, ir.Builtin) and op.target.name == "foreach"
                        and len(op.arguments.prefix) >= 2):
                    continue
                callback = op.arguments.prefix[1]
                if callback in closures and uses[callback] == 1:
                    found.setdefault(fid, []).append((closures[callback], op))
    return found


def infer_summaries(res: Resolution, functions: dict[int, ir.Function],
                    known_globals: dict[str, FunctionInfo], is_builtin: Callable[[str], bool],
                    escaping: set[str], call_counts: dict[int, int],
                    main: Optional[int] = None, uses_env: bool = False,
                    init: Optional[FunctionInfo] = None, direct: Mapping[str, tuple] = MappingProxyType({}),
                    effects: Optional["EffectSummaries"] = None) -> TypeSummaries:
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
    # a captured local that is never reassigned holds what its declaration stored by the time any closure runs
    declared = {fid: [op for op in ops if isinstance(op, ir.Store) and isinstance(op.binding, LocalRef)
                      and op.binding.var.captured and not op.binding.var.reassigned]
                for fid, ops in operations.items()}
    captured_vars = {id(op.binding.var) for found in declared.values() for op in found}
    callbacks = foreach_callbacks(functions)
    called_back = {callback: len(functions[callback].params) for found in callbacks.values() for callback, _ in found}
    # through the global _ENV the cart could replace _init itself
    if uses_env:
        init = None
    current = TypeSummaries(
        params={fid: [NONE] * len(infos[fid].params) for fid in infos} | {fid: [NONE] * n for fid, n in called_back.items()},
        results={fid: NONE for fid in infos},
        globals={name: NONE for name in tracked},
        shape_keys=constructor_keys(functions),
        param_shapes={fid: [NO_SHAPES] * len(infos[fid].params) for fid in infos}
        | {fid: [NO_SHAPES] * n for fid, n in called_back.items()},
        result_shapes={fid: NO_SHAPES for fid in infos}, indirect=indirect,
        global_shapes={name: NO_SHAPES for name in tracked}, direct=dict(direct), effects=effects,
        captured={var: NONE for var in captured_vars}, captured_shapes={var: NO_SHAPES for var in captured_vars})
    unseen_writes = builtins_as_values(functions, is_builtin, TABLE_WRITERS)
    # only setmetatable gives a table a metatable; called through a value, nothing shows which tables it is given
    unseen_metatables = builtins_as_values(functions, is_builtin, ("setmetatable",))
    # through the global _ENV a missing field can come from any global, which aren't tracked as fields
    if uses_env:
        current.fields = None

    def step(current: TypeSummaries, growth: Growth) -> TypeSummaries:
        grows = growth == Growth.ACCUMULATE
        params = {fid: list(types) if grows else [NONE] * len(types) for fid, types in current.params.items()}
        results = dict(current.results) if grows else {fid: NONE for fid in current.results}
        globals_ = dict(current.globals) if grows else {name: NONE for name in current.globals}
        # until it's first assigned, a global reads as nil. What can run cart code depends on what the summaries
        # know so far, so this only shrinks as they grow.
        start = _StartOrder(functions, current, tracked).initialized(main, id(init) if init is not None else None) \
            if main is not None else set()
        for name in globals_:
            if name not in start:
                globals_[name] |= NIL
        fields = None if current.fields is None else dict(current.fields) if grows else {}
        any_field = current.any_field if grows else NONE
        field_shapes = dict(current.field_shapes) if grows else {}
        any_field_shapes = current.any_field_shapes if grows else NO_SHAPES
        shape_fields: dict[int, dict[bytes, int]] = {}
        loose_fields: dict[bytes, int] = {}
        copied = NO_SHAPES
        param_shapes = {fid: list(shapes) if grows else [NO_SHAPES] * len(shapes) for fid, shapes in current.param_shapes.items()}
        result_shapes = dict(current.result_shapes) if grows else {fid: NO_SHAPES for fid in current.result_shapes}
        global_shapes = dict(current.global_shapes) if grows else {name: NO_SHAPES for name in current.global_shapes}
        captured = dict(current.captured) if grows else {var: NONE for var in current.captured}
        captured_shapes = dict(current.captured_shapes) if grows else {var: NO_SHAPES for var in current.captured_shapes}
        elements: dict[int, Contents] = {}
        loose_elements = ANY_CONTENTS if unseen_writes else NO_CONTENTS
        entries: dict[int, Entries] = {}
        loose_entries = ANY_ENTRIES if unseen_writes else NO_ENTRIES
        metatables = ANY_SHAPE if unseen_metatables else NO_SHAPES
        # writes with a string key, by the tables they can land in: a metamethod is such a write into a metatable
        string_writes: list[tuple[Shapes, str | Unnamed, int]] = []
        for fid, function in functions.items():
            analysis = TypeAnalysis(res, is_builtin, current, known_globals).analyze(
                function, current.parameters(fid, Body.GENERIC))
            flow = analysis.flow
            for op in assigned[fid]:
                if op.binding.name in globals_:
                    globals_[op.binding.name] |= flow.get(op.value)
                    global_shapes[op.binding.name] |= flow.shape(op.value)
            for op in declared[fid]:
                captured[id(op.binding.var)] |= flow.get(op.value)
                captured_shapes[id(op.binding.var)] |= flow.shape(op.value)
            for op in operations[fid]:
                if isinstance(op, ir.SetMetatable):
                    metatables |= flow.shape(op.metatable)
                match op:
                    case ir.StoreIndex(owner, key, value, _):
                        written = [(owner, Entries(Contents(flow.get(key), flow.shape(key)), Contents(flow.get(value), flow.shape(value))))]
                    case ir.Append(owner, value, _, _):
                        written = [(owner, Entries(Contents(NUM), Contents(flow.get(value), flow.shape(value))))]
                    case ir.AppendResults(owner, _, bundle):
                        single = flow.count(bundle) == 1
                        written = [(owner, Entries(Contents(NUM), Contents(flow.get(bundle), flow.shape(bundle)) if single else ANY_CONTENTS))]
                    case _:
                        written = []
                for owner, entry in written:
                    shapes = flow.shape(owner)
                    element = not isinstance(op, ir.StoreIndex) or flow.may_be_element_key(op.key)
                    if shapes.unknown:
                        loose_entries |= entry
                        if element:
                            loose_elements |= entry.values
                    for site in shapes.sites:
                        entries[site] = entries.get(site, NO_ENTRIES) | entry
                        if element:
                            elements[site] = elements.get(site, NO_CONTENTS) | entry.values
            if fields is not None:
                for op in operations[fid]:
                    if not isinstance(op, ir.StoreIndex):
                        continue
                    key = flow.constants.get(op.key)
                    if isinstance(key, bytes):
                        name = key.decode('latin1')
                        string_writes.append((flow.shape(op.owner), name, flow.get(op.value)))
                        fields[name] = fields.get(name, NIL) | flow.get(op.value)
                        field_shapes[name] = field_shapes.get(name, NO_SHAPES) | flow.shape(op.value)
                        # a write straight into the table a constructor just built can only reach that shape, as
                        # any write only reaches the shapes its table can have; one of unknown shape can reach any
                        owners = flow.shape(op.owner)
                        for site in owners.sites:
                            found = shape_fields.setdefault(site, {})
                            found[key] = found.get(key, NONE) | flow.get(op.value)
                        if owners.unknown:
                            loose_fields[key] = loose_fields.get(key, NONE) | flow.get(op.value)
                    elif flow.get(op.key) & STR:
                        if not flow.copies_fields(op.key, op.value):
                            any_field |= flow.get(op.value)
                            any_field_shapes |= flow.shape(op.value)
                            string_writes.append((flow.shape(op.owner), Unnamed.COMPUTED, flow.get(op.value)))
                        else:
                            copied |= flow.shape(op.owner)
                            string_writes.append((flow.shape(op.owner), Unnamed.COPIED, NONE))
                for call in function.calls.values():
                    if isinstance(call.target, ir.Builtin) and call.target.name == 'pack':
                        fields['n'] = fields.get('n', NIL) | NUM
            for callback, call in callbacks.get(fid, ()):
                element = flow.element(call.arguments.prefix[0], ir.IndexMode.RAW)
                passed = [Contents(element.types & ~NIL, element.shapes)] + [Contents(NIL)] * (len(params[callback]) - 1)
                for i, contents in enumerate(passed[:len(params[callback])]):
                    params[callback][i] |= contents.types
                    param_shapes[callback][i] |= contents.shapes
            for call in function.calls.values():
                if not isinstance(call.target, ir.Direct) or call.target.function not in params:
                    continue
                for i, t in enumerate(flow.arguments(call.arguments, len(params[call.target.function]))):
                    params[call.target.function][i] |= t
                for i, shapes in enumerate(flow.spread(call.arguments, len(params[call.target.function]), flow.shape, ANY_SHAPE, NO_SHAPES)):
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
        meta_fields, meta_any = metatable_fields(metatables, string_writes, fields, any_field,
                                                 unseen_writes and (metatables.unknown or bool(metatables.sites)))
        # an __index function can answer for any missing field with anything
        if fields is not None and (meta_fields.get("__index", NIL) | meta_any) & FUN:
            fields = None
        # the metamethods put in a metatable; a computed write that could store a function there might define any
        metamethods = frozenset() if fields is None else \
            frozenset(n for n in meta_fields if n in METAMETHODS) | (frozenset(METAMETHODS) if meta_any & (FUN | TAB) else frozenset())
        return TypeSummaries(params, results, globals_, fields, any_field, metamethods, call_counts=call_counts,
                             shape_keys=current.shape_keys, shape_fields=shape_fields, loose_fields=loose_fields,
                             copied_shapes=copied, param_shapes=param_shapes, result_shapes=result_shapes,
                             indirect=indirect, elements=elements, loose_elements=loose_elements,
                             entries=entries, loose_entries=loose_entries,
                             global_shapes=global_shapes, field_shapes=field_shapes,
                             any_field_shapes=any_field_shapes, direct=current.direct, effects=current.effects,
                             captured=captured, captured_shapes=captured_shapes)

    current.call_counts = call_counts
    while True:
        following = step(current, Growth.ACCUMULATE)
        if following == current:
            break
        current = following
    # Growing only ever joins, which settles, but keeps what early, less informed passes saw: knowing a table's
    # shape narrows what reading its fields gives. A pass from scratch drops that, yet the flow isn't monotone in
    # the summaries, so its result is only kept once one more pass shows it holds everything it leads to.
    narrowed = step(current, Growth.RECOMPUTE)
    while narrowed != current:
        after = step(narrowed, Growth.RECOMPUTE)
        if not within(after, narrowed):
            break
        current, narrowed = narrowed, after
    # nothing seen means never called or never returning: nothing to rely on
    return TypeSummaries(
        params={fid: [t or ANY for t in types] for fid, types in current.params.items()},
        results={fid: t or ANY for fid, t in current.results.items()},
        globals={name: t or ANY for name, t in current.globals.items()},
        fields=current.fields, any_field=current.any_field, metamethods=current.metamethods, call_counts=call_counts,
        shape_keys=current.shape_keys, shape_fields=current.shape_fields, loose_fields=current.loose_fields,
        copied_shapes=current.copied_shapes, param_shapes=current.param_shapes, result_shapes=current.result_shapes,
        indirect=indirect, elements=current.elements, loose_elements=current.loose_elements,
        entries=current.entries, loose_entries=current.loose_entries,
        global_shapes=current.global_shapes, field_shapes=current.field_shapes,
        any_field_shapes=current.any_field_shapes, direct=current.direct, effects=current.effects,
        captured={var: t or ANY for var, t in current.captured.items()}, captured_shapes=current.captured_shapes)


def narrowed(res: Resolution, functions: dict[int, ir.Function], known_globals: dict[str, FunctionInfo],
             is_builtin: Callable[[str], bool], summaries: TypeSummaries) -> TypeSummaries:
    """The summaries after one pass of every function's flow under them: what calls naming a function pass, and
    what its returns give, narrowed along the paths to them (a test like `if x then f(x)`), which the cart-wide
    sets can't tell apart. Each flow holds under the summaries it ran with, so what it finds holds too.

    Calls through values aren't followed here, so these are what a direct body gets; a generic body of a function
    reached through a value keeps what the cart-wide flow gives over every call (all_params)."""
    flow = summaries.flow
    assert flow is not None
    params = {fid: [NONE] * len(types) for fid, types in summaries.params.items()}
    param_shapes = {fid: [NO_SHAPES] * len(shapes) for fid, shapes in summaries.param_shapes.items()}
    results = {fid: NONE for fid in summaries.results}
    result_shapes = {fid: NO_SHAPES for fid in summaries.result_shapes}
    for fid, function in functions.items():
        analysis = TypeAnalysis(res, is_builtin, summaries, known_globals).analyze(function, summaries.parameters(fid, Body.GENERIC))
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
