"""Values the flow knows: an operation that does nothing observable but give a value, which in every context of the
body is one constant, is that constant; and an operation that does nothing observable, whose results nothing uses,
goes.

Observable is what a run could tell apart: running the cart's code (a call of a cart function, a metamethod an
operator or an index can take), an error raised (indexing what isn't a table, arithmetic on what isn't a number, a
builtin refusing its arguments), a write, or talking to the console. Making a table, a closure or a string isn't:
nothing that doesn't hold it can find it. An operation that does something observable stays even where its value is
known, and the operations reading its value read the constant through what picks it out.

The flow's values are per context, and a body serves the contexts its entry is reached through (ValueFlow.body_value),
so a value is a constant here only where it is the same constant in each of them.
"""
from collections.abc import Mapping
from dataclasses import dataclass, replace

from . import ir
from .builtin_facts import Builtin, Calls
from .lattice import NUM, STR, TAB, Body, Shapes
from .table_facts import TableFacts
from .valueflow import Primitive, Str, Table, ValueFlow, kinds

_CONSTANTS = {Primitive.NIL: None, Primitive.FALSE: False, Primitive.TRUE: True}
_ORDERED = (ir.Operator.LESS, ir.Operator.LESS_EQUAL, ir.Operator.GREATER, ir.Operator.GREATER_EQUAL)
_EQUALITY = (ir.Operator.EQUAL, ir.Operator.NOT_EQUAL)


@dataclass(frozen=True)
class Settled:
    function: ir.Function
    # operations made the constant they give, and those dropped as nothing observed what they did (constants and
    # loads aside)
    constants: int
    dropped: int


class _Quiet:
    """Whether an operation of a body does nothing observable, by what its operands can be there."""

    def __init__(self, fid: int, flow: ValueFlow, body: Body, facts: Mapping[str, Builtin]):
        self.fid, self.flow, self.body, self.facts = fid, flow, body, facts
        self.tables = TableFacts(flow)

    def values(self, value: ir.Value) -> frozenset:
        return self.flow.body_value(self.fid, self.body, value)

    def __call__(self, op: ir.Operation, constants: Mapping[ir.Value, object]) -> bool:
        match op:
            case ir.Constant() | ir.Alias() | ir.Phi() | ir.Closure() | ir.Load():
                return True
            case ir.Pick() if type(op) is ir.Pick:
                # a loop's own picks are the loop's to emit
                return True
            case ir.Compute():
                return self.operator(op)
            case ir.LoadIndex(_, owner, key, mode):
                owners = self.values(owner)
                if not owners or not all(isinstance(value, Table) for value in owners):
                    return False
                constant = constants.get(key)
                named = constant if isinstance(constant, (bytes, int)) and not isinstance(constant, bool) else None
                sites = frozenset(value.site for value in owners)
                return not self.tables.index_invokes(Shapes(sites), mode, named) \
                    and (mode == ir.IndexMode.RAW or all(self.chain_ends(site, set()) for site in sites))
            case ir.Call(_, ir.Builtin(name)):
                facts = self.facts[name]
                return not (facts.fails or facts.writes or facts.array_writes or facts.external or facts.suspends
                            or facts.calls != Calls.NEVER)
        return False

    def chain_ends(self, site: int, below: set[int]) -> bool:
        """Whether every chain of __index tables from the site's tables ends: one that comes back round fails the read
        once it has gone round often enough."""
        if site in below:
            return False
        below.add(site)
        ends = all(self.chain_ends(handler.site, below) for handler in self.flow.handlers(frozenset({site}), ("__index",))
                   if isinstance(handler, Table))
        below.discard(site)
        return ends

    def operator(self, op: ir.Compute) -> bool:
        operands = [self.values(value) for value in op.inputs]
        if not all(operands):
            return False
        types = [kinds(values) for values in operands]
        handled = bool(self.flow.operator(self.fid, op.result))
        match op.operator:
            case ir.Operator.NOT:
                return True
            case operator if operator in _EQUALITY:
                return not handled
            case operator if operator in _ORDERED:
                return all(t == NUM for t in types) or all(t & ~STR == 0 for t in types)
            case ir.Operator.CONCATENATE:
                return all(t & ~(STR | NUM) == 0 for t in types)
            case ir.Operator.LENGTH:
                return types[0] & ~(STR | TAB) == 0 and not handled
        # arithmetic and bitwise operators: anything but numbers can fail or take a metamethod
        return all(t == NUM for t in types)


