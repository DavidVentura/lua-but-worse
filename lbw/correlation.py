"""Branches testing the same value of a local: what a branch's arm learns of the other locals from it.

Two branches on one value of a local x agree: in `local t = n and {} or _ENV ... if n then ... end`, the arm where n
holds only ever ran the first branch's arm where n holds, so t there is the table and never _ENV. The solve narrows the
tested variable on each arm by itself, but it has no fact relating two variables. This pass finds them from the
function's code alone, as gated SSA resolves a gated phi at a later branch on its gate.

A load's version of x is the place x got the value the load reads: the function's entry, a store, or the start of a
block where values stored in different places meet. Two loads of one version read the same value whenever the place
didn't run again in between. For a branch B testing a version and the outcome of one of its arms, the pass reruns an
origin analysis from that version's place assuming the outcome: every other branch on the same version can only go
the way the outcome allows. The origins of a local are the operations (or parameters) whose results it can hold, each
with the kinds of their results that can get there. Where the arm's origins of some other local are fewer than
without the assumption, the solve can keep only what those origins hold (valueflow's _Solver.correlated).

The analysis is run once for each distinct assumption, from the version's place, over the blocks from where it can
still reach a branch on the version, and only where an arm's outcome decides another branch on the version."""
from __future__ import annotations

from heapq import heappop, heappush
from dataclasses import dataclass, field, replace
from functools import cached_property
from typing import Mapping, NamedTuple, Optional

from . import ir
from .lattice import ANY, FALSE, FALSY, FUN, NIL, NUM, STR, TAB, THREAD, TRUE, constant_type
from .resolve import LocalRef


@dataclass(frozen=True)
class Parameter:
    """What the function was passed as one of its parameters."""
    index: int


@dataclass(frozen=True)
class Unset:
    """What a local holds before anything is stored in it: nil."""


UNSET = Unset()

Source = ir.Value | Parameter | Unset


@dataclass(frozen=True)
class Origin:
    """What source gives, of the lattice kinds kinds only (ANY: all of it)."""
    source: Source
    kinds: int


@dataclass(frozen=True)
class Arm:
    """The edge from a branch's block to one of its targets."""
    branch: int
    target: int


# by local, in the order the function first names them, the origins of what it can hold entering the arm
Narrowed = tuple[tuple[LocalRef, tuple[Origin, ...]], ...]


@dataclass(frozen=True)
class Entered:
    """A version of a local given at the function's entry."""


ENTERED = Entered()


@dataclass(frozen=True)
class Stored:
    block: int
    position: int


@dataclass(frozen=True)
class Joined:
    """A version of a local holding whatever reached the block's start from different places."""
    block: int


Version = Entered | Stored | Joined


@dataclass(frozen=True)
class Constraint:
    """What a branch's arm knows of the tested value: its kinds, and maybe that it is or isn't one number or string."""
    kinds: int
    equal: Optional[int | bytes] = None
    unequal: frozenset[int | bytes] = frozenset()

    def allows(self, other: Constraint) -> bool:
        """Whether some value meets both."""
        if not self.kinds & other.kinds:
            return False
        if self.equal is not None and (other.equal is not None and other.equal != self.equal
                                       or self.equal in other.unequal):
            return False
        return other.equal is None or other.equal not in self.unequal


TRUTHY_ARMS = (Constraint(ANY & ~FALSY), Constraint(FALSY))
NON_NIL_ARMS = (Constraint(ANY & ~NIL), Constraint(NIL))
_TYPE_TAGS = {b"nil": NIL, b"boolean": FALSE | TRUE, b"number": NUM, b"string": STR, b"table": TAB,
              b"function": FUN, b"thread": THREAD}


@dataclass(frozen=True)
class _Test:
    """A branch's test of a local as loaded: what its yes and no arms know of the loaded value. fresh: nothing stores
    to the local between the load and the branch, so the arms know it of the local too."""
    load: ir.Value
    binding: LocalRef
    yes: Constraint
    no: Constraint
    fresh: bool


