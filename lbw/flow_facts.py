from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Mapping, Optional

from . import ast, ir
from .lattice import NIL, NONE, NUM, SCALAR, TAB, Body, Contents, Shapes, NO_SHAPES, TypeSummaries, constant_type, only
from .results import ResultCount
from .resolve import Binding, LocalRef
from .table_facts import Access, Indexing
from .valueflow import REST, Table, kinds
from .invocation import Invocations

if TYPE_CHECKING:
    from .codegen import DirectCall


class FlowQueries:
    def get(self, value):
        return self.values.get(value, NONE)

    def shape(self, value):
        return self.shapes.get(value, NO_SHAPES)

    def count(self, value):
        count = self.counts.get(value, ResultCount(1))
        if count is None:
            raise ValueError('a nonreturning operation has no result count')
        return count

    def argument_count(self, args):
        return args.count(self.count(args.tail) if args.tail is not None else ResultCount(0))

    def arguments(self, args, count):
        result = []
        tail_count = self.count(args.tail) if args.tail is not None else ResultCount(0)
        for i in range(count):
            if i < len(args.prefix):
                result.append(self.get(args.prefix[i]))
                continue
            position = i - len(args.prefix)
            if args.tail is None or tail_count.value is not None and position >= tail_count.value:
                result.append(NIL)
                continue
            bundle = self.bundles.get(args.tail)
            if bundle is None:
                result.append(self.get(args.tail) if position == 0 else NIL)
                continue
            result.append(bundle[min(position, REST)].types)
        return result

    def direct_entry(self, name, args):
        """The first of a builtin's direct entries that a call to it fits, if any does."""
        return self.fitting_entry(self.direct[name], args)

    def fitting_entry(self, calls, args):
        """The first of these entries that a call with these arguments fits, if any does."""
        count = self.argument_count(args)
        width = max([len(c.entry.params) for c in calls] + [count.value or 0])
        inputs = self.arguments(args, width)
        constant = [i < len(args.prefix) and args.prefix[i] in self.constants for i in range(width)]
        return next((c for c in calls if c.fits(count, inputs, constant)), None)

    def shaped_field(self, owner, key):
        """A constructor site of the tables owner can be, and the index of key among its keys, when every one of
        those sites has the same keys, and so the same layout, which then keeps key in one slot for them all."""
        name, shapes = self.constants.get(key), self.shape(owner)
        # indexing nil is an error, which the shaped access raises as well
        if not isinstance(name, bytes) or shapes.unknown or not shapes.sites or not only(self.get(owner), TAB | NIL) \
                or not self.get(owner) & TAB:
            return None
        site = min(shapes.sites)
        keys = self.shape_keys.get(site, ())
        if name not in keys or any(frozenset(self.shape_keys.get(other, ())) != frozenset(keys) for other in shapes.sites):
            return None
        return site, keys.index(name)

    def may_be_element_key(self, key):
        # a key with no type seen yet is in code the flow hasn't reached, which can still turn out to write one
        return not isinstance(self.constants.get(key), bytes) and bool(self.get(key) & NUM or self.get(key) == NONE)


@dataclass(frozen=True)
class OperationFacts:
    invokes: bool
    lookup: bool = False
    custom_iteration: bool = False
    local_access: Optional[Indexing] = None
    sites_access: Optional[Indexing] = None


def operation_key(op):
    results = ir.results(op)
    return results[0] if results else id(op)


@dataclass(frozen=True)
class FunctionFacts(FlowQueries):
    function: ir.Function
    values: Mapping[ir.Value, int]
    shapes: Mapping[ir.Value, Shapes]
    var_types: Mapping[int, int]
    boxed: frozenset[int]
    initial: Mapping[Binding | ir.Cell, int]
    constants: Mapping[ir.Value, bytes | int | bool | None]
    counts: Mapping[ir.Value, Optional[ResultCount]]
    bundles: Mapping[ir.Value, tuple[Contents, ...]]
    direct: Mapping[str, tuple['DirectCall', ...]]
    shape_keys: Mapping[int, tuple[bytes, ...]]
    operations: tuple[ir.Operation, ...]
    operation_facts: Mapping[ir.Value | int, OperationFacts]
    expression_types: Mapping[int, int]
    read_types: Mapping[int, int]

    def numeric_vars(self):
        """ids of the locals that only ever hold numbers."""
        return {vid for vid, t in self.var_types.items() if t == NUM and vid not in self.boxed}

    def scalar_vars(self):
        """ids of the other locals that never hold a reference: booleans, nil, and numbers mixed with those."""
        return {vid for vid, t in self.var_types.items() if only(t, SCALAR) and t != NUM and vid not in self.boxed}

    def type_of(self, expression):
        if isinstance(expression, (ast.Nil, ast.Bool, ast.Number, ast.String)):
            return constant_type(None if isinstance(expression, ast.Nil) else expression.bits
                                 if isinstance(expression, ast.Number) else expression.value)
        return self.expression_types[id(expression)]


