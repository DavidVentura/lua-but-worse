from dataclasses import dataclass, field
from typing import AbstractSet, Iterable, Optional

from . import ir, valueflow
from .invocation import Invocations
from .resolve import Binding, GlobalRef, LocalRef, Resolution, UpvalueRef, is_constant_glyph
from .effect_facts import builtin_effects
from .builtin_facts import NUMERIC, UNKNOWN, fixed_results, rnd_picks
from .results import Position, ResultCount, project
from .lattice import (ANY, ARITHMETIC, BITWISE, BOOL, COMPARISON, FALSE,
                    FALSY, FUN, NIL, NONE, NUM, STR, TAB, THREAD, TRUE,
                    ANY_SHAPE, NO_SHAPES, ANY_CONTENTS, NO_CONTENTS, ANY_ENTRIES, Contents, Parameters, Shapes, TypeSummaries, constant_type, only)


def union(types: Iterable[int]) -> int:
    result = NONE
    for value in types:
        result |= value
    return result


@dataclass(frozen=True)
class Initial:
    pass


@dataclass(frozen=True)
class Stored:
    value: ir.Value


@dataclass(frozen=True)
class Clobbered:
    operation: int


# which write a binding's current value came from: the one it had on entry, a store, or an operation that
# could have changed it
Version = Initial | Stored | Clobbered
INITIAL: frozenset[Version] = frozenset({Initial()})


@dataclass
class Facts:
    types: dict[Binding | ir.Cell, int] = field(default_factory=dict)
    versions: dict[Binding | ir.Cell, frozenset[Version]] = field(default_factory=dict)
    loads: AbstractSet[ir.Value] = frozenset()
    killed: AbstractSet[ir.Value] = frozenset()

    def copy(self):
        return Facts(dict(self.types), dict(self.versions), self.loads, self.killed)


