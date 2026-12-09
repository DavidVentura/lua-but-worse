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
from typing import Callable, Final, Iterable, Mapping, Optional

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
    # whether some path so far gave it a metatable
    metatabled: bool = False


# what can't run any of the cart's code, so an exposed table stays fresh across it
_INERT = (ir.Line, ir.Constant, ir.Load, ir.Store, ir.Closure, ir.Alias, ir.Phi, ir.Allocate, ir.Variadic, ir.Pick,
          ir.ReadMemory)


# the table has escaped, or isn't built yet: either way nothing more is learnt about it on this path
_ESCAPED: Final = None

_State = Optional[_Fresh]


# by call, the positions among its arguments whose tables every function it can call gives a metatable
Given = Callable[[ir.Call[ir.Stage]], frozenset[int]]


def _nothing_given(_call: ir.Call[ir.Stage]) -> frozenset[int]:
    return frozenset()


def _given_by(op: ir.Call[ir.Stage], state: _Fresh, given: Given[ir.Stage]) -> bool:
    """Whether the table escapes into a call that gives it a metatable before anything else can see it: passed
    only where every callee gives the table there one, and held nowhere code could find it first."""
    if state.exposed or isinstance(op.target, ir.Indirect) and op.target.value in state.values:
        return False
    if op.arguments.tail is not None and op.arguments.tail in state.values:
        return False
    passed = {i for i, argument in enumerate(op.arguments.prefix) if argument in state.values}
    return bool(passed) and passed <= given(op)


def _transfer(state: _State, block: ir.Block[ir.Stage], allocation: Optional[ir.Allocate[ir.Stage]], position: Optional[int],
              constants: Mapping[ir.Value, ir.ConstantValue], uses: dict[int, tuple[ir.Value, ...]], escape: Callable[[_Fresh], None],
              given: Given[ir.Stage] = _nothing_given,
              first: Callable[[ir.SetMetatable[ir.Stage]], None] = lambda _op: None) -> _State:
    """`position` is where the constructor is in the block, if it's there; first is told of each setmetatable that
    gives the table its first metatable on every path."""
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
        if allocation is not None and op is allocation:
            if state is not _ESCAPED:
                escape(state)
            # a folded table is built with its keys
            keys = frozenset(key for key, _ in allocation.contents.hash if isinstance(key, bytes)) \
                if isinstance(allocation, ir.FoldedAllocate) else frozenset()
            state = _Fresh(keys, frozenset(), frozenset({allocation.result}))
            continue
        assert state is not _ESCAPED, "a path without the table goes on only from its constructor"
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
                    state = replace(state, keys=state.keys | {named})
                continue
            case ir.SetMetatable(result, owner, metatable) if owner in state.values and metatable not in state.values:
                if not state.metatabled:
                    first(op)
                # setmetatable gives back the table it was given
                state = replace(state, values=state.values | {result}, metatable=True, metatabled=True)
                continue
            case ir.Store(LocalRef(var), value) if not var.boxed:
                holders = state.holders | {var} if value in state.values else state.holders - {var}
                state = replace(state, holders=holders)
                continue
            case ir.Store(GlobalRef() | LocalRef() as binding, value):
                if value in state.values:
                    state = replace(state, shared=state.shared | {binding}, exposed=True)
                else:
                    state = replace(state, shared=state.shared - {binding})
                continue
            case ir.Load(result, LocalRef(var)) if var in state.holders:
                state = replace(state, values=state.values | {result})
                continue
            case ir.Load(result, GlobalRef() | LocalRef() as binding) if binding in state.shared:
                state = replace(state, values=state.values | {result})
                continue
            case ir.Alias(result, value) if value in state.values:
                state = replace(state, values=state.values | {result})
                continue
            case ir.Closure(_, captures, _) if any(isinstance(c, ir.CaptureValue) and c.value in state.values
                                                   for c in captures):
                state = replace(state, exposed=True)
                continue
            case ir.Call() if _given_by(op, state, given):
                escape(replace(state, metatable=True))
                state = _ESCAPED
                continue
        if state.values.intersection(uses[id(op)]) or state.exposed and not isinstance(op, _INERT):
            escape(state)
            state = _ESCAPED
    if state is not _ESCAPED and (state.values.intersection(uses[id(block.end)])
                                  or state.exposed and isinstance(block.end, ir.Return)):
        escape(state)
        state = _ESCAPED
    return state