@dataclass(frozen=True)
class _Assumption:
    binding: LocalRef
    version: Version
    holds: Constraint


# origins as the analysis joins them: by source, the kinds of it that can be there
_Origins = Mapping[Source, int]
_Env = dict[LocalRef, _Origins]
_NONE: _Origins = {}


def _join(old: _Origins, new: _Origins) -> _Origins:
    """old with new's origins added, old itself when it holds them all already."""
    if new is old:
        return old
    joined: Optional[dict[Source, int]] = None
    for source, kinds in new.items():
        had = old.get(source, 0)
        if kinds & ~had:
            if joined is None:
                joined = dict(old)
            joined[source] = had | kinds
    return old if joined is None else joined


def _only(origins: _Origins, kinds: int) -> _Origins:
    return {source: had & kinds for source, had in origins.items() if had & kinds}


def _union(origins: _Origins) -> int:
    kinds = 0
    for had in origins.values():
        kinds |= had
    return kinds


def _gives(op: ir.Operation[ir.Solved]) -> int:
    """The kinds an operation's result can have, as far as the operation alone tells."""
    match op:
        case ir.Constant(value=value):
            return constant_type(value)
        case ir.Allocate():
            return TAB
        case ir.Closure():
            return FUN
        case ir.Compute(operator=ir.Operator.NOT):
            return FALSE | TRUE
    return ANY


class _Join(NamedTuple):
    position: int
    result: ir.Value
    # by incoming edge, the kinds a branch on the value lets along it (None: all)
    incoming: tuple[tuple[int, ir.Value, Optional[int]], ...]


class _Read(NamedTuple):
    position: int
    result: ir.Value
    binding: LocalRef


class _Write(NamedTuple):
    position: int
    binding: LocalRef
    value: ir.Value


@dataclass(frozen=True)
class _Start:
    """Where a run starts: the block and the operation in it, what the locals hold there, the block no path may come
    back to, and the blocks after it (strictly dominated) whose results the run finds for itself."""
    block: int
    position: int
    env: _Env
    cut: Optional[int]
    after: frozenset[int]


@dataclass
class _Run:
    values: dict[ir.Value, _Origins] = field(default_factory=dict)
    entries: dict[int, _Env] = field(default_factory=dict)
    exits: dict[int, _Env] = field(default_factory=dict)
    taken: set[tuple[int, int]] = field(default_factory=set)