def project_body(function: ir.Function, summaries: TypeSummaries, body: Body) -> FunctionFacts:
    flow = summaries.flow
    assert flow is not None
    contexts = flow.body_contexts(function.index, body)
    if not contexts and any(block.operations or not isinstance(block.end, ir.Unreachable) for block in function.blocks):
        raise ValueError('cannot project an unreached function body')
    reached = flow.reached(function.index, body)
    operations = tuple(op for block in function.blocks for position, op in enumerate(block.operations)
                       if (block.index, position) in reached)
    definitions = {value: op for op in operations for value in ir.results(op)}
    held = {value: flow.body_value(function.index, body, value) for value in definitions}
    values = {value: kinds(sources) for value, sources in held.items()}
    shapes = {value: Shapes(frozenset(v.site for v in sources if isinstance(v, Table)))
              for value, sources in held.items()}
    initial = {binding: kinds(frozenset(v for context in contexts for v in flow.context_parameter(context, index)))
               for index, binding in enumerate(function.params)} if contexts else {}
    var_types = {id(binding.var): types for binding, types in initial.items()}
    boxed = frozenset(id(binding.var) for binding in function.params if binding.var.boxed) | frozenset(
        id(op.binding.var) for op in operations if isinstance(op, (ir.Load, ir.Store))
        and isinstance(op.binding, LocalRef) and op.binding.var.boxed)
    for op in operations:
        if not isinstance(op, (ir.Load, ir.Store)) or not isinstance(op.binding, LocalRef):
            continue
        value = op.result if isinstance(op, ir.Load) else op.value
        var = op.binding.var
        types = values.get(value, NONE)
        if var.boxed:
            types |= kinds(flow.variable(var))
        var_types[id(var)] = var_types.get(id(var), NONE) | types
    counts = {}
    bundles = {}
    for block in function.blocks:
        for position, op in enumerate(block.operations):
            if (block.index, position) not in reached or not isinstance(op, (ir.Call, ir.IteratorNext, ir.Variadic)):
                continue
            observed = [count for context in contexts if (context, block.index, position) in flow.points
                        if (count := flow.call_count(context, op.result)) is not None]
            count = observed[0] if observed else None
            for other in observed[1:]:
                count = count.join(other)
            counts[op.result] = count
            if count is not None:
                bundles[op.result] = tuple(Contents(kinds(sources),
                                                    Shapes(frozenset(v.site for v in sources if isinstance(v, Table))))
                                           for sources in (flow.body_bundle(function.index, body, op.result, position)
                                                           for position in range(REST + 1)))
    invocations = Invocations(summaries, lambda value: values.get(value, NONE),
                              lambda value: shapes.get(value, NO_SHAPES), definitions, function.constants)
    facts = {}
    for op in operations:
        lookup = invocations.lookup(op) if isinstance(op, ir.Call) else False
        custom = invocations.custom(op.kind, op.table) if isinstance(op, ir.IteratorState) else \
            invocations.custom_state(op.kind, op.state) if isinstance(op, (ir.IteratorControl, ir.IteratorNext)) else False
        local_access = sites_access = None
        if isinstance(op, ir.LoadIndex):
            local_access = invocations.tables.indexing(shapes.get(op.owner, NO_SHAPES), op.mode,
                                                       function.constants.get(op.key))
        if isinstance(op, ir.StoreIndex):
            key = function.constants.get(op.key)
            local_access = invocations.tables.indexing(shapes.get(op.owner, NO_SHAPES), op.mode, key, Access.WRITE)
            sites = Shapes(frozenset(v.site for v in flow.value(function.index, op.owner) if isinstance(v, Table)))
            sites_access = invocations.tables.indexing(sites, op.mode, key, Access.WRITE)
        facts[operation_key(op)] = OperationFacts(invocations.runs_code(op), lookup, custom, local_access, sites_access)
    immutable = lambda values: MappingProxyType(dict(values))
    expression_types = {source: values.get(value, NONE) for source, value in function.expressions.items()}
    read_types = {source: values.get(value, NONE) for source, value in function.expressions.items()
                  if isinstance(definitions.get(value), ir.Load)}
    return FunctionFacts(function, immutable(values), immutable(shapes), immutable(var_types), boxed,
                         immutable(initial), immutable(function.constants), immutable(counts), immutable(bundles),
                         MappingProxyType(summaries.direct), MappingProxyType(summaries.shape_keys), operations, immutable(facts),
                         immutable(expression_types), immutable(read_types))