def _met(states: list[_Fresh]) -> _Fresh:
    """Where paths that each still hold the table in the same locals meet."""
    return _Fresh(frozenset.intersection(*(state.keys for state in states)), states[0].holders,
                  frozenset.intersection(*(state.values for state in states)),
                  all(state.metatable for state in states),
                  frozenset.intersection(*(state.shared for state in states)),
                  any(state.exposed for state in states), any(state.metatabled for state in states))


def _escapes(function: ir.Function[ir.Stage], allocation: ir.Allocate[ir.Stage], at: int, position: int,
             uses: dict[int, tuple[ir.Value, ...]], given: Given[ir.Stage] = _nothing_given,
             first: Callable[[ir.SetMetatable[ir.Stage]], None] = lambda _op: None) -> list[_Fresh]:
    """What was done to the table the constructor at `position` in block `at` builds at each point where it can
    escape, given the values each operation and block end of the function uses by its id; first is told of each
    setmetatable giving it its first metatable."""
    blocks = {block.index: block for block in function.blocks}
    predecessors: dict[int, list[int]] = {index: [] for index in blocks}
    for block in function.blocks:
        for successor in ir.successors(block.end):
            predecessors[successor].append(block.index)
    reached: set[int] = set()
    pending = [at]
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
        fresh = [state for state in states if state is not _ESCAPED]
        if not states or len(fresh) != len(states):
            return _ESCAPED
        # a local holding the table on only some paths holds it after they meet, where it isn't followed
        if len({state.holders for state in fresh}) > 1:
            return _ESCAPED
        return _met(fresh)

    def ignore(_state: _Fresh) -> None:
        pass

    def transfer(state: _State, index: int, escape: Callable[[_Fresh], None],
                 told: Callable[[ir.SetMetatable[ir.Stage]], None] = lambda _op: None) -> _State:
        return _transfer(state, blocks[index], allocation, position if index == at else None, function.constants,
                         uses, escape, given, told)

    pending = [at]
    while pending:
        index = pending.pop()
        state = transfer(entry(index), index, ignore)
        if index in out and out[index] == state:
            continue
        out[index] = state
        pending.extend(ir.successors(blocks[index].end))
    found: list[_Fresh] = []
    for index in out:
        state = entry(index)
        if state is _ESCAPED:
            # a path still holding a fresh table meets one where it escaped or was never built
            found.extend(held for p in predecessors[index] if (held := out.get(p)) is not None)
        transfer(state, index, found.append, first)
    return found


def _gives_metatable(function: ir.Function[ir.Stage], parameter: LocalRef, uses: dict[int, tuple[ir.Value, ...]],
                     given: Given[ir.Stage]) -> bool:
    """Whether the function gives the table passed as this parameter a metatable before anything else can see it,
    on every path: wherever the table escapes, and by the time it returns. The table is fresh as it comes in, as the
    callers only count a call that gets it so."""
    if parameter.var.boxed:
        return False
    blocks = {block.index: block for block in function.blocks}
    predecessors: dict[int, list[int]] = {index: [] for index in blocks}
    for block in function.blocks:
        for successor in ir.successors(block.end):
            predecessors[successor].append(block.index)
    first = function.blocks[0].index
    if predecessors[first]:
        return False
    arriving = _Fresh(frozenset(), frozenset({parameter.var}), frozenset())
    out: dict[int, _State] = {}

    def entry(index: int) -> _State:
        if index == first:
            return arriving
        states = [out[p] for p in predecessors[index] if p in out]
        fresh = [state for state in states if state is not _ESCAPED]
        if not states or len(fresh) != len(states):
            return _ESCAPED
        # a local holding the table on only some paths holds it after they meet, where it isn't followed
        if len({state.holders for state in fresh}) > 1:
            return _ESCAPED
        return _met(fresh)

    def transfer(state: _State, index: int, escape: Callable[[_Fresh], None]) -> _State:
        return _transfer(state, blocks[index], None, None, function.constants, uses, escape, given)

    pending = [first]
    while pending:
        index = pending.pop()
        state = transfer(entry(index), index, lambda _state: None)
        if index in out and out[index] == state:
            continue
        out[index] = state
        pending.extend(ir.successors(blocks[index].end))
    found: list[_Fresh] = []
    for index in out:
        state = entry(index)
        if state is _ESCAPED and index != first:
            # a path still holding the table meets one where it escaped
            found.extend(held for p in predecessors[index] if (held := out.get(p)) is not None)
        left = transfer(state, index, found.append)
        if left is not _ESCAPED and isinstance(blocks[index].end, ir.Return):
            found.append(left)
    return all(state.metatable for state in found)


