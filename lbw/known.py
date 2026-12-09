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
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, replace
from typing import Optional, TypeGuard, Union

from . import ir
from .builtin_facts import Builtin, Calls
from .construction import first_metatables
from .lattice import NUM, STR, TAB, Body, Shapes
from .resolve import Binding, LocalRef
from .table_facts import Access, TableFacts
from .valueflow import AbstractValue, Num, Primitive, Str, Table, ValueFlow, kinds

_CONSTANTS = {Primitive.NIL: None, Primitive.FALSE: False, Primitive.TRUE: True}
_ORDERED = (ir.Operator.LESS, ir.Operator.LESS_EQUAL, ir.Operator.GREATER, ir.Operator.GREATER_EQUAL)
_EQUALITY = (ir.Operator.EQUAL, ir.Operator.NOT_EQUAL)


@dataclass(frozen=True)
class Settled:
    function: ir.Function[ir.Lowered]
    # operations made the constant they give, those dropped as nothing observed what they did (constants and locals'
    # loads and stores aside), and the tables among them
    constants: int
    dropped: int
    tables: int


class _Quiet:
    """Whether an operation of a body does nothing observable, by what its operands can be there."""

    def __init__(self, fid: int, flow: ValueFlow, body: Body, facts: Mapping[str, Builtin]):
        self.fid, self.flow, self.body, self.facts = fid, flow, body, facts
        self.tables = TableFacts(flow)

    def values(self, value: ir.Value) -> frozenset[AbstractValue]:
        return self.flow.body_value(self.fid, self.body, value)

    def __call__(self, op: ir.Operation[ir.Lowered], constants: Mapping[ir.Value, object]) -> bool:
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
                tables = [value for value in owners if isinstance(value, Table)]
                if not owners or len(tables) != len(owners):
                    return False
                constant = constants.get(key)
                named = constant if isinstance(constant, (bytes, int)) and not isinstance(constant, bool) else None
                sites = frozenset(table.site for table in tables)
                return not self.tables.index_invokes(Shapes(sites), mode, named) \
                    and (mode == ir.IndexMode.RAW or all(self.chain_ends(site) for site in sites))
            case ir.Call(_, ir.Builtin(name)):
                facts = self.facts[name]
                return not (facts.fails or facts.writes or facts.array_writes or facts.external or facts.suspends
                            or facts.calls != Calls.NEVER)
        return False

    def chain_ends(self, site: int) -> bool:
        """Whether every chain of __index tables from the site's tables ends: one that comes back round fails the read
        once it has gone round often enough."""
        # depth first with a stack of its own, as a chain can be longer than Python's stack is deep: a chain comes back
        # round where it reaches a table still on the path to it
        on_path = {site}
        ended: set[int] = set()
        path = [(site, self.next_handlers(site))]
        while path:
            below, handlers = path[-1]
            handler = next(handlers, None)
            if handler is None:
                path.pop()
                on_path.discard(below)
                ended.add(below)
                continue
            if handler in on_path:
                return False
            if handler in ended:
                continue
            on_path.add(handler)
            path.append((handler, self.next_handlers(handler)))
        return True

    def next_handlers(self, site: int) -> Iterator[int]:
        return iter([handler.site for handler in self.flow.handlers(frozenset({site}), ("__index",))
                     if isinstance(handler, Table)])

    def operator(self, op: ir.Compute[ir.Lowered]) -> bool:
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


def _constant(values: frozenset[AbstractValue]) -> Union[ir.ConstantValue, frozenset[AbstractValue]]:
    """The constant every value of the set is, or the set itself when it isn't one."""
    if len(values) != 1:
        return values
    value = next(iter(values))
    if isinstance(value, Str):
        return value.value
    if isinstance(value, Num):
        return value.bits
    if isinstance(value, Primitive) and value in _CONSTANTS:
        return _CONSTANTS[value]
    return values


def settle(function: ir.Function[ir.Lowered], flow: ValueFlow, body: Body, facts: Mapping[str, Builtin]) -> Settled:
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
    unobserved = _Unobserved(blocks, quiet, constants, first_metatables(replace(function, blocks=tuple(blocks))))
    blocks = [replace(block, operations=tuple(op for op in block.operations if id(op) in unobserved.live))
              for block in blocks]
    kept = {value for block in blocks for op in block.operations for value in ir.results(op)}
    # a table nothing builds takes none of the frame's storage
    targets = {op.storage if isinstance(op, ir.Allocate) else op.result_storage
               for block in blocks for op in block.operations if isinstance(op, (ir.Allocate, ir.Call, ir.Compute))}
    settled = replace(function, blocks=tuple(blocks),
                      frame_storage=tuple(target for target in function.frame_storage if target in targets),
                      calls={source: call for source, call in function.calls.items() if call.result in kept},
                      expressions={source: value for source, value in function.expressions.items() if value in kept})
    return Settled(settled, made, unobserved.dropped, unobserved.tables)


def _plain(binding: Binding | ir.Cell) -> TypeGuard[LocalRef]:
    # a local no closure shares is read only by its loads
    return isinstance(binding, LocalRef) and not binding.var.captured