class _Function:
    """A function's layout, made once for the base run and every assumption."""

    def __init__(self, function: ir.Function[ir.Solved]):
        self.function = function
        self.blocks = {block.index: block for block in function.blocks}
        self.entry = function.blocks[0].index
        self.predecessors: dict[int, list[int]] = {index: [] for index in self.blocks}
        for block in function.blocks:
            for successor in dict.fromkeys(ir.successors(block.end)):
                self.predecessors[successor].append(block.index)
        self.definitions: dict[ir.Value, tuple[int, int, ir.Operation[ir.Solved]]] = {}
        tracked: dict[LocalRef, None] = {param: None for param in function.params if not param.var.boxed}
        for block in function.blocks:
            for position, op in enumerate(block.operations):
                for result in ir.results(op):
                    self.definitions[result] = (block.index, position, op)
                if isinstance(op, (ir.Load, ir.Store)) and isinstance(op.binding, LocalRef) \
                        and not op.binding.var.boxed:
                    tracked[op.binding] = None
        self.tracked = tuple(tracked)
        self.order = self.reverse_postorder()
        self.rank = {index: n for n, index in enumerate(self.order)}
        self.tests = {index: test for index in self.order if (test := self.test(self.blocks[index])) is not None}

    @cached_property
    def users(self) -> dict[ir.Value, list[int]]:
        """The blocks using each value, which a run looks at again as what it knows of the value grows."""
        users: dict[ir.Value, list[int]] = {}
        for block in self.function.blocks:
            for op in block.operations:
                for used in ir.operands(op):
                    users.setdefault(used, []).append(block.index)
            for used in ir.operands(block.end):
                users.setdefault(used, []).append(block.index)
        return users

    @cached_property
    def stored(self) -> dict[LocalRef, list[ir.Value]]:
        """By local, the values stored to it."""
        stored: dict[LocalRef, list[ir.Value]] = {}
        for index in self.order:
            for op in self.blocks[index].operations:
                if isinstance(op, ir.Store) and isinstance(op.binding, LocalRef) and not op.binding.var.boxed:
                    stored.setdefault(op.binding, []).append(op.value)
        return stored

    @cached_property
    def steps(self) -> dict[int, tuple[_Join | _Read | _Write, ...]]:
        """By block, the operations whose results a run finds: joins of expressions, and loads and stores of locals."""
        steps: dict[int, tuple[_Join | _Read | _Write, ...]] = {}
        for index in self.order:
            found: list[_Join | _Read | _Write] = []
            for position, op in enumerate(self.blocks[index].operations):
                if isinstance(op, ir.Phi):
                    incoming = []
                    for source, value in op.incoming:
                        end = self.blocks[source].end
                        kinds = _edge_kinds(end, end.yes == index) if isinstance(end, ir.Branch) \
                            and end.value == value and end.yes != end.no else None
                        incoming.append((source, value, kinds))
                    found.append(_Join(position, op.result, tuple(incoming)))
                elif isinstance(op, ir.Load) and isinstance(op.binding, LocalRef) and not op.binding.var.boxed:
                    found.append(_Read(position, op.result, op.binding))
                elif isinstance(op, ir.Store) and isinstance(op.binding, LocalRef) and not op.binding.var.boxed:
                    found.append(_Write(position, op.binding, op.value))
            steps[index] = tuple(found)
        return steps

    @cached_property
    def constant(self) -> dict[ir.Value, _Origins]:
        """The origins of each value that is its own: every result but joins of expressions and loads of the locals
        runs follow, which the run finds."""
        constant: dict[ir.Value, _Origins] = {}
        for value, (_index, _position, op) in self.definitions.items():
            if isinstance(op, ir.Phi) or isinstance(op, ir.Load) and isinstance(op.binding, LocalRef) \
                    and not op.binding.var.boxed:
                continue
            constant[value] = {value: _gives(op)}
        return constant

    def reverse_postorder(self) -> list[int]:
        order: list[int] = []
        seen = {self.entry}
        stack = [(self.entry, iter(ir.successors(self.blocks[self.entry].end)))]
        while stack:
            index, successors = stack[-1]
            for successor in successors:
                if successor not in seen:
                    seen.add(successor)
                    stack.append((successor, iter(ir.successors(self.blocks[successor].end))))
                    break
            else:
                order.append(index)
                stack.pop()
        order.reverse()
        return order

    def loaded(self, value: ir.Value) -> Optional[tuple[LocalRef, int, int]]:
        """The tracked local value is a load of, with the load's block and position."""
        found = self.definitions.get(value)
        if found is None:
            return None
        index, position, op = found
        if isinstance(op, ir.Load) and isinstance(op.binding, LocalRef) and not op.binding.var.boxed:
            return op.binding, index, position
        return None

    def test(self, block: ir.Block[ir.Solved]) -> Optional[_Test]:
        end = block.end
        if not isinstance(end, ir.Branch) or end.yes == end.no:
            return None
        value, truth = end.value, True
        op: Optional[ir.Operation[ir.Solved]] = self.operation(value)
        # a not is true exactly where its operand is falsy, and never nil, so only a truthiness test sees through it
        while end.condition == ir.Condition.TRUTHY and isinstance(op, ir.Compute) and op.operator == ir.Operator.NOT:
            value, truth = op.inputs[0], not truth
            op = self.operation(value)
        found: Optional[tuple[ir.Value, Constraint, Constraint]] = None
        if self.loaded(value) is not None:
            yes, no = TRUTHY_ARMS if end.condition == ir.Condition.TRUTHY else NON_NIL_ARMS
            found = value, yes, no
        elif end.condition == ir.Condition.TRUTHY and isinstance(op, ir.Compute) \
                and op.operator in (ir.Operator.EQUAL, ir.Operator.NOT_EQUAL) and len(op.inputs) == 2:
            for compared, literal in (op.inputs, op.inputs[::-1]):
                if literal in self.function.constants:
                    found = self.compared(compared, self.function.constants[literal])
                    if found is not None:
                        break
            if found is not None and op.operator == ir.Operator.NOT_EQUAL:
                found = found[0], found[2], found[1]
        if found is None:
            return None
        load, yes, no = found
        loaded = self.loaded(load)
        assert loaded is not None
        binding, index, position = loaded
        fresh = index == block.index and not any(
            isinstance(later, ir.Store) and later.binding == binding for later in block.operations[position + 1:])
        return _Test(load, binding, yes, no, fresh) if truth else _Test(load, binding, no, yes, fresh)

    def operation(self, value: ir.Value) -> Optional[ir.Operation[ir.Solved]]:
        found = self.definitions.get(value)
        return None if found is None else found[2]

    def compared(self, compared: ir.Value, constant: bytes | int | bool | None) \
            -> Optional[tuple[ir.Value, Constraint, Constraint]]:
        """The load of a local compared == constant, directly or as type()'s argument, and the arms' constraints of
        its value."""
        picked = self.operation(compared)
        if isinstance(picked, ir.Pick) and picked.index == 0 and isinstance(constant, bytes) and constant in _TYPE_TAGS:
            call = self.operation(picked.bundle)
            if isinstance(call, ir.Call) and isinstance(call.target, ir.Builtin) and call.target.name == "type" \
                    and len(call.arguments.prefix) == 1 and call.arguments.tail is None:
                argument = call.arguments.prefix[0]
                if self.loaded(argument) is None:
                    return None
                tag = _TYPE_TAGS[constant]
                return argument, Constraint(tag), Constraint(ANY & ~tag)
        if self.loaded(compared) is None:
            return None
        if constant is None or isinstance(constant, bool):
            # nil, false and true are each the only value of their kind
            kind = constant_type(constant)
            return compared, Constraint(kind), Constraint(ANY & ~kind)
        return (compared, Constraint(constant_type(constant), equal=constant),
                Constraint(ANY, unequal=frozenset({constant})))


