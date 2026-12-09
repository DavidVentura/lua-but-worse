from dataclasses import dataclass
from functools import reduce
from types import MappingProxyType
from typing import TYPE_CHECKING, Iterable, Mapping, Optional, Sequence, TypeVar

from . import ast, ir
from .bounds import Bound, access_bounds
from .lattice import NIL, NONE, NUM, SCALAR, Body, Contents, Shapes, NO_SHAPES, TypeSummaries, constant_type, only
from .results import ResultCount
from .resolve import Binding, LocalRef, Resolution
from .table_facts import Access, Indexing
from .valueflow import REST, Context, Table, kinds
from .invocation import Invocations

if TYPE_CHECKING:
    from .codegen import DirectCall


class FlowQueries:
    # what FunctionFacts holds, which these queries read
    values: Mapping[ir.Value, int]
    shapes: Mapping[ir.Value, Shapes]
    constants: Mapping[ir.Value, ir.ConstantValue]
    counts: Mapping[ir.Value, Optional[ResultCount]]
    bundles: Mapping[ir.Value, tuple[Contents, ...]]
    direct: Mapping[str, tuple['DirectCall', ...]]

    def get(self, value: ir.Value) -> int:
        return self.values.get(value, NONE)

    def shape(self, value: ir.Value) -> Shapes:
        return self.shapes.get(value, NO_SHAPES)

    def count(self, value: ir.Value) -> ResultCount:
        count = self.counts.get(value, ResultCount(1))
        if count is None:
            raise ValueError('a nonreturning operation has no result count')
        return count

    def argument_count(self, args: ir.Arguments) -> ResultCount:
        return args.count(self.count(args.tail) if args.tail is not None else ResultCount(0))

    def arguments(self, args: ir.Arguments, count: int) -> list[int]:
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

    def direct_entry(self, name: str, args: ir.Arguments) -> Optional['DirectCall']:
        """The first of a builtin's direct entries that a call to it fits, if any does."""
        return self.fitting_entry(self.direct[name], args)

    def fitting_entry(self, calls: Sequence['DirectCall'], args: ir.Arguments) -> Optional['DirectCall']:
        """The first of these entries that a call with these arguments fits, if any does."""
        count = self.argument_count(args)
        width = max([len(c.entry.params) for c in calls] + [count.value or 0])
        inputs = self.arguments(args, width)
        constant = [i < len(args.prefix) and args.prefix[i] in self.constants for i in range(width)]
        return next((c for c in calls if c.fits(count, inputs, constant)), None)

    def may_be_element_key(self, key: ir.Value) -> bool:
        # a key with no type seen yet is in code the flow hasn't reached, which can still turn out to write one
        return not isinstance(self.constants.get(key), bytes) and bool(self.get(key) & NUM or self.get(key) == NONE)


@dataclass(frozen=True)
class OperationFacts:
    invokes: bool
    lookup: bool = False
    custom_iteration: bool = False
    local_access: Optional[Indexing] = None
    sites_access: Optional[Indexing] = None


# what an operation is known by among a function's facts: its first result, or its id if it gives none. Compiling
# keeps both for an operation it keeps (controlflow.executable), so this is how a fact the solve found of an operation
# of the solved code is read for the operation of the lowered code it became
OperationKey = ir.Value | int


def operation_key(op: ir.Operation[ir.Stage]) -> OperationKey:
    results = ir.results(op)
    return results[0] if results else id(op)


@dataclass(frozen=True)
class Ran:
    # what the solve ran of lowered code in some contexts: the operations made of those it ran, by operation_key, the
    # blocks it entered and the blocks whose end it reached
    operations: frozenset[OperationKey]
    entered: frozenset[int]
    finished: frozenset[int]


# by each context the solve ran any of a lowered function in, what it ran of it (controlflow.executable)
Reach = Mapping[Context, Ran]


def body_ran(reach: Reach, contexts: Iterable[Context]) -> Ran:
    found = [reach[context] for context in contexts if context in reach]
    return Ran(frozenset().union(*(ran.operations for ran in found)), frozenset().union(*(ran.entered for ran in found)),
               frozenset().union(*(ran.finished for ran in found)))


