"""Which of a table's fields code may find missing, and whether it may find the table without a metatable.

A table is fresh from its constructor until it escapes: until its value is used other than to store into it, to read
from it while nothing can take the read elsewhere, to pass it to a cart function the solve follows, or to be held in a
plain local and loaded back. Nothing else can reach a fresh table, so a key stored on every path from the constructor
to a read is there for that read, and one stored on every path to where the table escapes is there whenever anything
else finds the table, whether the constructor itself stored it or a statement after it did
(`local o={} o.x=1 o.y=2 add(objects,o)`). A constructor running again while its last table is still fresh lets that
one escape too, as a local may still hold it. A function the table is passed to reads, stores and lets it escape as
its code does with the parameter (Passed), so `local o={} init(o) add(objects,o)` finds what init stored there.

A global, a captured local or a closure holding the table lets other code reach it, but only code that runs: until
something runs code of the cart's (a call, an operator or an index that a metamethod can take, a loop's iterator) or
the function returns, the class style `vec={} vec.__index=vec function vec.__add(a,b) ... end` is still building it.

These are may facts of the solve (Absence): nothing is missing until the solve reaches a read that can find it so, or
an escape before it is stored. The solve's paths are the edges and operations it ran, and its calls reach the
functions it found, so code it never runs lets nothing escape.
"""
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import TYPE_CHECKING, AbstractSet, Callable, Final, Generic, Iterable, Mapping, Optional, TypeVar

from . import ir
from .resolve import GlobalRef, LocalRef, Var

if TYPE_CHECKING:
    from .nodes import NodeId
    from .valueflow import _Solver


class Every(Enum):
    """Every name, as kept by a table that nothing but the code building it ever sees."""
    NAME = "every name"


Kept = frozenset[bytes] | Every


def _meet(one: Kept, other: Kept) -> Kept:
    if one is Every.NAME:
        return other
    if other is Every.NAME:
        return one
    return one & other


def _kept_within(one: Kept, other: Kept) -> bool:
    """Whether one keeps every name other does, so finds no more missing."""
    if one is Every.NAME:
        return True
    return other is not Every.NAME and other <= one


@dataclass(frozen=True)
class Observed:
    """What code can find missing of a table: the names it reads where some path to the read stored none, the names
    stored on every path to where anything else could see it, and whether anything could look at it where some path
    gave it no metatable."""
    read: frozenset[bytes] = frozenset()
    kept: Kept = Every.NAME
    unmetatabled: bool = False

    def __post_init__(self) -> None:
        # a name read missing is missing however it was found so: with fewer names kept, what is missing has one
        # form, so that a solve that runs more and finds a name missing another way finds no less
        if self.kept is not Every.NAME and self.read:
            object.__setattr__(self, "kept", self.kept - self.read)
            object.__setattr__(self, "read", frozenset())

    def absent(self, name: bytes) -> bool:
        return name in self.read or self.kept is not Every.NAME and name not in self.kept

    def join(self, other: "Observed") -> "Observed":
        return Observed(self.read | other.read, _meet(self.kept, other.kept), self.unmetatabled or other.unmetatabled)

    def within(self, other: "Observed") -> bool:
        """Whether other finds missing all this does."""
        if self.unmetatabled and not other.unmetatabled:
            return False
        if other.kept is Every.NAME:
            return self.kept is Every.NAME and self.read <= other.read
        return _kept_within(self.kept, other.kept) and not self.read & other.kept


# a table nothing tells of: a builtin's, or the globals, which can lack any name and any metatable
MISSING_ALL: Final = Observed(frozenset(), frozenset(), True)


@dataclass(frozen=True)
class Returned:
    """A table passed to a function as the function hands it back to its caller: the keys stored on every path that
    returns, whether each of them gave it a metatable, and whether some did."""
    stored: frozenset[bytes]
    metatable: bool
    metatabled: bool

    def within(self, other: "Returned") -> bool:
        """Whether other is as much or more of what callers can find: fewer keys, fewer metatables."""
        return other.stored <= self.stored and (self.metatable or not other.metatable) \
            and (other.metatabled or not self.metatabled)