def _versions(shape: _Function, bindings: frozenset[LocalRef]) -> dict[ir.Value, Version]:
    """The version of bindings each of their loads reads: where a block's predecessors end with different versions of
    one, the block starts a version of its own, and keeps it."""
    stores = {index: [(op.binding, position) for position, op in enumerate(shape.blocks[index].operations)
                      if isinstance(op, ir.Store) and isinstance(op.binding, LocalRef) and op.binding in bindings]
              for index in shape.order}
    entries: dict[int, dict[LocalRef, Version]] = {}
    exits: dict[int, dict[LocalRef, Version]] = {}
    entered: dict[LocalRef, Version] = {binding: ENTERED for binding in bindings}
    changed = True
    while changed:
        changed = False
        for index in shape.order:
            incoming = [exits[p] for p in shape.predecessors[index] if p in exits]
            if index == shape.entry:
                incoming.append(entered)
            old = entries.get(index)
            if len(incoming) == 1 and (old is None or old is incoming[0] or not any(
                    isinstance(version, Joined) and version.block == index for version in old.values())):
                # what one predecessor ends with, as it is: most blocks have one
                entry = incoming[0]
            else:
                joined = Joined(index)
                entry = {}
                for binding in bindings:
                    if old is not None and old[binding] == joined:
                        entry[binding] = joined
                        continue
                    first = incoming[0][binding]
                    entry[binding] = first if all(versions[binding] == first for versions in incoming) else joined
            if entry is old or entry == old:
                continue
            changed = True
            entries[index] = entry
            if stores[index]:
                out = dict(entry)
                for binding, position in stores[index]:
                    out[binding] = Stored(index, position)
                exits[index] = out
            else:
                exits[index] = entry
    loads: dict[ir.Value, Version] = {}
    for index in shape.order:
        current = dict(entries[index])
        for position, op in enumerate(shape.blocks[index].operations):
            if not isinstance(op, (ir.Load, ir.Store)) or not isinstance(op.binding, LocalRef) \
                    or op.binding not in bindings:
                continue
            if isinstance(op, ir.Load):
                loads[op.result] = current[op.binding]
            else:
                current[op.binding] = Stored(index, position)
    return loads


