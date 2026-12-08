"""The tables a loop grows by the same count every step, which get room for all of it once before the loop.

A table filled by `add(t,v)` or `t[#t+1]=v` in a loop, or by `t[i]=v` for i counting from 1, grows by doubling its
array, copying it each time. When every step of the loop adds the same count of elements, all of them non-nil, to
a table every step reaches through one variable the loop leaves alone, the loop's domain (loops.py) tells how many
it adds in all before the first step: a numeric for's count of steps, worked out from its start, stop and step as
the loop starts, or the length of the table all() or ipairs walks, which its body leaves alone. A loop that can end
early, by a break or a return, or adds only on some paths, is left to grow as it goes: what it would add is only a
most, and the console's memory is too scarce to hold room a filtering loop may never fill. Doubling already keeps
what such a loop wastes below what it keeps.

Room is all reserving gives, so a reserve never changes what the cart does: a loop that stops at an error or runs
fewer steps leaves the table with room it doesn't use, and nothing else.
"""
from dataclasses import dataclass
from enum import Enum, auto
from typing import Mapping, Optional, TypeGuard

from . import ir
from .effect_facts import Effects
from .flow_facts import FunctionFacts, OperationKey, operation_key
from .lattice import NIL, STR, TAB, only
from .loops import Domain, domains
from .resolve import Binding, GlobalRef, LocalRef, UpvalueRef
from .table_writes import NUMBER_KEYS, OperationEffect, TableWrites, Writes

_ONE = 1 << 16
_Definitions = Mapping[ir.Value, ir.Operation[ir.Lowered]]
_Stores = Mapping[Binding | ir.Cell, list[ir.Value]]


class Growth(Enum):
    # add(t,v) and t[#t+1]=v: each step's elements go after the table's last
    APPEND = auto()
    # t[i]=v with i the loop's key, counting from 1: the table ends with an element at every key the loop visits
    KEYED = auto()


@dataclass(frozen=True)
class Presize:
    # the variable every step finds the table in
    binding: LocalRef | UpvalueRef | GlobalRef
    growth: Growth
    # the elements each step appends; a keyed loop's steps add one each
    per_step: int


@dataclass(frozen=True)
class _Write:
    binding: Binding
    growth: Growth
    op: ir.Operation[ir.Lowered]


def presized_loops(function: ir.Function[ir.Lowered], facts: FunctionFacts, writes: TableWrites,
                   operations: Mapping[OperationKey, OperationEffect]) -> dict[ir.Value, tuple[Presize, ...]]:
    """The tables each loop of the function grows, by the loop's state value; `operations` holds what each operation
    of the function may do, its callees' effects included."""
    definitions = {result: op for block in function.blocks for op in block.operations for result in ir.results(op)}
    stores: dict[Binding | ir.Cell, list[ir.Value]] = {}
    for block in function.blocks:
        for op in block.operations:
            if isinstance(op, ir.Store):
                stores.setdefault(op.binding, []).append(op.value)
    found: dict[ir.Value, tuple[Presize, ...]] = {}
    every = domains(function)
    for domain in every:
        enclosing = tuple(other for other in every if any(block is domain.header for block in other.body))
        presized = _presized(domain, enclosing, function, facts, writes, operations, definitions, stores)
        if presized:
            found[domain.step.state] = presized
    return found