class _Unobserved:
    """The operations a run of the function can tell happened, as `live`: every one doing something observable, and
    what gives the values those read. A table built here that nothing observes isn't built, and what only stores into
    it goes with it: its constructor's stores, the writes that land in it, its setmetatable, and the stores of locals
    only it is in. Observing it is anything else done with it: a read, passing it, storing it elsewhere, comparing,
    returning it or keying by it. A local nothing reads is stored to by nothing, which can leave a table only it held
    unobserved; a result local starts as nil, so a local held is one every store gives the table or nil."""

    def __init__(self, blocks: list[ir.Block[ir.Lowered]], quiet: _Quiet, constants: Mapping[ir.Value, object],
                 first: frozenset[int]):
        self.quiet, self.constants, self.first = quiet, constants, first
        operations = [op for block in blocks for op in block.operations]
        self.definitions = {value: op for op in operations for value in ir.results(op)}
        self.stores: dict[LocalRef, list[ir.Store[ir.Lowered]]] = {}
        for op in operations:
            if isinstance(op, ir.Store) and _plain(op.binding):
                self.stores.setdefault(op.binding, []).append(op)
        self.held: dict[LocalRef, ir.Value] = {}
        self.hold()
        # by table, what only stores into it
        self.attached: dict[ir.Value, list[ir.Operation[ir.Lowered]]] = {}
        for op in operations:
            table = self.attached_to(op)
            if table is not None:
                self.attached.setdefault(table, []).append(op)
        self.live: set[int] = set()
        self.live_locals: set[LocalRef] = set()
        self.pending: list[ir.Operation[ir.Lowered]] = []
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
            if isinstance(op, ir.Allocate):
                for attached in self.attached.get(op.result, ()):
                    self.reached(attached)
            if isinstance(op, ir.Load) and _plain(op.binding) and op.binding not in self.live_locals:
                self.live_locals.add(op.binding)
                for store in self.stores.get(op.binding, ()):
                    self.reached(store)
        dropped = [op for op in operations if id(op) not in self.live]
        self.dropped = sum(not isinstance(op, (ir.Constant, ir.Load, ir.Store)) for op in dropped)
        self.tables = sum(isinstance(op, ir.Allocate) for op in dropped)

    def reached(self, op: ir.Operation[ir.Lowered]) -> None:
        if id(op) not in self.live:
            self.live.add(id(op))
            self.pending.append(op)

    def used(self, value: ir.Value) -> None:
        op = self.definitions.get(value)
        if op is not None:
            self.reached(op)

    def table(self, value: ir.Value, seen: frozenset[ir.Value] = frozenset()) -> Optional[ir.Value]:
        """The table built here that the value always is, through aliases, setmetatable and the locals holding it."""
        if value in seen:
            return None
        op = self.definitions.get(value)
        match op:
            case ir.Allocate(result):
                return result
            case ir.Alias(_, aliased) | ir.SetMetatable(_, aliased, _):
                return self.table(aliased, seen | {value})
            case ir.Load(_, LocalRef() as binding) if binding in self.held:
                return self.held[binding]
        return None

    def hold(self) -> None:
        """Finds the plain locals every store gives one table built here, or nil, by that table."""
        held = self.held
        changed = True
        while changed:
            changed = False
            for binding, stores in self.stores.items():
                if binding in held:
                    continue
                tables = {self.table(store.value) for store in stores if self.constants.get(store.value, ...) is not None}
                if len(tables) == 1 and (table := next(iter(tables))) is not None:
                    held[binding] = table
                    changed = True

    def attached_to(self, op: ir.Operation[ir.Lowered]) -> Optional[ir.Value]:
        """The table op only stores into, where it can't fail and nothing but the table sees what it does."""
        match op:
            case ir.StoreIndex(owner, key, _, mode):
                table = self.table(owner)
                if table is None or not self.only(owner, table) or Primitive.NIL in self.quiet.values(key):
                    return None
                named = self.constants.get(key)
                writing = self.quiet.tables.indexing(Shapes(frozenset({self.site(table)})), mode,
                                                     named if isinstance(named, bytes) else None, Access.WRITE)
                if writing.invokes or writing.redirected.unknown or writing.redirected.sites:
                    return None
                return table
            case ir.SetMetatable(_, owner, metatable):
                table = self.table(owner)
                if table is None or not self.only(owner, table):
                    return None
                metatables = self.quiet.values(metatable)
                if not metatables or not all(isinstance(value, Table) or value == Primitive.NIL for value in metatables):
                    return None
                # pico-8 refuses to replace a protected metatable; it never runs a __gc, so the one a table is given
                # is only a field
                if id(op) in self.first:
                    return table
                if self.quiet.flow.protected(self.site(table)):
                    return None
                return table
        return None

    def site(self, table: ir.Value) -> int:
        allocate = self.definitions[table]
        assert isinstance(allocate, ir.Allocate)
        return allocate.source.expression

    def only(self, owner: ir.Value, table: ir.Value) -> bool:
        # a local holding the table can still be nil where it is read
        return self.quiet.values(owner) == frozenset({Table(self.site(table))})

    def removable(self, op: ir.Operation[ir.Lowered]) -> bool:
        match op:
            case ir.Allocate():
                return True
            case ir.Store(binding):
                return _plain(binding)
            case ir.StoreIndex() | ir.SetMetatable() if self.attached_to(op) is not None:
                return True
        return bool(ir.results(op)) and self.quiet(op, self.constants)