def _dominator_tree(shape: _Function) -> dict[int, list[int]]:
    """Each reachable block's children in the dominator tree (Cooper, Harvey and Kennedy)."""
    number = {index: n for n, index in enumerate(shape.order)}
    idom = {shape.entry: shape.entry}
    changed = True
    while changed:
        changed = False
        for index in shape.order[1:]:
            processed = [p for p in shape.predecessors[index] if p in idom]
            new = processed[0]
            for other in processed[1:]:
                a, b = new, other
                while a != b:
                    while number[a] > number[b]:
                        a = idom[a]
                    while number[b] > number[a]:
                        b = idom[b]
                new = a
            if idom.get(index) != new:
                idom[index] = new
                changed = True
    children: dict[int, list[int]] = {index: [] for index in shape.order}
    for index in shape.order[1:]:
        children[idom[index]].append(index)
    return children


def _subtree(children: dict[int, list[int]], root: int) -> frozenset[int]:
    found = []
    stack = list(children[root])
    while stack:
        index = stack.pop()
        found.append(index)
        stack.extend(children[index])
    return frozenset(found)


def _edge_kinds(end: ir.Branch, yes: bool) -> int:
    if end.condition == ir.Condition.TRUTHY:
        return ANY & ~FALSY if yes else FALSY
    return ANY & ~NIL if yes else NIL