# a path that lost the table where it isn't followed: it can come back with any metatable, or none
LOST: Final = Returned(frozenset(), False, True)


@dataclass(frozen=True)
class Passed:
    """What a function does to a fresh table passed as one of its parameters, which comes in with no keys and no
    metatable: what its code can find missing of it, and the table as the paths that return hand it back (None
    while none does)."""
    observed: "Observed"
    returned: Optional[Returned]

    def within(self, other: "Passed") -> bool:
        if not self.observed.within(other.observed):
            return False
        if self.returned is None:
            return True
        return other.returned is not None and self.returned.within(other.returned)


# a function the solve hasn't found returning
NOTHING_PASSED: Final = Passed(Observed(), None)
# a function whose parameter lets anything else see the table at once
ESCAPING: Final = Passed(MISSING_ALL, LOST)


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
    # whether some path stored it in one of its own fields, whence a read can give it back
    inside: bool = False


class _Gone(Enum):
    # the table escaped, or isn't built yet: either way nothing more is learnt about it on this path
    ESCAPED = "escaped"
    # the path goes no further: the solve never ran what comes next
    DEAD = "dead"


_State = _Fresh | _Gone


# what can't run any of the cart's code, so an exposed table stays fresh across it
_INERT = (ir.Line, ir.Constant, ir.Load, ir.Store, ir.Closure, ir.Alias, ir.Phi, ir.Allocate, ir.Variadic, ir.Pick,
          ir.ReadMemory)


@dataclass(frozen=True)
class Ran:
    """What of a function's code the solve ran, in any of its contexts: operations by id, blocks whose end it reached,
    and edges it took."""
    operations: AbstractSet[int]
    ended: AbstractSet[int]
    edges: AbstractSet[tuple[int, int]]


Finding = TypeVar("Finding", Observed, Passed)


@dataclass(frozen=True)
class _Walked(Generic[Finding]):
    """What a walk found, with all it looked at: the blocks it reached, whose operations, ends, edges and callees
    the solve can add to, and the summaries of the parameters it passed the table to."""
    found: Finding
    blocks: frozenset[int]
    passed: frozenset[tuple[int, int]]


# the cart functions a call reaches, None when it can reach anything else
Callees = Callable[[ir.Call[ir.Stage]], Optional[frozenset[int]]]
# what a function does to a table passed as the parameter at an index
Passing = Callable[[int, int], Passed]


class Following(Enum):
    """What a walk does with the table past where it escapes."""
    # an allocation's walk for whether anything else may see its table: a path where it escaped makes it one that may
    # have been seen where it meets the others
    STOPS = "stops"
    # an allocation's walk for what code finds missing: what anything finds of the table after it escapes is what the
    # escape lets it find, so a path where it escaped tells nothing more, even where it meets one where the table is
    # still fresh, and the walk follows only the paths where it is
    DROPS = "drops"
    # a parameter's walk: the caller goes on with the table, as the function hands it back
    ON = "on"