def metatable_givers(functions: dict[int, ir.Function[ir.Stage]],
                     callees: Callable[[int, ir.Call[ir.Stage]], Optional[frozenset[int]]]) -> dict[int, frozenset[int]]:
    """By function, the positions of the parameters whose tables it gives a metatable before anything else can see
    them (`function new(o) return setmetatable(o, mt) end`). callees gives the functions a call can reach, None
    when it can reach what isn't one of them. A function proven so only proves more of its callers, so these grow
    from none until no function gains a parameter."""
    uses = {fid: {id(item): ir.operands(item) for block in function.blocks for item in block.operations + (block.end,)}
            for fid, function in functions.items()}
    found: dict[int, frozenset[int]] = {fid: frozenset() for fid in functions}

    def given_in(fid: int) -> Given[ir.Stage]:
        def given(call: ir.Call[ir.Stage]) -> frozenset[int]:
            reached = callees(fid, call)
            if not reached:
                return frozenset()
            return frozenset.intersection(*(found.get(callee, frozenset()) for callee in reached))
        return given

    changed = True
    while changed:
        changed = False
        for fid, function in functions.items():
            gives = frozenset(i for i, parameter in enumerate(function.params)
                              if i not in found[fid] and _gives_metatable(function, parameter, uses[fid], given_in(fid)))
            if gives:
                found[fid] |= gives
                changed = True
    return found


def first_metatables(function: ir.Function[ir.Stage]) -> frozenset[int]:
    """The setmetatable calls, by id, that give a table its first metatable while nothing but the code that built it
    can see it, so it has none to release and nothing else can have given it one."""
    if not any(isinstance(op, ir.SetMetatable) for block in function.blocks for op in block.operations):
        return frozenset()
    uses = {id(item): ir.operands(item) for block in function.blocks for item in block.operations + (block.end,)}
    found: set[int] = set()
    for block in function.blocks:
        for position, op in enumerate(block.operations):
            if isinstance(op, ir.Allocate):
                _escapes(function, op, block.index, position, uses, first=lambda told: found.add(id(told)))
    return frozenset(found)


@dataclass(frozen=True)
class Construction:
    # each constructor site's constant string keys that every table it builds holds once anything else can see it;
    # constructors sharing a site have only the keys all of them set
    fields: dict[int, set[bytes]]
    # the constructor sites whose every table has a metatable by the time anything else can see it, so reading its
    # metatable never finds none unless one set later is nil
    metatabled: set[int]


def construction(functions: Iterable[ir.Function[ir.Stage]],
                 givers: Callable[[ir.Function[ir.Stage]], Given[ir.Stage]] = lambda _: _nothing_given
                 ) -> Construction:
    """givers gives, for a function, what its calls give a metatable (metatable_givers)."""
    found: dict[int, set[bytes]] = {}
    given: dict[int, bool] = {}
    for function in functions:
        uses = {id(item): ir.operands(item) for block in function.blocks
                for item in block.operations + (block.end,)}
        gives = givers(function)
        for block in function.blocks:
            for position, op in enumerate(block.operations):
                if not isinstance(op, ir.Allocate):
                    continue
                escapes = _escapes(function, op, block.index, position, uses, gives)
                site = op.source.expression
                given[site] = given.get(site, True) and all(state.metatable for state in escapes)
                if not escapes:
                    continue
                keys = set(frozenset.intersection(*(state.keys for state in escapes)))
                found[site] = found[site] & keys if site in found else keys
    return Construction(found, {site for site, every in given.items() if every})