class _Analysis:
    def __init__(self, shape: _Function, versions: dict[ir.Value, Version]):
        self.shape = shape
        self.versions = versions

    def run(self, start: _Start, assumption: Optional[_Assumption], base: Optional[_Run],
            within: Optional[frozenset[int]]) -> _Run:
        """The origins of each value, and of each local at each block's start and end, on paths from start that never
        come back to its cut block; assuming the assumption of every load of its version. Values defined before the
        start, or in blocks it doesn't dominate, are what base found of them: they can be from before it."""
        shape = self.shape
        run = _Run()
        values = run.values
        after = start.after

        def fresh(value: ir.Value) -> bool:
            index, position, _op = shape.definitions[value]
            return position >= start.position if index == start.block else index in after

        constant = shape.constant

        def get(value: ir.Value) -> _Origins:
            found = constant.get(value)
            if found is not None:
                return found
            if base is None or fresh(value):
                return values.get(value, _NONE)
            return base.values.get(value, _NONE)

        run.entries[start.block] = start.env
        # in reverse postorder, so a block waits for what its predecessors outside loops give it
        rank = shape.rank
        work = [(rank[start.block], start.block)]
        queued = {start.block}
        taken = run.taken

        def grew(value: ir.Value, origins: _Origins) -> None:
            if origins is values.get(value, _NONE):
                return
            values[value] = origins
            for user in shape.users.get(value, ()):
                if user in run.entries and user not in queued:
                    queued.add(user)
                    heappush(work, (rank[user], user))

        while work:
            index = heappop(work)[1]
            queued.discard(index)
            block = shape.blocks[index]
            # an env is never changed once a block has it: a store or a join makes a new one
            env = run.entries[index]
            owned = False
            first = start.position if index == start.block else 0
            for step in shape.steps[index]:
                if step.position < first:
                    continue
                if type(step) is _Join:
                    origins = values.get(step.result, _NONE)
                    for source, value, kinds in step.incoming:
                        if (source, index) not in taken:
                            continue
                        came = get(value)
                        origins = _join(origins, came if kinds is None else _only(came, kinds))
                    grew(step.result, origins)
                elif type(step) is _Read:
                    if step.binding not in env:
                        # a local the run doesn't follow: what the load gives is its own
                        if step.result not in values:
                            values[step.result] = {step.result: ANY}
                        continue
                    loaded = env[step.binding]
                    if assumption is not None and step.binding == assumption.binding \
                            and self.versions.get(step.result) == assumption.version:
                        loaded = _only(loaded, assumption.holds.kinds)
                    grew(step.result, _join(values.get(step.result, _NONE), loaded))
                else:
                    assert type(step) is _Write
                    if step.binding not in env:
                        continue
                    if not owned:
                        env, owned = dict(env), True
                    env[step.binding] = get(step.value)
            run.exits[index] = env
            end = block.end
            if isinstance(end, ir.Jump):
                targets: list[tuple[int, _Env]] = [(end.target, env)]
            elif isinstance(end, ir.Branch) and end.yes == end.no:
                targets = [(end.yes, env)]
            elif isinstance(end, ir.Branch):
                targets = []
                held = _union(get(end.value))
                test = shape.tests.get(index)
                tested = _union(get(test.load)) if test is not None else 0
                for target, yes in ((end.yes, True), (end.no, False)):
                    if not held & _edge_kinds(end, yes):
                        continue
                    if test is None:
                        targets.append((target, env))
                        continue
                    constraint = test.yes if yes else test.no
                    if not tested & constraint.kinds:
                        continue
                    if assumption is not None and test.binding == assumption.binding \
                            and self.versions.get(test.load) == assumption.version \
                            and not assumption.holds.allows(constraint):
                        continue
                    if test.fresh and test.binding in env:
                        narrowed = dict(env)
                        narrowed[test.binding] = _only(env[test.binding], constraint.kinds)
                        targets.append((target, narrowed))
                    else:
                        targets.append((target, env))
            else:
                targets = []
            for target, out in targets:
                if target == start.cut or within is not None and target not in within:
                    continue
                new_edge = (index, target) not in taken
                taken.add((index, target))
                entry = run.entries.get(target)
                if entry is None or len(shape.predecessors[target]) == 1 and target != start.block:
                    # a block one edge leads to starts with what that edge carries, as it is
                    changed = out is not entry
                    run.entries[target] = out
                else:
                    changed = new_edge
                    grown: Optional[_Env] = None
                    for binding, origins in out.items():
                        joined = _join(entry[binding], origins)
                        if joined is not entry[binding]:
                            if grown is None:
                                grown = dict(entry)
                            grown[binding] = joined
                    if grown is not None:
                        run.entries[target] = grown
                        changed = True
                if changed and target not in queued:
                    queued.add(target)
                    heappush(work, (rank[target], target))
        return run


def _live_in(shape: _Function) -> dict[int, frozenset[LocalRef]]:
    """The tracked locals each block may read before storing to them."""
    uses: dict[int, set[LocalRef]] = {}
    stores: dict[int, set[LocalRef]] = {}
    for index in shape.order:
        used: set[LocalRef] = set()
        stored: set[LocalRef] = set()
        for op in shape.blocks[index].operations:
            if isinstance(op, ir.Load) and isinstance(op.binding, LocalRef) and op.binding not in stored:
                used.add(op.binding)
            elif isinstance(op, ir.Store) and isinstance(op.binding, LocalRef):
                stored.add(op.binding)
        uses[index], stores[index] = used, stored
    live: dict[int, frozenset[LocalRef]] = {index: frozenset() for index in shape.order}
    changed = True
    while changed:
        changed = False
        for index in reversed(shape.order):
            out: set[LocalRef] = set()
            for successor in ir.successors(shape.blocks[index].end):
                out |= live.get(successor, frozenset())
            new = frozenset(uses[index] | (out - stores[index]))
            if new != live[index]:
                live[index] = new
                changed = True
    return live