class _Observer:
    """What code finds missing of one table as the paths go."""

    def __init__(self, following: Following) -> None:
        self.following = following
        self.read: set[bytes] = set()
        self.kept: Kept = Every.NAME
        self.unmetatabled = False
        self.returns: list[Returned] = []

    def name(self, state: _Fresh, name: bytes) -> None:
        """A read of name, which can't run code: the table has had no metatable on any path, and a name stored nil
        is as missing to the read as one never stored."""
        if name not in state.keys:
            self.read.add(name)
        self.unmetatabled = True

    def element(self, _state: _Fresh) -> None:
        """A read of a key that is no name, which may be missing."""
        self.unmetatabled = True

    def everything(self, state: _Fresh) -> None:
        """What can read any key, or let anything else read the table from now on."""
        self.kept = _meet(self.kept, state.keys)
        self.unmetatabled |= not state.metatable

    def escaped(self, state: _Fresh) -> _State:
        self.everything(state)
        return state if self.following == Following.ON else _Gone.ESCAPED

    def lost(self, state: _Fresh) -> Optional[_Fresh]:
        """The table after a call that runs code the solve doesn't follow apart with it, None where the walk drops it.
        Followed on, it is LOST: that code can store or clear any key and give it any metatable, and whatever the
        functions the call was followed into before did is within that, so the walk only grows as a call's callees
        grow into the merged call."""
        if self.following == Following.DROPS:
            return None
        self.everything(state)
        return replace(state, keys=LOST.stored, metatable=LOST.metatable, metatabled=LOST.metatabled)

    def passed(self, state: _Fresh, observed: Observed) -> None:
        """What a function the table is passed to finds missing, of a table that came in as state."""
        self.read |= observed.read - state.keys
        if observed.kept is not Every.NAME:
            self.kept = _meet(self.kept, state.keys | observed.kept)
        self.unmetatabled |= observed.unmetatabled

    def returned(self, state: _State) -> None:
        if isinstance(state, _Fresh):
            self.returns.append(Returned(state.keys, state.metatable, state.metatabled))
        elif state is _Gone.ESCAPED:
            self.returns.append(LOST)

    def observed(self) -> Observed:
        return Observed(frozenset(self.read), self.kept, self.unmetatabled)

    def handed_back(self) -> Optional[Returned]:
        if not self.returns:
            return None
        return Returned(frozenset.intersection(*(each.stored for each in self.returns)),
                        all(each.metatable for each in self.returns), any(each.metatabled for each in self.returns))


class _Unobserved(_Observer):
    """Paths still settling, whose states are not yet what the code finds."""

    def name(self, state: _Fresh, name: bytes) -> None:
        pass

    def element(self, _state: _Fresh) -> None:
        pass

    def everything(self, state: _Fresh) -> None:
        pass

    def passed(self, state: _Fresh, observed: Observed) -> None:
        pass

    def returned(self, state: _State) -> None:
        pass


def _met(states: list[_Fresh]) -> _Fresh:
    """Where paths that each still hold the table in the same locals meet."""
    return _Fresh(frozenset.intersection(*(state.keys for state in states)), states[0].holders,
                  frozenset.intersection(*(state.values for state in states)),
                  all(state.metatable for state in states),
                  frozenset.intersection(*(state.shared for state in states)),
                  any(state.exposed for state in states), any(state.metatabled for state in states),
                  any(state.inside for state in states))


@dataclass
class _Code(Generic[ir.Stage]):
    """A function's code as the walks read it, made once."""
    function: ir.Function[ir.Stage]
    blocks: dict[int, ir.Block[ir.Stage]] = field(init=False)
    uses: dict[int, tuple[ir.Value, ...]] = field(init=False)
    block_of: dict[ir.Value, int] = field(init=False)
    allocations: list[tuple[ir.Allocate[ir.Stage], int, int]] = field(init=False)

    def __post_init__(self) -> None:
        self.blocks = {block.index: block for block in self.function.blocks}
        self.uses = {id(item): ir.operands(item) for block in self.function.blocks
                     for item in block.operations + (block.end,)}
        self.block_of = {result: block.index for block in self.function.blocks for op in block.operations
                         for result in ir.results(op)}
        self.allocations = [(op, block.index, position) for block in self.function.blocks
                            for position, op in enumerate(block.operations) if isinstance(op, ir.Allocate)]