def _constant(values: frozenset):
    """The constant every value of the set is, or the set itself when it isn't one."""
    if len(values) != 1:
        return values
    value = next(iter(values))
    if isinstance(value, Str):
        return value.value
    return _CONSTANTS.get(value, values)


def settle(function: ir.Function, flow: ValueFlow, body: Body, facts: Mapping[str, Builtin]) -> Settled:
    quiet = _Quiet(function.index, flow, body, facts)
    constants = {op.result: op.value for block in function.blocks for op in block.operations
                 if isinstance(op, ir.Constant)}
    made = 0
    blocks = []
    for block in function.blocks:
        operations = []
        for op in block.operations:
            results = ir.results(op)
            # a call gives its values as one, of which a pick is what takes the first
            if isinstance(op, (ir.Constant, ir.Call)) or len(results) != 1 or not quiet(op, constants):
                operations.append(op)
                continue
            known = _constant(quiet.values(results[0]))
            if isinstance(known, frozenset):
                operations.append(op)
                continue
            constants[results[0]] = known
            operations.append(ir.Constant(results[0], known))
            made += 1
        blocks.append(replace(block, operations=tuple(operations)))
    unobserved = _Unobserved(blocks, quiet, constants)
    blocks = [replace(block, operations=tuple(op for op in block.operations if id(op) in unobserved.live))
              for block in blocks]
    results = {value for block in blocks for op in block.operations for value in ir.results(op)}
    # a table nothing builds takes none of the frame's storage
    targets = {op.storage if isinstance(op, ir.Allocate) else op.result_storage
               for block in blocks for op in block.operations if isinstance(op, (ir.Allocate, ir.Call, ir.Compute))}
    settled = replace(function, blocks=tuple(blocks),
                      frame_storage=tuple(target for target in function.frame_storage if target in targets),
                      calls={source: call for source, call in function.calls.items() if call.result in results},
                      expressions={source: value for source, value in function.expressions.items() if value in results})
    return Settled(settled, made, unobserved.dropped)


class _Unobserved:
    """The operations a run of the function can tell happened, as `live`: every one doing something observable, and
    what gives the values those read."""

    def __init__(self, blocks: list[ir.Block], quiet: _Quiet, constants: Mapping[ir.Value, object]):
        self.quiet, self.constants = quiet, constants
        operations = [op for block in blocks for op in block.operations]
        self.definitions = {value: op for op in operations for value in ir.results(op)}
        self.live: set[int] = set()
        self.pending: list[ir.Operation] = []
        for op in operations:
            if not self.removable(op):
                self.reached(op)
        for block in blocks:
            for value in ir.operands(block.end):
                self.used(value)
        while self.pending:
            op = self.pending.pop()
            for value in ir.operands(op):
                self.used(value)
        dropped = [op for op in operations if id(op) not in self.live]
        self.dropped = sum(not isinstance(op, (ir.Constant, ir.Load)) for op in dropped)

    def reached(self, op: ir.Operation):
        if id(op) not in self.live:
            self.live.add(id(op))
            self.pending.append(op)

    def used(self, value: ir.Value):
        op = self.definitions.get(value)
        if op is not None:
            self.reached(op)

    def removable(self, op: ir.Operation) -> bool:
        return bool(ir.results(op)) and self.quiet(op, self.constants)