def _followed(shape: _Function, wanted: set[LocalRef]) -> frozenset[LocalRef]:
    """wanted, and the locals whose loads what wanted locals are stored can be, through joins of expressions: the
    others' loads can be taken as operations of their own, as they never decide what a wanted local holds."""
    stored = shape.stored
    found = set(wanted)
    pending = list(wanted)
    seen: set[ir.Value] = set()
    while pending:
        values = list(stored.get(pending.pop(), ()))
        while values:
            value = values.pop()
            if value in seen:
                continue
            seen.add(value)
            joined = shape.operation(value)
            if isinstance(joined, ir.Phi):
                values.extend(incoming for _source, incoming in joined.incoming)
                continue
            loaded = shape.loaded(value)
            if loaded is not None and loaded[0] not in found:
                found.add(loaded[0])
                pending.append(loaded[0])
    return frozenset(found)


def _reaching(shape: _Function, targets: list[int], cut: Optional[int]) -> frozenset[int]:
    """The blocks from which some path reaches one of targets without going through cut (cut itself included)."""
    found = set(targets)
    stack = list(targets)
    while stack:
        index = stack.pop()
        if index == cut:
            continue
        for predecessor in shape.predecessors[index]:
            if predecessor not in found:
                found.add(predecessor)
                stack.append(predecessor)
    return frozenset(found)


def arm_narrowings(function: ir.Function[ir.Solved]) -> dict[Arm, Narrowed]:
    """By arm of a branch testing a local, the other locals the arm reads whose origins entering it are fewer for the
    branch's outcome deciding other branches on the same version of the local."""
    shape = _Function(function)
    by_binding: dict[LocalRef, list[int]] = {}
    for index, test in shape.tests.items():
        by_binding.setdefault(test.binding, []).append(index)
    candidates = frozenset(binding for binding, indices in by_binding.items() if len(indices) > 1)
    if not candidates:
        return {}
    versions = _versions(shape, candidates)
    groups: dict[tuple[LocalRef, Version], list[int]] = {}
    for index, test in shape.tests.items():
        if test.binding in candidates:
            groups.setdefault((test.binding, versions[test.load]), []).append(index)
    # the arms whose outcome decides another branch on the version, by the assumption they make
    wanted: dict[_Assumption, list[Arm]] = {}
    for (binding, version), indices in groups.items():
        for index in indices:
            test = shape.tests[index]
            end = shape.blocks[index].end
            assert isinstance(end, ir.Branch)
            for target, holds in ((end.yes, test.yes), (end.no, test.no)):
                if any(not holds.allows(shape.tests[other].yes) or not holds.allows(shape.tests[other].no)
                       for other in indices if other != index):
                    wanted.setdefault(_Assumption(binding, version, holds), []).append(Arm(index, target))
    if not wanted:
        return {}
    live = _live_in(shape)
    followed = _followed(shape, {assumption.binding for assumption in wanted}
                         | {binding for arms in wanted.values() for arm in arms for binding in live[arm.target]})
    analysis = _Analysis(shape, versions)
    entry_env: _Env = {binding: {Parameter(function.params.index(binding)): ANY} if binding in function.params
                       else {UNSET: NIL} for binding in shape.tracked if binding in followed}
    everything = frozenset(shape.order)
    # what comes after the last branch on a version matters to no run
    base = analysis.run(_Start(shape.entry, 0, entry_env, None, everything), None, None,
                        _reaching(shape, [index for indices in groups.values() for index in indices], None))
    children = _dominator_tree(shape)
    starts: dict[Version, _Start] = {}
    found: dict[Arm, Narrowed] = {}
    for assumption, wanted_arms in wanted.items():
        indices = groups[assumption.binding, assumption.version]
        # an arm can only lose origins of a local that has more than one there, and only where the assumption shuts
        # off an edge of another branch that the function can take
        choices = {arm: [binding for binding in shape.tracked if binding in live[arm.target] and binding in followed
                         and binding != assumption.binding and len(base.exits[arm.branch][binding]) > 1]
                   for arm in wanted_arms if arm.branch in base.exits
                   and any(_shuts(shape, assumption, other, base.taken) for other in indices if other != arm.branch)}
        choices = {arm: bindings for arm, bindings in choices.items() if bindings}
        if not choices:
            continue
        start = starts.get(assumption.version)
        if start is None:
            start = starts[assumption.version] = _start(shape, base, children, assumption.version, everything)
        # the run follows only the locals whose origins it is after, and those they are stored from
        kept_up = _followed(shape, {assumption.binding} | {b for bindings in choices.values() for b in bindings})
        start = replace(start, env={binding: origins for binding, origins in start.env.items() if binding in kept_up})
        within = _reaching(shape, indices, start.cut)
        run = analysis.run(start, assumption, base, within)
        for arm, bindings in choices.items():
            assumed = run.exits.get(arm.branch)
            if assumed is None:
                continue
            plain = base.exits[arm.branch]
            narrowed = []
            for binding in bindings:
                kept = assumed[binding]
                if not any(kinds & ~kept.get(source, 0) for source, kinds in plain[binding].items()):
                    continue
                narrowed.append((binding, _origins(shape, kept)))
            if narrowed:
                found[arm] = tuple(narrowed)
    return found


