"""The fields a table has from the moment anything but the code that built it can see it.

A table is fresh from its constructor until it escapes: until its value is used other than to store into it or to
be held in a plain local and loaded back. Nothing else can reach a fresh table, so a key stored on every path from
the constructor to where the table escapes is there whenever any read finds the table, whether the constructor
itself stored it or a statement after it did (`local o={} o.x=1 o.y=2 add(objects,o)`). A constructor running again
while its last table is still fresh lets that one escape too, as a local may still hold it.

A global, a captured local or a closure holding the table lets other code reach it, but only code that runs: until
something runs code of the cart's (a call, an operator or an index that a metamethod can take, a loop's iterator) or
the function returns, the class style `vec={} vec.__index=vec function vec.__add(a,b) ... end` is still building it.
"""
from dataclasses import dataclass, replace
from typing import Callable, Iterable, Optional

from . import ir
from .resolve import GlobalRef, LocalRef, Var


@dataclass(frozen=True)
class _Fresh:
    # the keys stored on every path so far, the plain locals holding the table, the values that are it, and whether
    # every path so far gave it a metatable
    keys: frozenset[bytes]
    holders: frozenset[Var]
    values: frozenset[ir.Value]
    metatable: bool = False
    # the globals and captured locals holding it on every path, whose loads give it back
    shared: frozenset[GlobalRef | LocalRef] = frozenset()
    # whether code that runs later could find it: a path stored it in a global or a captured local, or a closure
    # captured it
    exposed: bool = False

    def but(self, **changes) -> "_Fresh":
        return replace(self, **changes)


# what can't run any of the cart's code, so an exposed table stays fresh across it
_INERT = (ir.Line, ir.Constant, ir.Load, ir.Store, ir.Closure, ir.Alias, ir.Phi, ir.Allocate, ir.Variadic, ir.Pick,
          ir.ReadMemory)


# the table has escaped, or isn't built yet: either way nothing more is learnt about it on this path
_ESCAPED = None

_State = Optional[_Fresh]


def _transfer(state: _State, block: ir.Block, allocation: ir.Allocate, position: Optional[int], constants: dict,
              uses: dict[int, tuple[ir.Value, ...]], escape: Callable[[_Fresh], None]) -> _State:
    """`position` is where the constructor is in the block, if it's there."""
    operations = block.operations
    at = 0
    while at < len(operations):
        if state is _ESCAPED:
            # nothing more is learnt on this path until the constructor builds the table again, and a block holds
            # one at most: going through every operation would take time growing with the square of a block
            # building many tables
            if position is None or at > position:
                return _ESCAPED
            at = position
        op = operations[at]
        at += 1
        if op is allocation:
            if state is not _ESCAPED:
                escape(state)
            state = _Fresh(frozenset(), frozenset(), frozenset({op.result}))
            continue
        # most operations neither touch the table nor bind it, and leave it be
        if not isinstance(op, (ir.Load, ir.Store)) and state.values.isdisjoint(uses[id(op)]) \
                and (not state.exposed or isinstance(op, _INERT)):
            continue
        match op:
            case ir.StoreIndex(owner, key, value, _) if owner in state.values and key not in state.values:
                # a store by any other key leaves these be: one by a string it can't name goes where every read of a
                # field looks as well. The table stored into itself (`t.__index=t`) is seen by nothing new.
                named = constants.get(key)
                if isinstance(named, bytes):
                    state = state.but(keys=state.keys | {named})
                continue
            case ir.SetMetatable(result, owner, metatable) if owner in state.values and metatable not in state.values:
                # setmetatable gives back the table it was given
                state = state.but(values=state.values | {result}, metatable=True)
                continue
            case ir.Store(LocalRef(var), value) if not var.boxed:
                holders = state.holders | {var} if value in state.values else state.holders - {var}
                state = state.but(holders=holders)
                continue
            case ir.Store(GlobalRef() | LocalRef() as binding, value):
                if value in state.values:
                    state = state.but(shared=state.shared | {binding}, exposed=True)
                else:
                    state = state.but(shared=state.shared - {binding})
                continue
            case ir.Load(result, LocalRef(var)) if var in state.holders:
                state = state.but(values=state.values | {result})
                continue
            case ir.Load(result, GlobalRef() | LocalRef() as binding) if binding in state.shared:
                state = state.but(values=state.values | {result})
                continue
            case ir.Alias(result, value) if value in state.values:
                state = state.but(values=state.values | {result})
                continue
            case ir.Closure(_, captures, _) if any(isinstance(c, ir.CaptureValue) and c.value in state.values
                                                   for c in captures):
                state = state.but(exposed=True)
                continue
        if state.values.intersection(uses[id(op)]) or state.exposed and not isinstance(op, _INERT):
            escape(state)
            state = _ESCAPED
    if state is not _ESCAPED and (state.values.intersection(uses[id(block.end)])
                                  or state.exposed and isinstance(block.end, ir.Return)):
        escape(state)
        state = _ESCAPED
    return state