class _Walk(Generic[ir.Stage]):
    """The paths of a function along what the solve ran of it, as they hold one table."""

    def __init__(self, code: _Code[ir.Stage], ran: Ran, callees: Callees[ir.Stage], passing: Passing,
                 first: Callable[[ir.SetMetatable[ir.Stage]], None] = lambda _op: None):
        self.code: _Code[ir.Stage] = code
        self.ran = ran
        self.callees: Callees[ir.Stage] = callees
        self.passing = passing
        self.first: Callable[[ir.SetMetatable[ir.Stage]], None] = first
        self.constants = code.function.constants
        # what the walk under way looked at
        self.visited: set[int] = set()
        self.consulted: set[tuple[int, int]] = set()
        self.successors: dict[int, list[int]] = {index: [] for index in code.blocks}
        self.predecessors: dict[int, list[int]] = {index: [] for index in code.blocks}
        for block in code.function.blocks:
            for successor in dict.fromkeys(ir.successors(block.end)):
                if (block.index, successor) in ran.edges:
                    self.successors[block.index].append(successor)
                    self.predecessors[successor].append(block.index)

    def transfer(self, state: _State, index: int, allocation: Optional[ir.Allocate[ir.Stage]],
                 position: Optional[int], observer: _Observer) -> _State:
        """`position` is where the constructor is in the block, if it's there."""
        block = self.code.blocks[index]
        operations = block.operations
        uses, constants, ran = self.code.uses, self.constants, self.ran.operations
        at = 0
        while at < len(operations):
            if state is _Gone.DEAD:
                return state
            if state is _Gone.ESCAPED:
                # nothing more is learnt on this path until the constructor builds the table again, and a block holds
                # one at most: going through every operation would take time growing with the square of a block
                # building many tables
                if position is None or at > position:
                    break
                at = position
            op = operations[at]
            at += 1
            if id(op) not in ran:
                return _Gone.DEAD
            if allocation is not None and op is allocation:
                if isinstance(state, _Fresh):
                    observer.everything(state)
                # a folded table is built with its keys
                keys = frozenset(key for key, _ in allocation.contents.hash if isinstance(key, bytes)) \
                    if isinstance(allocation, ir.FoldedAllocate) else frozenset()
                state = _Fresh(keys, frozenset(), frozenset({allocation.result}))
                continue
            assert isinstance(state, _Fresh), "a path without the table goes on only from its constructor"
            # most operations neither touch the table nor bind it, and leave it be
            if not isinstance(op, (ir.Load, ir.Store)) and state.values.isdisjoint(uses[id(op)]) \
                    and (not state.exposed or isinstance(op, _INERT)):
                continue
            match op:
                case ir.StoreIndex(owner, key, value, _) if owner in state.values and key not in state.values:
                    # a store by any other key leaves these be: one by a string it can't name goes where every read
                    # of a field looks as well. The table stored into itself (`t.__index=t`) is seen by nothing new,
                    # but a read of it can give it back
                    named = constants.get(key)
                    if isinstance(named, bytes):
                        state = replace(state, keys=state.keys | {named})
                    if value in state.values:
                        state = replace(state, inside=True)
                    continue
                case ir.LoadIndex(_, owner, key, _) if owner in state.values and key not in state.values \
                        and not state.metatabled and not state.inside:
                    # with no metatable on any path, a read runs no code and gives what the table holds
                    named = constants.get(key)
                    if isinstance(named, bytes):
                        observer.name(state, named)
                    elif key in constants:
                        observer.element(state)
                    else:
                        observer.everything(state)
                    continue
                case ir.SetMetatable(result, owner, metatable) if owner in state.values and metatable not in state.values:
                    if not state.metatabled:
                        self.first(op)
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
                case ir.Call():
                    after = self.called(op, state, observer)
                    if after is not None:
                        if after is _Gone.DEAD:
                            return after
                        state = after
                        continue
            if state.values.intersection(uses[id(op)]) or state.exposed and not isinstance(op, _INERT):
                state = observer.escaped(state)
        if index not in self.ran.ended:
            return _Gone.DEAD
        end = block.end
        if isinstance(state, _Fresh) and (state.values.intersection(uses[id(end)])
                                          or state.exposed and isinstance(end, ir.Return)):
            state = observer.escaped(state)
        if isinstance(end, ir.Return):
            observer.returned(state)
        return state

    def called(self, op: ir.Call[ir.Stage], state: _Fresh, observer: _Observer) -> Optional[_State]:
        """The table after a call passing it to cart functions the solve follows, as what they do to the parameter
        it is says; None where the call lets it escape."""
        if state.exposed or state.metatabled or state.inside or isinstance(op.target, ir.Builtin):
            return None
        if isinstance(op.target, ir.Indirect) and op.target.value in state.values:
            return None
        if op.arguments.tail is not None and op.arguments.tail in state.values:
            return None
        passed = [index for index, argument in enumerate(op.arguments.prefix) if argument in state.values]
        if len(passed) != 1:
            return None
        callees = self.callees(op)
        if callees is None:
            return observer.lost(state)
        # a method is looked up in its receiver first, which runs no code with no metatable on any path
        if isinstance(op.target, ir.Method) and passed[0] == 0:
            observer.name(state, op.target.name)
        self.consulted.update((callee, passed[0]) for callee in callees)
        found = [self.passing(callee, passed[0]) for callee in sorted(callees)]
        for each in found:
            observer.passed(state, each.observed)
        returned = [each.returned for each in found if each.returned is not None]
        if not returned:
            return _Gone.DEAD
        return replace(state, keys=state.keys | frozenset.intersection(*(each.stored for each in returned)),
                       metatable=all(each.metatable for each in returned),
                       metatabled=any(each.metatabled for each in returned))

    def entry(self, index: int, out: dict[int, _State], entered: Callable[[int], Optional[_State]],
              following: Following) -> _State:
        arriving = entered(index)
        if arriving is not None:
            return arriving
        gone = (_Gone.DEAD, _Gone.ESCAPED) if following == Following.DROPS else (_Gone.DEAD,)
        states = [state for p in self.predecessors[index] if (state := out.get(p, _Gone.DEAD)) not in gone]
        if not states:
            return _Gone.DEAD
        fresh = [state for state in states if isinstance(state, _Fresh)]
        if len(fresh) != len(states):
            return _Gone.ESCAPED
        # a local holding the table on only some paths holds it after they meet, where it isn't followed
        if len({state.holders for state in fresh}) > 1:
            return _Gone.ESCAPED
        return _met(fresh)

    def paths(self, start: int, entered: Callable[[int], Optional[_State]],
              allocation: Optional[ir.Allocate[ir.Stage]], position: Optional[int], observer: _Observer) -> None:
        """Settles the paths from block start, which entered gives the state of where a path comes in, then tells
        observer what each operation finds of the table."""
        out: dict[int, _State] = {}
        ignored = _Unobserved(observer.following)

        def transfer(state: _State, index: int, told: _Observer) -> _State:
            return self.transfer(state, index, allocation, position if index == start else None, told)

        following = observer.following
        ends = (_Gone.DEAD, _Gone.ESCAPED) if following == Following.DROPS else (_Gone.DEAD,)
        pending = [start]
        while pending:
            index = pending.pop()
            state = transfer(self.entry(index, out, entered, following), index, ignored)
            if index in out and out[index] == state:
                continue
            out[index] = state
            if state not in ends:
                pending.extend(self.successors[index])
        self.visited.update(out)
        for index in sorted(out):
            state = self.entry(index, out, entered, following)
            if state is _Gone.ESCAPED:
                # a path still holding a fresh table meets one where it escaped or was never built
                for p in self.predecessors[index]:
                    held = out.get(p)
                    if isinstance(held, _Fresh):
                        observer.everything(held)
            transfer(state, index, observer)

    def walked(self, found: Finding) -> _Walked[Finding]:
        walked = _Walked(found, frozenset(self.visited), frozenset(self.consulted))
        self.visited, self.consulted = set(), set()
        return walked

    def allocation(self, allocation: ir.Allocate[ir.Stage], at: int, position: int,
                   following: Following) -> _Walked[Observed]:
        """What code finds missing of the tables the constructor at `position` in block `at` builds."""
        first = self.code.function.blocks[0].index
        # the function's entry comes without the table, as does a path into the constructor's own block: a table it
        # built before that is still fresh escapes there
        outside = {first, at}
        if following == Following.STOPS:
            # so does a path from outside what the constructor reaches, where the walk drops none
            reached: set[int] = set()
            pending = [at]
            while pending:
                index = pending.pop()
                if index not in reached:
                    reached.add(index)
                    pending.extend(self.successors[index])
            outside |= {index for index in reached if any(p not in reached for p in self.predecessors[index])}
        observer = _Observer(following)
        self.paths(at, lambda index: _Gone.ESCAPED if index in outside else None, allocation, position, observer)
        return self.walked(observer.observed())

    def parameter(self, index: int) -> _Walked[Passed]:
        """What the function does to a fresh table passed as the parameter at index."""
        function = self.code.function
        first = function.blocks[0].index
        returns = any(isinstance(self.code.blocks[block].end, ir.Return) for block in self.ran.ended)
        if index >= len(function.params) and not function.variadic:
            # the function never sees it, and whether it returns is up to all of it
            self.visited.update(self.code.blocks)
            return self.walked(Passed(Observed(), Returned(frozenset(), False, False) if returns else None))
        # among the variadic arguments, held by a closure sharing the parameter, or held where a path comes back to
        # the entry, it isn't followed
        if index >= len(function.params) or function.params[index].var.boxed or self.predecessors[first]:
            self.visited.update(self.code.blocks)
            return self.walked(Passed(MISSING_ALL, LOST if returns else None))
        arriving = _Fresh(frozenset(), frozenset({function.params[index].var}), frozenset())
        observer = _Observer(Following.ON)
        self.paths(first, lambda block: arriving if block == first else None, None, None, observer)
        return self.walked(Passed(observer.observed(), observer.handed_back()))