def _shuts(shape: _Function, assumption: _Assumption, index: int, taken: set[tuple[int, int]]) -> bool:
    """Whether the assumption shuts off an edge of the branch at index that the function can take."""
    test = shape.tests[index]
    end = shape.blocks[index].end
    assert isinstance(end, ir.Branch)
    return any((index, target) in taken and not assumption.holds.allows(constraint)
               for target, constraint in ((end.yes, test.yes), (end.no, test.no)))


def _start(shape: _Function, base: _Run, children: dict[int, list[int]], version: Version,
           everything: frozenset[int]) -> _Start:
    match version:
        case Entered():
            return _Start(shape.entry, 0, base.entries[shape.entry], None, everything)
        case Stored(block, position):
            env = dict(base.entries[block])
            for op in shape.blocks[block].operations[:position]:
                if isinstance(op, ir.Store) and isinstance(op.binding, LocalRef) and op.binding in env:
                    env[op.binding] = base.values.get(op.value, _NONE)
            return _Start(block, position, env, block, _subtree(children, block))
        case Joined(block):
            operations = shape.blocks[block].operations
            first = next((p for p, op in enumerate(operations) if not isinstance(op, ir.Phi)), len(operations))
            return _Start(block, first, dict(base.entries[block]), block, _subtree(children, block))
    raise AssertionError(version)


def _origins(shape: _Function, origins: _Origins) -> tuple[Origin, ...]:
    """origins in the order of their sources in the function, each of all the kinds its source gives as ANY."""
    def place(source: Source) -> tuple[int, int, int]:
        match source:
            case Parameter(index):
                return 0, index, 0
            case Unset():
                return 1, 0, 0
            case ir.Value():
                index, position, _op = shape.definitions[source]
                return 2, shape.rank[index], position
        raise AssertionError(source)

    found = []
    for source in sorted(origins, key=place):
        kinds = origins[source]
        gives = ANY if isinstance(source, Parameter) else NIL if isinstance(source, Unset) \
            else _gives(shape.definitions[source][2])
        found.append(Origin(source, ANY if gives & ~kinds == 0 else kinds))
    return tuple(found)