def _escapes(function: ir.Function, allocation: ir.Allocate, at: int, position: int,
             uses: dict[int, tuple[ir.Value, ...]]) -> list[_Fresh]:
    """What was done to the table the constructor at `position` in block `at` builds at each point where it can
    escape, given the values each operation and block end of the function uses by its id."""
    blocks = {block.index: block for block in function.blocks}
    predecessors: dict[int, list[int]] = {index: [] for index in blocks}
    for block in function.blocks:
        for successor in ir.successors(block.end):
            predecessors[successor].append(block.index)
    reached, pending = set(), [at]
    while pending:
        index = pending.pop()
        if index not in reached:
            reached.add(index)
            pending.extend(ir.successors(blocks[index].end))
    # a path from outside what the constructor reaches, the function's entry among them, comes without the table
    entered = {index: index == function.blocks[0].index or any(p not in reached for p in predecessors[index])
               for index in reached}
    out: dict[int, _State] = {}

    def entry(index: int) -> _State:
        if entered[index]:
            return _ESCAPED
        states = [out[p] for p in predecessors[index] if p in out]
        if not states or any(state is _ESCAPED for state in states):
            return _ESCAPED
        # a local holding the table on only some paths holds it after they meet, where it isn't followed
        if len({state.holders for state in states}) > 1:
            return _ESCAPED
        return _Fresh(frozenset.intersection(*(state.keys for state in states)), states[0].holders,
                      frozenset.intersection(*(state.values for state in states)),
                      all(state.metatable for state in states),
                      frozenset.intersection(*(state.shared for state in states)),
                      any(state.exposed for state in states))

    def ignore(_state):
        pass

    def transfer(state: _State, index: int, escape: Callable[[_Fresh], None]) -> _State:
        return _transfer(state, blocks[index], allocation, position if index == at else None, function.constants,
                         uses, escape)

    pending = [at]
    while pending:
        index = pending.pop()
        state = transfer(entry(index), index, ignore)
        if index in out and out[index] == state:
            continue
        out[index] = state
        pending.extend(ir.successors(blocks[index].end))
    found = []
    for index in out:
        state = entry(index)
        if state is _ESCAPED:
            # a path still holding a fresh table meets one where it escaped or was never built
            found.extend(out[p] for p in predecessors[index] if out.get(p) is not None)
        transfer(state, index, found.append)
    return found


@dataclass(frozen=True)
class Construction:
    # each constructor site's constant string keys that every table it builds holds once anything else can see it;
    # constructors sharing a site have only the keys all of them set
    fields: dict[int, set[bytes]]
    # the constructor sites whose every table has a metatable by the time anything else can see it, so reading its
    # metatable never finds none unless one set later is nil
    metatabled: set[int]


def construction(functions: Iterable[ir.Function]) -> Construction:
    found: dict[int, set[bytes]] = {}
    given: dict[int, bool] = {}
    for function in functions:
        uses = {id(item): ir.operands(item) for block in function.blocks
                for item in (*block.operations, block.end)}
        for block in function.blocks:
            for position, op in enumerate(block.operations):
                if not isinstance(op, ir.Allocate):
                    continue
                escapes = _escapes(function, op, block.index, position, uses)
                site = op.source.expression
                given[site] = given.get(site, True) and all(state.metatable for state in escapes)
                if not escapes:
                    continue
                keys = set(frozenset.intersection(*(state.keys for state in escapes)))
                found[site] = found[site] & keys if site in found else keys
    return Construction(found, {site for site, every in given.items() if every})