def _presized(domain: Domain[ir.Lowered], enclosing: tuple[Domain[ir.Lowered], ...],
              function: ir.Function[ir.Lowered], facts: FunctionFacts,
              writes: TableWrites, operations: Mapping[OperationKey, OperationEffect], definitions: _Definitions,
              stores: _Stores) -> tuple[Presize, ...]:
    if domain.visit == ir.Visit.ENTRIES or not domain.body or domain.exit is None:
        return ()
    body = {block.index: block for block in domain.body}
    # a step that can leave the loop other than through the header makes the count only a most
    for block in domain.body:
        if isinstance(block.end, ir.Return):
            return ()
        if any(s != domain.header.index and s not in body for s in ir.successors(block.end)):
            return ()
    candidates = [write for block in domain.body for op in block.operations
                  if (write := _growing(op, domain, function, facts, definitions, stores)) is not None]
    if not candidates:
        return ()
    effects = Effects.joined(operations[operation_key(op)].effects for block in domain.body for op in block.operations)
    counted = {id(write.op) for write in candidates}
    others = Writes.joined(operations[operation_key(op)].writes for block in domain.body for op in block.operations
                           if id(op) not in counted)
    if domain.source is not None:
        # all() and ipairs run as many steps as the walked table has elements if the body removes none; the writes
        # counted only add elements, so even where one grows the walked table the loop runs no fewer steps
        walked = writes.sites(function.index, domain.source)
        # all() walks a string by its characters, which no write can change
        if not walked and not (domain.visit == ir.Visit.ELEMENTS and facts.values.get(domain.source, NIL) & STR):
            return ()
        if others.affects(walked, NUMBER_KEYS):
            return ()
    found: list[Presize] = []
    for binding in dict.fromkeys(write.binding for write in candidates):
        mine = [write for write in candidates if write.binding == binding]
        growth = mine[0].growth
        if any(write.growth != growth for write in mine) or not _invariant(binding, body, effects):
            continue
        # a table an enclosing loop keeps growing across this one's runs already doubles past what one run adds,
        # and reserving at every run would mostly find the room there
        if any(not _stored(binding, outer) for outer in enclosing):
            continue
        sites = writes.sites(function.index, _owner(mine[0].op))
        # anything else in the body changing the table's elements leaves its length unknown
        if not sites or others.affects(sites, NUMBER_KEYS):
            continue
        per_step = _per_step(domain, body, {id(write.op) for write in mine})
        if per_step is None:
            continue
        low, high = per_step
        if growth == Growth.APPEND and low == high and low > 0:
            found.append(Presize(binding, growth, low))
        elif growth == Growth.KEYED and low > 0:
            found.append(Presize(binding, growth, 1))
    return tuple(found)


def _owner(op: ir.Operation[ir.Lowered]) -> ir.Value:
    match op:
        case ir.Append(owner, _, _, _) | ir.StoreIndex(owner, _, _, _):
            return owner
    raise AssertionError(op)


def _growing(op: ir.Operation[ir.Lowered], domain: Domain[ir.Lowered], function: ir.Function[ir.Lowered], facts: FunctionFacts,
             definitions: _Definitions, stores: _Stores) -> Optional[_Write]:
    """The table an operation grows by one element, if it's add(t,v), t[#t+1]=v or t[i]=v with i the loop's key
    from 1, with v never nil, on a table only (or nil, which add leaves alone)."""
    match op:
        # a call's results end add's arguments in `add(t,f())`, whose second, the position, is nil if f gives one
        case ir.Append(owner, value, position, _) if position is None or facts.values.get(position) == NIL:
            growth = Growth.APPEND
        case ir.StoreIndex(owner, key, value, _) if not facts.operation_facts[operation_key(op)].invokes:
            if _is_length_plus_one(key, owner, facts, definitions):
                growth = Growth.APPEND
            elif _is_key(key, domain, function, definitions, stores):
                growth = Growth.KEYED
            else:
                return None
        case _:
            return None
    binding = _binding(owner, definitions)
    held = facts.values.get(owner, NIL)
    if binding is None or not held & TAB or not only(held, TAB | NIL) or facts.values.get(value, NIL) & NIL:
        return None
    return _Write(binding, growth, op)


def _binding(value: ir.Value, definitions: _Definitions) -> Optional[Binding]:
    op = definitions.get(value)
    if not isinstance(op, ir.Load) or isinstance(op.binding, ir.Cell):
        return None
    if isinstance(op.binding, GlobalRef) and op.binding.name == "_ENV":
        return None
    return op.binding