def first_metatables(function: ir.Function[ir.Stage]) -> frozenset[int]:
    """The setmetatable calls, by id, that give a table its first metatable while nothing but the code that built it
    can see it, so it has none to release and nothing else can have given it one."""
    if not any(isinstance(op, ir.SetMetatable) for block in function.blocks for op in block.operations):
        return frozenset()
    code = _Code(function)
    every = Ran(frozenset(code.uses), frozenset(code.blocks),
                frozenset((block.index, successor) for block in function.blocks
                          for successor in ir.successors(block.end)))
    found: set[int] = set()
    walk = _Walk(code, every, lambda _call: None, lambda _function, _index: ESCAPING,
                 lambda told: found.add(id(told)))
    for allocation, at, position in code.allocations:
        walk.allocation(allocation, at, position, Following.STOPS)
    return frozenset(found)


class Absence:
    """The solve's side: what code finds missing of each constructor's tables, from what the solve ran so far, which
    a site's absent node holds nil for once some read can find the name missing there, and its unmetatabled node once
    something can find a table of it with no metatable. What the solve runs only adds paths, calls and functions they
    reach, so the walks only find more missing, and the nodes only gain nil. They are walked again once the solve is
    otherwise at rest, as running the code a walk follows takes most of the solve's steps."""

    def __init__(self, solver: "_Solver", functions: Mapping[int, ir.Function[ir.Solved]]):
        from . import valueflow
        self.vf = valueflow
        self.solver = solver
        self.functions = functions
        self.code: dict[int, _Code[ir.Solved]] = {}
        self.ended: dict[int, set[int]] = {}
        # the functions whose walks are stale, and the parameters some caller asked of each function
        self.dirty: set[int] = set()
        self.asked: dict[int, set[int]] = {}
        self.callers: dict[int, set[int]] = {}
        self.passed: dict[tuple[int, int], Passed] = {}
        self.found: dict[int, dict[int, Observed]] = {}
        # by function, since its last walk, the blocks the solve added to and the summaries of its callees that
        # changed: only a walk that looked at one of them can find anything new, as the solve adds a little at a time
        # to functions with many constructors
        self.touched: dict[int, set[int]] = {}
        self.changed_passed: dict[int, set[tuple[int, int]]] = {}
        # by function, the walks of its constructors by id, and of its parameters by index
        self.allocations: dict[int, dict[int, _Walked[Observed]]] = {}
        self.parameters: dict[int, dict[int, _Walked[Passed]]] = {}
        # by constructor, the functions holding it, and what all of them find of its tables
        self.holders: dict[int, list[int]] = {}
        for index, function in functions.items():
            for block in function.blocks:
                for op in block.operations:
                    if isinstance(op, ir.Allocate):
                        holding = self.holders.setdefault(op.source.expression, [])
                        if index not in holding:
                            holding.append(index)
        self.observed: dict[int, Observed] = {}
        # the names a builtin's tables are made with
        self.made: dict[int, set[bytes]] = {}
        self.nodes: dict[int, dict[bytes, "NodeId"]] = {}
        self.metatable_nodes: dict[int, "NodeId"] = {}

    def owner(self, site: int) -> int:
        return self.solver.constructors.get(site, site)

    def of(self, owner: int) -> Observed:
        if owner in self.holders:
            return self.observed.get(owner, Observed())
        return Observed(frozenset(), frozenset(self.made.get(owner, ())), True)

    def made_with(self, site: int, names: Iterable[bytes]) -> None:
        """A builtin's tables of site are made holding names."""
        self.made.setdefault(site, set()).update(names)

    def absent(self, site: int, name: bytes) -> "NodeId":
        """Nil once a read can find name missing in site's tables."""
        owner = self.owner(site)
        named = self.nodes.setdefault(owner, {})
        node = named.get(name)
        if node is None:
            node = named[name] = self.solver.nodes.absent[owner, name]
            if self.of(owner).absent(name):
                self.solver.add(node, self.vf.NIL_VALUE)
        return node

    def unmetatabled(self, site: int) -> "NodeId":
        """Nil once something can find one of site's tables with no metatable."""
        owner = self.owner(site)
        node = self.metatable_nodes.get(owner)
        if node is None:
            node = self.metatable_nodes[owner] = self.solver.nodes.unmetatabled[owner]
            if self.of(owner).unmetatabled:
                self.solver.add(node, self.vf.NIL_VALUE)
        return node

    def code_of(self, function: int) -> _Code[ir.Solved]:
        code = self.code.get(function)
        if code is None:
            code = self.code[function] = _Code(self.functions[function])
        return code

    def changed(self, function: int, block: int) -> None:
        """The solve ran more of the block, took an edge from or into it, or found more a call in it reaches."""
        self.touched.setdefault(function, set()).add(block)
        self.dirty.add(function)

    def call_changed(self, function: int, call: ir.Value) -> None:
        self.changed(function, self.code_of(function).block_of[call])

    def ended_block(self, function: int, index: int) -> None:
        ended = self.ended.setdefault(function, set())
        if index not in ended:
            ended.add(index)
            self.changed(function, index)

    def busy(self) -> bool:
        return bool(self.dirty)

    def ran(self, function: int) -> Ran:
        solver = self.solver
        return Ran(solver.ran.get(function, {}).keys(), self.ended.get(function, set()),
                   solver.taken.get(function, set()))

    def callees(self, function: int) -> Callees[ir.Solved]:
        def callees(call: ir.Call[ir.Solved]) -> Optional[frozenset[int]]:
            if isinstance(call.target, ir.Direct):
                return frozenset({call.target.function})
            if call.result in self.solver.calls_of_tables.get(function, ()):
                return None
            reached = self.solver.callees.get((function, call.result))
            if reached is None:
                return frozenset()
            if reached.merged:
                return None
            found = []
            for value in reached.apart:
                if isinstance(value, self.vf.Fn):
                    found.append(value.function)
                elif isinstance(value, self.vf.Native):
                    return None
                # calling what isn't a function raises before anything sees the arguments, an all() iterator takes
                # none, and a table runs its __call, which calls_of_tables has
            return frozenset(found)
        return callees

    def passing(self, caller: int) -> Passing:
        def passing(function: int, index: int) -> Passed:
            self.callers.setdefault(function, set()).add(caller)
            asked = self.asked.setdefault(function, set())
            if index not in asked:
                asked.add(index)
                self.dirty.add(function)
            return self.passed.get((function, index), NOTHING_PASSED)
        return passing

    def run(self) -> None:
        """Walks the stale functions until what they find settles, and gives the nodes the nil it adds."""
        changed: set[int] = set()
        while self.dirty:
            function = min(self.dirty)
            self.dirty.discard(function)
            code = self.code_of(function)
            touched = self.touched.pop(function, set())
            changed_passed = self.changed_passed.pop(function, set())

            def current(walked: _Walked[Finding]) -> bool:
                return walked.blocks.isdisjoint(touched) and walked.passed.isdisjoint(changed_passed)
            walk = _Walk(code, self.ran(function), self.callees(function), self.passing(function))
            allocations = self.allocations.setdefault(function, {})
            found: dict[int, Observed] = {}
            for allocation, at, position in code.allocations:
                if id(allocation) not in walk.ran.operations:
                    continue
                walked_allocation = allocations.get(id(allocation))
                if walked_allocation is None or not current(walked_allocation):
                    walked_allocation = allocations[id(allocation)] = walk.allocation(allocation, at, position,
                                                                                      Following.DROPS)
                site = allocation.source.expression
                observed = walked_allocation.found
                found[site] = found[site].join(observed) if site in found else observed
            before = self.found.get(function, {})
            assert all(observed.within(found.get(site, Observed())) for site, observed in before.items()), \
                f"function {function} found less missing as the solve ran more of it"
            if found != before:
                self.found[function] = found
                changed.update(site for site, observed in found.items() if before.get(site) != observed)
            parameters = self.parameters.setdefault(function, {})
            for index in sorted(self.asked.get(function, ())):
                walked_parameter = parameters.get(index)
                if walked_parameter is None or not current(walked_parameter):
                    walked_parameter = parameters[index] = walk.parameter(index)
                passed = walked_parameter.found
                old = self.passed.get((function, index), NOTHING_PASSED)
                assert old.within(passed), f"function {function} did less with parameter {index} as the solve ran more"
                if passed != old:
                    self.passed[function, index] = passed
                    for caller in self.callers.get(function, ()):
                        self.changed_passed.setdefault(caller, set()).add((function, index))
                        self.dirty.add(caller)
        nil = self.vf.NIL_VALUE
        for owner in sorted(changed):
            observed = Observed()
            for function in self.holders[owner]:
                held = self.found.get(function, {}).get(owner)
                if held is not None:
                    observed = observed.join(held)
            self.observed[owner] = observed
            for name, node in self.nodes.get(owner, {}).items():
                if observed.absent(name):
                    self.solver.add(node, nil)
            unmetatabled = self.metatable_nodes.get(owner)
            if unmetatabled is not None and observed.unmetatabled:
                self.solver.add(unmetatabled, nil)

    def release(self) -> None:
        vars(self).clear()

    def finished(self, constructors: Mapping[int, int]) -> dict[int, Observed]:
        """By site of the solved flow, what code finds missing of its tables: the cart's constructors, and the
        builtins' tables, those a builtin call folded into a constructor of its own as that one's."""
        found = {owner: self.of(owner) for owner in self.holders}
        folded: dict[int, set[bytes]] = {}
        for site, names in self.made.items():
            if site in constructors:
                folded.setdefault(constructors[site], set()).update(names)
            else:
                found[site] = self.of(site)
        for constructor, names in folded.items():
            assert constructor not in self.holders, "a folded call's constructor is no constructor of the cart's"
            found[constructor] = Observed(frozenset(), frozenset(names), True)
        return found