class TypeFlow:
    def __init__(self, function: ir.Function, resolution: Resolution, summaries: TypeSummaries,
                 parameters: Optional[Parameters]):
        self.function, self.res, self.summaries = function, resolution, summaries
        self.blocks = {b.index: b for b in function.blocks + function.unreachable}
        visited, order, pending = set(), [], [(0, False)]
        while pending:
            index, returning = pending.pop()
            if returning:
                order.append(self.blocks[index])
                continue
            if index in visited:
                continue
            visited.add(index)
            pending.append((index, True))
            pending.extend((successor, False) for successor in reversed(ir.successors(self.blocks[index].end)))
        self.reachable_blocks = tuple(reversed(order))
        self.ordered_blocks = self.reachable_blocks + function.unreachable
        self.operations = [op for b in self.ordered_blocks for op in b.operations]
        self.definitions = {value: op for op in self.operations for value in ir.results(op)}
        self.constants = function.constants
        self.calls = {call.result: (source, call) for source, call in function.calls.items()}
        self.bindings = {op.binding for op in self.operations if isinstance(op, (ir.Store, ir.Load))}
        self.bindings.update(function.params)
        self.var_types = {id(b.var): ANY if b.var.boxed else NONE for b in self.bindings if isinstance(b, LocalRef)}
        self.initial = {b: parameters.types[i] if parameters is not None and not b.var.boxed else ANY
                        for i, b in enumerate(function.params)}
        for b, t in self.initial.items():
            self.var_types[id(b.var)] |= t
        self.shapes: dict[ir.Value, Shapes] = {}
        self.var_shapes = {id(b.var): ANY_SHAPE if b.var.boxed else NO_SHAPES for b in self.bindings if isinstance(b, LocalRef)}
        for i, b in enumerate(function.params):
            self.var_shapes[id(b.var)] |= parameters.shapes[i] if parameters is not None and not b.var.boxed else ANY_SHAPE
        self.values = {}
        self.invocations = Invocations(summaries, self.get, self.shape, self.definitions, self.constants)
        self.load_versions = {}
        self.edges = {}
        self.stores = {}
        for op in self.operations:
            if isinstance(op, ir.Store):
                self.stores.setdefault(op.binding, []).append(op)
        self.loads_by_binding = {}
        for op in self.operations:
            if isinstance(op, ir.Load):
                self.loads_by_binding.setdefault(op.binding, set()).add(op.result)
        self.clobbers = {id(op): frozenset({Clobbered(i)}) for i, op in enumerate(self.operations)}
        self.predecessors = {}
        for block in self.reachable_blocks:
            for successor in dict.fromkeys(ir.successors(block.end)):
                self.predecessors.setdefault(successor, []).append(block.index)

    def baseline(self, binding):
        if isinstance(binding, LocalRef):
            return self.var_types[id(binding.var)]
        if isinstance(binding, GlobalRef):
            return NUM if is_constant_glyph(self.res, binding.name) else self.summaries.globals.get(binding.name, ANY)
        if isinstance(binding, UpvalueRef):
            return self.summaries.captured.get(id(binding.var), ANY)
        return ANY

    def get(self, value):
        return self.values.get(value, NONE)

    def shape(self, value) -> Shapes:
        return self.shapes.get(value, NO_SHAPES)

    def operation_shapes(self, op, block: int) -> Shapes:
        match op:
            case ir.Allocate(_, source):
                return Shapes(frozenset({source.expression}))
            case ir.Load(_, LocalRef(var)) if not var.boxed:
                return self.var_shapes[id(var)]
            case ir.Load(_, GlobalRef(name)):
                return self.summaries.global_shapes.get(name, ANY_SHAPE)
            case ir.Load(_, UpvalueRef(var)):
                return self.summaries.captured_shapes.get(id(var), ANY_SHAPE)
            case ir.LoadIndex(_, owner, key, mode):
                return self.read_contents(owner, key, mode).shapes
            case ir.Constant() | ir.NumericNext():
                return NO_SHAPES
            case ir.Random(_, owner):
                return self.random_pick(owner).shapes
            case ir.Call(_, ir.Direct(function), _, _):
                return self.summaries.result_shapes.get(function, ANY_SHAPE)
            case ir.Pick(_, bundle, index):
                count = self.count(bundle)
                if count != UNKNOWN and index >= count:
                    return NO_SHAPES
                iterated = self.iterated(op)
                if iterated is not None:
                    return iterated.shapes
                return self.shape(bundle) if index == 0 else ANY_SHAPE
            case ir.Phi(_, incoming):
                result = NO_SHAPES
                for predecessor, value in incoming:
                    # what can't be a table on this edge, like the falsy side of `c and t`, brings no shape
                    if self.edge_type(predecessor, block, value) & TAB:
                        result |= self.shape(value)
                return result
            case ir.Alias(_, value) | ir.SetMetatable(_, value, _):
                return self.shape(value)
        return ANY_SHAPE

    def element_key(self, key) -> bool:
        # values only grow while the flow runs, so nothing seen yet has to count as a number for this to only widen
        return not isinstance(self.constants.get(key), bytes) and self.get(key) & ~NUM == 0

    def may_be_element_key(self, key) -> bool:
        # a key with no type seen yet is in code the flow hasn't reached, which can still turn out to write one
        return not isinstance(self.constants.get(key), bytes) and bool(self.get(key) & NUM or self.get(key) == NONE)

    def element(self, owner, mode: ir.IndexMode) -> Contents:
        # a missing element asks __index, which can answer with anything
        access = self.invocations.tables.indexing(self.shape(owner), mode)
        if access.invokes or self.get(owner) & ~(TAB | NIL):
            return ANY_CONTENTS
        return self.summaries.contents(access.destinations)

    def computed_read(self, owner, key, mode: ir.IndexMode) -> Contents:
        """What a read with a key that isn't a constant string can give, by the kinds of key it can be."""
        key_type = self.get(key)
        # writes with any other kind of key are kept in no summary
        if key_type & ~(NIL | NUM | STR) or self.get(owner) & ~(TAB | NIL):
            return ANY_CONTENTS
        found = Contents(NIL, NO_SHAPES)
        if key_type & NUM:
            found |= self.element(owner, mode)
        if key_type & STR:
            found |= Contents(self.summaries.any_field_type(), self.summaries.any_field_shape())
        return found

    def read_contents(self, owner, key, mode: ir.IndexMode) -> Contents:
        name = self.constants.get(key)
        if self.element_key(key):
            found = self.element(owner, mode)
            return Contents(found.types | NIL, found.shapes)
        if not isinstance(name, bytes):
            return self.computed_read(owner, key, mode)
        field = self.shaped_field(owner, key)
        shapes = self.shape(owner)
        if field is not None:
            types = self.summaries.shape_field_type(field[0], name)
        # tables of several shapes that all have the key hold in it what those shapes do
        elif shapes.sites and not shapes.unknown and only(self.get(owner), TAB | NIL) \
                and all(name in self.summaries.shape_keys.get(site, ()) for site in shapes.sites):
            types = union(self.summaries.shape_field_type(site, name) for site in shapes.sites)
        else:
            types = self.summaries.field_type(name.decode('latin1'))
        if mode == ir.IndexMode.RAW:
            types |= NIL
        return Contents(types, self.summaries.field_shape(name.decode('latin1')))

    def random_pick(self, owner) -> Contents:
        # rnd of a table reads one of its elements raw, and gives nil for an empty one; of anything else, a number
        owner_type = self.get(owner)
        found = NO_CONTENTS if only(owner_type, TAB) else Contents(NUM)
        if owner_type & TAB:
            found |= self.summaries.contents(self.shape(owner)) | Contents(NIL)
        return found

    def iterated(self, pick: ir.Pick) -> Optional[Contents]:
        bundle, index = pick.bundle, pick.index
        step = self.definitions.get(bundle)
        if not isinstance(step, ir.IteratorNext):
            return None
        table = self.definitions[step.state].table
        # all() and ipairs read elements raw, and stop before a nil; an __ipairs may give anything instead
        if step.kind == ir.IteratorKind.ALL and index == 0:
            found = self.element(table, ir.IndexMode.RAW)
        elif step.kind == ir.IteratorKind.IPAIRS and index == 0 and not self.invocations.custom(step.kind, table):
            found = Contents(NUM)
        elif step.kind == ir.IteratorKind.IPAIRS and index == 1 and not self.invocations.custom(step.kind, table):
            found = self.element(table, ir.IndexMode.RAW)
        elif step.kind == ir.IteratorKind.PAIRS and index in (0, 1) and not self.invocations.custom(step.kind, table):
            # pairs walks the raw entries, every key the table was written with, and skips nil values
            entries = ANY_ENTRIES if self.get(table) & ~(TAB | NIL) else self.summaries.entries_of(self.shape(table))
            found = entries.keys if index == 0 else entries.values
        else:
            return None
        # the step that ends iteration gives nil, which only a pick in the loop's body has passed
        return Contents(found.types & ~NIL, found.shapes) if isinstance(pick, ir.IterationPick) \
            else Contents(found.types | NIL, found.shapes)

    def shaped_field(self, owner, key) -> Optional[tuple[int, int]]:
        name = self.constants.get(key)
        site = self.shape(owner).single()
        # indexing nil is an error, which the shaped access raises as well
        if not isinstance(name, bytes) or site is None or not only(self.get(owner), TAB | NIL) or not self.get(owner) & TAB:
            return None
        keys = self.summaries.shape_keys.get(site, ())
        return (site, keys.index(name)) if name in keys else None

    def count(self, value):
        call = self.calls.get(value)
        if call is not None:
            return self.summaries.call_counts.get(call[0], UNKNOWN)
        operation = self.definitions.get(value)
        if isinstance(operation, ir.Call) and isinstance(operation.target, ir.Builtin):
            return fixed_results(operation.target.name, self.summaries.facts)
        if isinstance(operation, (ir.Call, ir.Variadic, ir.IteratorNext)):
            return UNKNOWN
        return 1

    def argument_count(self, args):
        tail = self.count(args.tail) if args.tail is not None else 0
        count = args.count(ResultCount.from_legacy(tail)).to_legacy()
        assert count is not None
        return count

    def direct_entry(self, name: str, args):
        """The first of a builtin's direct entries that a call to it fits, if any does."""
        calls = self.summaries.direct[name]
        inputs = self.arguments(args, max(len(c.entry.params) for c in calls))
        return next((c for c in calls if c.fits(self.argument_count(args), inputs)), None)

    def spread(self, args, count, read, unknown, missing):
        result = []
        tail_count = ResultCount.from_legacy(self.count(args.tail) if args.tail is not None else 0)
        for i in range(count):
            match project(len(args.prefix), tail_count, i):
                case Position.PREFIX:
                    result.append(read(args.prefix[i]))
                case Position.MISSING:
                    result.append(missing)
                case Position.LATER_TAIL:
                    result.append(unknown)
                case Position.FIRST_TAIL_OR_MISSING:
                    # the tail's own value is its first result, which a tail giving nothing doesn't pass
                    result.append(read(args.tail) | missing)
                case Position.FIRST_TAIL:
                    result.append(read(args.tail))
        return result

    def arguments(self, args, count):
        return self.spread(args, count, self.get, ANY, NIL)

    def compute(self, op):
        operator = op.operator.value
        if operator in ARITHMETIC:
            return ANY if self.invokes(op) else NUM
        if operator == '#':
            return ANY if self.invokes(op) else NUM
        if operator == '..':
            return ANY if self.invokes(op) else STR
        if operator in BITWISE or operator == '~':
            return NUM
        if operator in COMPARISON or operator == 'not':
            return BOOL
        raise AssertionError(op)

    def invokes(self, op):
        return self.invocations.operator(op)

    def call_type(self, op):
        if isinstance(op.target, ir.Direct):
            return self.summaries.results.get(op.target.function, ANY)
        if isinstance(op.target, (ir.Indirect, ir.Method)):
            return ANY
        name = op.target.name
        if name == 'rnd':
            return ANY if rnd_picks(self.arguments(op.arguments, 1)[0]) else NUM
        if name in self.summaries.direct:
            direct = self.direct_entry(name, op.arguments)
            return ANY if direct is None else direct.entry.result.type
        facts = self.summaries.facts
        return facts[name].type if name in facts else ANY

    def edge_type(self, predecessor, target, value):
        t = self.get(value)
        branch = self.blocks[predecessor].end
        if isinstance(branch, ir.Branch) and branch.value == value:
            falsy = NIL if branch.condition == ir.Condition.NON_NIL else FALSY
            t &= ~falsy if branch.yes == target else falsy
        return t

    def operation_type(self, op, facts=None, block=None):
        match op:
            case ir.Constant(_, value):
                return constant_type(value)
            case ir.Load(_, binding):
                return self.baseline(binding) if facts is None else facts.types.get(binding, self.baseline(binding))
            case ir.Allocate():
                return TAB
            case ir.Closure():
                return FUN
            case ir.LoadIndex(_, owner, key, mode):
                return self.read_contents(owner, key, mode).types
            case ir.Compute():
                return self.compute(op)
            case ir.ReadMemory():
                return NUM
            case ir.Alias(_, value) | ir.SetMetatable(_, value, _):
                return self.get(value)
            case ir.Random(_, owner):
                return self.random_pick(owner).types
            case ir.Pick(_, bundle, index):
                count = self.count(bundle)
                if count != UNKNOWN and index >= count:
                    return NIL
                iterated = self.iterated(op)
                if iterated is not None:
                    return iterated.types
                return self.get(bundle) if index == 0 else ANY
            case ir.Phi(_, incoming):
                return union(self.edge_type(pred, block, value) for pred, value in incoming)
            case ir.Call():
                return self.call_type(op)
            case ir.Variadic() | ir.IteratorNext() | ir.IteratorState() | ir.IteratorControl() | ir.NumericState():
                return ANY
            case ir.Line() | ir.Store() | ir.StoreIndex() | ir.Append() | ir.AppendResults() | ir.Retain() | ir.NumericNext():
                return None
        raise AssertionError(op)

    def copies_fields(self, key, value):
        def iterator_pick(value):
            op = self.definitions.get(value)
            if isinstance(op, ir.Load) and isinstance(op.binding, LocalRef) and not op.binding.var.reassigned:
                stores = self.stores.get(op.binding, ())
                if len(stores) == 1:
                    op = self.definitions.get(stores[0].value)
            return op if isinstance(op, ir.Pick) else None
        key_pick, value_pick = iterator_pick(key), iterator_pick(value)
        if key_pick is None or value_pick is None or key_pick.bundle != value_pick.bundle \
                or key_pick.index != 0 or value_pick.index != 1:
            return False
        iterator = self.definitions.get(key_pick.bundle)
        return isinstance(iterator, ir.IteratorNext) and iterator.kind in (ir.IteratorKind.PAIRS, ir.IteratorKind.IPAIRS) \
            and not self.invocations.custom_state(iterator.kind, iterator.state) \
            or isinstance(iterator, ir.Call) and isinstance(iterator.target, ir.Builtin) and iterator.target.name == 'next'

    def merge(self, paths):
        first, *rest = paths
        merged = first.copy()
        # most paths agree with what is merged so far, and joining every binding of those anyway dominated analysis
        for path in rest:
            if path.types != merged.types:
                for b in merged.types.keys() | path.types.keys():
                    mine, theirs = merged.types.get(b), path.types.get(b)
                    merged.types[b] = (self.baseline(b) if mine is None else mine) | (self.baseline(b) if theirs is None else theirs)
            if path.versions != merged.versions:
                for b in merged.versions.keys() | path.versions.keys():
                    merged.versions[b] = merged.versions.get(b, INITIAL) | path.versions.get(b, INITIAL)
            if not path.loads <= merged.loads:
                merged.loads |= path.loads
            if not path.killed <= merged.killed:
                merged.killed |= path.killed
        return merged

    def invalidate(self, facts, op, writes=None):
        for binding in facts.types.keys() | facts.versions.keys() if writes is None else writes:
            if isinstance(binding, GlobalRef) and (binding in facts.types or binding in facts.versions):
                facts.types.pop(binding, None)
                facts.killed |= self.loads_by_binding.get(binding, set()) & facts.loads
                facts.versions[binding] = self.clobbers[id(op)]

    def effects(self, op, facts):
        if self.invocations.runs_code(op):
            self.invalidate(facts, op)
        if not isinstance(op, ir.Call):
            return
        effects = self.summaries.effects
        if effects is not None:
            effect = effects.call(self.function.index, op)
        else:
            if not isinstance(op.target, ir.Builtin) or op.target.name not in NUMERIC:
                self.invalidate(facts, op)
            return
        self.invalidate(facts, op, None if effect.invalidates_all_bindings else effect.global_writes)

    def target(self, value, facts):
        operation = self.definitions.get(value)
        if not isinstance(operation, ir.Load):
            return None
        binding = operation.binding
        if not (isinstance(binding, GlobalRef) or isinstance(binding, LocalRef) and not binding.var.boxed):
            return None
        return binding if value in facts.loads and value not in facts.killed \
            and self.load_versions.get(value) == facts.versions.get(binding, INITIAL) else None

    def restrict(self, value, facts, mask):
        binding = self.target(value, facts)
        if binding is not None:
            facts.types[binding] = facts.types.get(binding, self.baseline(binding)) & mask
        return facts

    def refine(self, value, facts, truth, seen=frozenset()):
        if value in seen:
            return facts
        seen = seen | {value}
        op = self.definitions.get(value)
        if isinstance(op, ir.Compute) and op.operator == ir.Operator.NOT:
            return self.refine(op.inputs[0], facts, not truth, seen)
        if isinstance(op, ir.Pick) and op.index == 0:
            return self.refine(op.bundle, facts, truth, seen)
        if isinstance(op, ir.Phi):
            paths = []
            for predecessor, incoming in op.incoming:
                path = facts.copy()
                edge = self.edges.get((predecessor, self.value_blocks[value]))
                if edge is not None:
                    for binding, t in edge.types.items():
                        witnesses = self.loads_by_binding.get(binding, set()) & edge.loads - edge.killed - path.killed
                        if witnesses and edge.versions.get(binding, INITIAL) == path.versions.get(binding, INITIAL):
                            path.types[binding] = path.types.get(binding, self.baseline(binding)) & t
                branch = self.blocks[predecessor].end
                if isinstance(branch, ir.Branch) and branch.value == incoming and branch.condition == ir.Condition.TRUTHY:
                    if (branch.yes == self.value_blocks[value]) != truth:
                        continue
                if isinstance(branch, ir.Branch) and branch.condition == ir.Condition.TRUTHY:
                    path = self.refine(branch.value, path, branch.yes == self.value_blocks[value], seen)
                paths.append(self.refine(incoming, path, truth, seen))
            return self.merge(paths) if paths else facts
        if isinstance(op, ir.Compute) and op.operator.value in ('==', '~=', '!='):
            equal = truth == (op.operator == ir.Operator.EQUAL)
            for candidate, literal in (op.inputs, op.inputs[::-1]):
                if literal not in self.constants:
                    continue
                constant = self.constants[literal]
                selected = candidate
                picked = self.definitions.get(selected)
                if isinstance(picked, ir.Pick) and picked.index == 0:
                    selected = picked.bundle
                call = self.definitions.get(selected)
                if isinstance(call, ir.Call) and isinstance(call.target, ir.Builtin) and call.target.name == 'type' \
                        and self.argument_count(call.arguments) == 1:
                    tag = {b'nil': NIL, b'boolean': BOOL, b'number': NUM, b'string': STR,
                           b'table': TAB, b'function': FUN, b'thread': THREAD}.get(constant)
                    if tag is not None:
                        argument = call.arguments.prefix[0] if call.arguments.prefix else call.arguments.tail
                        return self.restrict(argument, facts, tag if equal else ~tag)
                elif not self.invokes(op) and (equal or constant is None or isinstance(constant, bool)):
                    tag = constant_type(constant)
                    return self.restrict(candidate, facts, tag if equal else ~tag)
        return self.restrict(value, facts, ~FALSY if truth else FALSY)

    # The whole cart's flow (valueflow.py) knows what each value can hold anywhere, and this flow what it can hold
    # on the paths through this function: both are sound, so a value holds only what both allow. What comes from
    # tables or other functions this flow only knows through the summaries, which the cart's flow is finer than, so
    # there its sets are the answer. A value the cart's flow never reaches is code nothing runs, which keeps what
    # this flow says.
    SOLVED = (ir.LoadIndex, ir.Call, ir.Variadic, ir.IteratorNext, ir.Random)

    def bounded(self, op, value, t: int) -> int:
        flow = self.summaries.flow
        solved = flow.value(self.function.index, value) if flow is not None else frozenset()
        if not solved:
            return t
        return valueflow.kinds(solved) if isinstance(op, self.SOLVED) else t & valueflow.kinds(solved)

    def bounded_shapes(self, op, value, shapes: Shapes) -> Shapes:
        flow = self.summaries.flow
        solved = flow.value(self.function.index, value) if flow is not None else frozenset()
        if not solved:
            return shapes
        sites = frozenset(v.site for v in solved if isinstance(v, valueflow.Table))
        return Shapes(sites if shapes.unknown or isinstance(op, self.SOLVED) else shapes.sites & sites)

    def analyze(self):
        self.value_blocks = {value: block.index for block in self.blocks.values() for op in block.operations for value in ir.results(op)}
        changed = True
        while changed:
            previous = dict(self.values), dict(self.var_types), dict(self.shapes), dict(self.var_shapes)
            for block in self.ordered_blocks:
                for op in block.operations:
                    for value in ir.results(op):
                        self.shapes[value] = self.shape(value) | self.bounded_shapes(op, value, self.operation_shapes(op, block.index))
                    result = self.operation_type(op, block=block.index)
                    if result is not None:
                        self.values[op.result] = self.get(op.result) | self.bounded(op, op.result, result)
                    if isinstance(op, ir.NumericNext):
                        self.values[op.value], self.values[op.valid] = NUM, BOOL
                    if isinstance(op, ir.Store) and isinstance(op.binding, LocalRef) and not op.binding.var.boxed:
                        self.var_types[id(op.binding.var)] |= self.get(op.value)
                        self.var_shapes[id(op.binding.var)] |= self.shape(op.value)
            changed = previous != (self.values, self.var_types, self.shapes, self.var_shapes)
        self.baseline_values = dict(self.values)
        self.values = {}
        changed = True
        while changed:
            previous = dict(self.values), dict(self.edges), dict(self.load_versions)
            for block in self.reachable_blocks:
                paths = [self.edges[pred, block.index] for pred in self.predecessors.get(block.index, ())
                         if (pred, block.index) in self.edges]
                if block.index == 0:
                    paths.append(Facts(dict(self.initial)))
                if not paths:
                    continue
                facts = self.merge(paths)
                # a block adds a load per Load operation, and copying a frozen set for each made long blocks quadratic
                facts.loads, facts.killed = set(facts.loads), set(facts.killed)
                for op in block.operations:
                    result = self.operation_type(op, facts, block.index)
                    if result is not None:
                        self.values[op.result] = self.get(op.result) | self.bounded(op, op.result, result)
                    if isinstance(op, ir.Load):
                        facts.loads.add(op.result)
                        facts.killed.discard(op.result)
                        versions = facts.versions.setdefault(op.binding, INITIAL)
                        self.load_versions[op.result] = self.load_versions.get(op.result, frozenset()) | versions
                    if isinstance(op, ir.NumericNext):
                        self.values[op.value], self.values[op.valid] = NUM, BOOL
                    if isinstance(op, ir.Store):
                        facts.killed |= self.loads_by_binding.get(op.binding, set()) & facts.loads
                        if not isinstance(op.binding, LocalRef) or not op.binding.var.boxed:
                            facts.types[op.binding] = self.get(op.value)
                            facts.versions[op.binding] = frozenset({Stored(op.value)})
                    self.effects(op, facts)
                facts.loads, facts.killed = frozenset(facts.loads), frozenset(facts.killed)
                match block.end:
                    case ir.Jump(target):
                        self.edges[block.index, target] = facts
                    case ir.Branch(value, yes, no, condition):
                        self.edges[block.index, yes] = self.refine(value, facts.copy(), True) if condition == ir.Condition.TRUTHY else facts.copy()
                        self.edges[block.index, no] = self.refine(value, facts.copy(), False) if condition == ir.Condition.TRUTHY else facts.copy()
            changed = previous != (self.values, self.edges, self.load_versions)
        for value, t in self.baseline_values.items():
            if value not in self.values:
                self.values[value] = t
        return self