def _is_length_plus_one(key: ir.Value, owner: ir.Value, facts: FunctionFacts, definitions: _Definitions) -> bool:
    op = definitions.get(key)
    if not isinstance(op, ir.Compute) or op.operator != ir.Operator.ADD:
        return False
    for length, one in (op.inputs, op.inputs[::-1]):
        measured = definitions.get(length)
        if facts.constants.get(one) != _ONE or not isinstance(measured, ir.Compute):
            continue
        if measured.operator != ir.Operator.LENGTH or facts.operation_facts[operation_key(measured)].invokes:
            continue
        table = measured.inputs[0]
        measured_in = _binding(table, definitions)
        if table == owner or measured_in is not None and measured_in == _binding(owner, definitions):
            return True
    return False


def _is_key(key: ir.Value, domain: Domain[ir.Lowered], function: ir.Function[ir.Lowered], definitions: _Definitions,
            stores: _Stores) -> bool:
    """Whether the key is the loop's own, in a domain that visits 1, 2, ... up to its count."""
    if domain.key is None:
        return False
    op = definitions.get(key)
    if not isinstance(op, ir.Load) or not isinstance(op.binding, LocalRef):
        return False
    var = op.binding.var
    if var.captured or var.reassigned or stores.get(op.binding) != [domain.key]:
        return False
    match domain.visit:
        case ir.Visit.SEQUENCE:
            return True
        case ir.Visit.COUNT:
            assert domain.count is not None
            constants = function.constants
            return constants.get(domain.count.start) == _ONE and constants.get(domain.count.step) == _ONE
    return False


def _stored(binding: Binding, domain: Domain[ir.Lowered]) -> bool:
    return any(isinstance(op, ir.Store) and op.binding == binding for block in domain.body for op in block.operations)


def _invariant(binding: Binding, body: dict[int, ir.Block[ir.Lowered]],
               effects: Effects) -> TypeGuard[LocalRef | UpvalueRef | GlobalRef]:
    """Whether every step finds the same table in the variable: nothing in the loop assigns it."""
    if any(isinstance(op, ir.Store) and op.binding == binding for block in body.values() for op in block.operations):
        return False
    match binding:
        case LocalRef(var) if not var.boxed:
            return True
        case LocalRef(var) | UpvalueRef(var):
            return var not in effects.captured_writes and not effects.invalidates_all_bindings
        case GlobalRef():
            return binding not in effects.global_writes and not effects.invalidates_all_bindings
    return False


def _per_step(domain: Domain[ir.Lowered], body: dict[int, ir.Block[ir.Lowered]], counted: set[int]) -> Optional[tuple[int, int]]:
    """The fewest and most of the counted writes a step makes, over every path from the body's start back to the
    header; nothing when one is in a loop of its own within the body, whose own domain counts it instead."""
    own = {index: sum(id(op) in counted for op in block.operations) for index, block in body.items()}

    def cycles(index: int) -> bool:
        seen, pending = set(), [s for s in ir.successors(body[index].end) if s in body]
        while pending:
            at = pending.pop()
            if at == index:
                return True
            if at in seen:
                continue
            seen.add(at)
            pending += [s for s in ir.successors(body[at].end) if s in body]
        return False

    if any(own[index] and cycles(index) for index in body):
        return None
    # the writes lie on no cycle, so a path's count is the same however often it goes round one: relaxing every
    # block as many times as there are blocks settles both ends
    low: dict[int, int] = {}
    high: dict[int, int] = {}
    for _ in range(len(body) + 1):
        for index, block in body.items():
            ends = []
            for s in ir.successors(block.end):
                if s == domain.header.index:
                    ends.append((0, 0))
                elif s in low:
                    ends.append((low[s], high[s]))
            # a block ending in an error goes nowhere, and adds nothing to what a finished step did
            if ends:
                low[index] = own[index] + min(e[0] for e in ends)
                high[index] = own[index] + max(e[1] for e in ends)
    entry = domain.body[0].index
    if entry not in low:
        return None
    return low[entry], high[entry]