@dataclass(frozen=True)
class FunctionFacts(FlowQueries):
    function: ir.Function[ir.Lowered]
    values: Mapping[ir.Value, int]
    shapes: Mapping[ir.Value, Shapes]
    var_types: Mapping[int, int]
    boxed: frozenset[int]
    initial: Mapping[LocalRef, int]
    constants: Mapping[ir.Value, bytes | int | bool | None]
    counts: Mapping[ir.Value, Optional[ResultCount]]
    bundles: Mapping[ir.Value, tuple[Contents, ...]]
    direct: Mapping[str, tuple['DirectCall', ...]]
    shape_keys: Mapping[int, tuple[bytes, ...]]
    operations: tuple[ir.Operation[ir.Lowered], ...]
    operation_facts: Mapping[ir.Value | int, OperationFacts]
    expression_types: Mapping[int, int]
    read_types: Mapping[int, int]
    # the element reads, by result, that find an element in every table they can read, as nothing makes their
    # tables shorter than the key, and the element writes, by id, that replace one
    found_elements: frozenset[ir.Value] = frozenset()
    kept_elements: frozenset[int] = frozenset()
    # the getmetatable calls, by result, whose argument's metatables never hold __metatable, so they give the
    # metatable itself
    unprotected: frozenset[ir.Value] = frozenset()

    def numeric_vars(self) -> set[int]:
        """ids of the locals that only ever hold numbers."""
        return {vid for vid, t in self.var_types.items() if t == NUM and vid not in self.boxed}

    def scalar_vars(self) -> set[int]:
        """ids of the other locals that never hold a reference: booleans, nil, and numbers mixed with those."""
        return {vid for vid, t in self.var_types.items() if only(t, SCALAR) and t != NUM and vid not in self.boxed}

    def type_of(self, expression: ast.Expr, res: Resolution) -> int:
        if isinstance(expression, (ast.Nil, ast.Bool, ast.Number, ast.String)):
            return constant_type(None if isinstance(expression, ast.Nil) else expression.bits
                                 if isinstance(expression, ast.Number) else expression.value)
        return self.expression_types[res.ordinal(expression)]


def project_body(function: ir.Function[ir.Lowered], summaries: TypeSummaries, body: Body,
                 reach: Reach) -> FunctionFacts:
    flow = summaries.flow
    assert flow is not None
    contexts = flow.body_contexts(function.index, body)
    if not contexts and any(block.operations or not isinstance(block.end, ir.Unreachable) for block in function.blocks):
        raise ValueError('cannot project an unreached function body')
    ran = body_ran(reach, contexts).operations
    operations = tuple(op for block in function.blocks for op in block.operations if operation_key(op) in ran)
    definitions = {value: op for op in operations for value in ir.results(op)}
    held = {value: flow.body_value(function.index, body, value) for value in definitions}
    # an alias is the value it renames, so it holds no more than that value does: one made after the solve, of a read
    # forwarded to the value stored there, still has the facts the solve found for the read
    for op in operations:
        if isinstance(op, ir.Alias) and op.value in held and held[op.value] <= held[op.result]:
            held[op.result] = held[op.value]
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
        for op in block.operations:
            if not isinstance(op, (ir.Call, ir.IteratorNext, ir.Variadic)) or op.result not in ran:
                continue
            observed = [seen for context in contexts if context in reach and op.result in reach[context].operations
                        if (seen := flow.call_count(context, op.result)) is not None]
            count = reduce(ResultCount.join, observed) if observed else None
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
    bounds = access_bounds(function)

    def within(owner: ir.Value, at: ir.Value | int, bound: Optional[Bound]) -> bool:
        sites = shapes.get(owner, NO_SHAPES)
        if bound is None or not sites.sites or sites.unknown:
            return False
        # a bound a generic for's key gives holds only where the loop is the builtin's it needs (_Solver.take_bound)
        if any(flow.walk(function.index, loop) != kind for loop, kind in bounds.conditions.get(at, ())):
            return False
        return all(flow.within(site, bound.range()) for site in sites.sites)
    found_elements = frozenset(op.result for op in operations if isinstance(op, ir.LoadIndex)
                               and within(op.owner, op.result, bounds.reads.get(op.result)))
    kept_elements = frozenset(id(op) for op in operations if isinstance(op, ir.StoreIndex)
                              and within(op.owner, id(op), bounds.writes.get(id(op))))
    unprotected = frozenset(op.result for op in operations if isinstance(op, ir.Call)
                            and isinstance(op.target, ir.Builtin) and op.target.name == "getmetatable"
                            and op.arguments.prefix and not any(
                                isinstance(v, Table) and flow.protected(v.site)
                                for v in flow.body_value(function.index, body, op.arguments.prefix[0])))
    expression_types = {source: values.get(value, NONE) for source, value in function.expressions.items()}
    read_types = {source: values.get(value, NONE) for source, value in function.expressions.items()
                  if isinstance(definitions.get(value), ir.Load)}
    return FunctionFacts(function, _immutable(values), _immutable(shapes), _immutable(var_types), boxed,
                         _immutable(initial), _immutable(function.constants), _immutable(counts), _immutable(bundles),
                         MappingProxyType(summaries.direct), MappingProxyType(summaries.shape_keys), operations,
                         _immutable(facts), _immutable(expression_types), _immutable(read_types), found_elements,
                         kept_elements, unprotected)


K = TypeVar("K")
V = TypeVar("V")


def _immutable(values: Mapping[K, V]) -> Mapping[K, V]:
    return MappingProxyType(dict(values))
