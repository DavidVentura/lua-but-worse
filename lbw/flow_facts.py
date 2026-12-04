from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Mapping, Optional

from . import ast, ir
from .lattice import ANY, NIL, NONE, NUM, SCALAR, TAB, Shapes, NO_SHAPES, constant_type, only
from .results import Position, ResultCount, project
from .resolve import Binding
from .table_facts import Access, Indexing
from .valueflow import Table

if TYPE_CHECKING:
    from .codegen import DirectCall


class FlowQueries:
    def get(self, value):
        return self.values.get(value, NONE)

    def shape(self, value):
        return self.shapes.get(value, NO_SHAPES)

    def count(self, value):
        return self.counts.get(value, ResultCount(1))

    def argument_count(self, args):
        return args.count(self.count(args.tail) if args.tail is not None else ResultCount(0))

    def spread(self, args, count, read, unknown, missing):
        result = []
        tail_count = self.count(args.tail) if args.tail is not None else ResultCount(0)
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

    def direct_entry(self, name, args):
        """The first of a builtin's direct entries that a call to it fits, if any does."""
        calls = self.direct[name]
        inputs = self.arguments(args, max(len(c.entry.params) for c in calls))
        return next((c for c in calls if c.fits(self.argument_count(args), inputs)), None)

    def shaped_field(self, owner, key):
        name = self.constants.get(key)
        site = self.shape(owner).single()
        # indexing nil is an error, which the shaped access raises as well
        if not isinstance(name, bytes) or site is None or not only(self.get(owner), TAB | NIL) or not self.get(owner) & TAB:
            return None
        keys = self.shape_keys.get(site, ())
        return (site, keys.index(name)) if name in keys else None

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
    initial: Mapping[Binding | ir.Cell, int]
    constants: Mapping[ir.Value, bytes | int | bool | None]
    counts: Mapping[ir.Value, ResultCount]
    direct: Mapping[str, tuple['DirectCall', ...]]
    shape_keys: Mapping[int, tuple[bytes, ...]]
    operations: tuple[ir.Operation, ...]
    operation_facts: Mapping[ir.Value | int, OperationFacts]
    expression_types: Mapping[int, int]
    read_types: Mapping[int, int]

    def numeric_vars(self):
        """ids of the locals that only ever hold numbers."""
        return {vid for vid, t in self.var_types.items() if t == NUM}

    def scalar_vars(self):
        """ids of the other locals that never hold a reference: booleans, nil, and numbers mixed with those."""
        return {vid for vid, t in self.var_types.items() if only(t, SCALAR) and t != NUM}

    def type_of(self, expression):
        if isinstance(expression, (ast.Nil, ast.Bool, ast.Number, ast.String)):
            return constant_type(None if isinstance(expression, ast.Nil) else expression.bits
                                 if isinstance(expression, ast.Number) else expression.value)
        return self.expression_types[id(expression)]


def freeze(flow) -> FunctionFacts:
    operations = tuple(flow.operations)
    facts = {}
    for op in operations:
        invocations = flow.invocations
        lookup = invocations.lookup(op) if isinstance(op, ir.Call) else False
        custom = invocations.custom(op.kind, op.table) if isinstance(op, ir.IteratorState) else \
            invocations.custom_state(op.kind, op.state) if isinstance(op, (ir.IteratorControl, ir.IteratorNext)) else False
        local_access = sites_access = None
        if isinstance(op, ir.StoreIndex):
            key = flow.constants.get(op.key)
            local_access = invocations.tables.indexing(flow.shape(op.owner), op.mode, key, Access.WRITE)
            whole = flow.summaries.flow
            sites = Shapes(frozenset(v.site for v in whole.value(flow.function.index, op.owner)
                                     if isinstance(v, Table))) if whole is not None else flow.shape(op.owner)
            sites_access = invocations.tables.indexing(sites, op.mode, key, Access.WRITE)
        facts[operation_key(op)] = OperationFacts(invocations.runs_code(op), lookup, custom, local_access, sites_access)
    immutable = lambda values: MappingProxyType(dict(values))
    expression_types = {source: flow.get(value) for source, value in flow.function.expressions.items()}
    read_types = {source: flow.get(value) for source, value in flow.function.expressions.items()
                  if isinstance(flow.definitions.get(value), ir.Load)}
    return FunctionFacts(flow.function, immutable(flow.values), immutable(flow.shapes), immutable(flow.var_types),
                         immutable(flow.initial), immutable(flow.constants), immutable(flow.counts),
                         MappingProxyType(flow.direct), MappingProxyType(flow.shape_keys), operations, immutable(facts),
                         immutable(expression_types), immutable(read_types))
