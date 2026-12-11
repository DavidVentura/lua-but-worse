"""Field forwarding: a read of a table's field by a constant key gives what the function last stored there or read
from there, where nothing between them can have changed it.

The code alone says which table each access is on, through the plain locals holding it and the values renaming it,
and which reads find a field that every path to them gave a value: a store, or a read finding what was there. Such a
read takes its value from the nearest of those that every path to it goes through, and the operations on a path
between the two are all that can have changed the field meanwhile. The paths are those along the edges the solve
took, as compiling keeps only those. Whether an operation between can write the field, and whether the table's
metatables let both accesses reach the table's own field, is the solve's to find too (FieldForwarding).
"""
import heapq
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, AbstractSet, Callable, Collection, Iterable, Mapping, Optional, TypeGuard

from . import ir, p8scii
from .effect_facts import EscapedTables, Key, KeyClass, WriteItem, builtin_tables, overlaps
from .effect_flow import CALL_OUTWARD, Running
from .builtin_facts import Calls
from .nodes import NodeId
from .resolve import Binding, GlobalRef, LocalRef, Var

if TYPE_CHECKING:
    from .nodes import Context
    from .valueflow import AbstractValue, _Solver

Field = tuple[ir.Value, bytes | int]
Access = ir.LoadIndex[ir.Solved] | ir.StoreIndex[ir.Solved]


@dataclass(frozen=True)
class Forward:
    """A read of a field and the access before it whose value it takes."""
    load: ir.LoadIndex[ir.Solved]
    definition: Access
    # the value the table was first known by, and the field's key
    root: ir.Value
    key: bytes | int
    # the operations on a path from the definition to the read that may write a table
    between: tuple[ir.Operation[ir.Solved], ...]

    @property
    def value(self) -> ir.Value:
        if isinstance(self.definition, ir.StoreIndex):
            return self.definition.value
        return self.definition.result


@dataclass(frozen=True)
class ForwardedRead:
    """What a read the solve found forwarded takes, and the table it reads, whose field the value still is."""
    value: ir.Value
    owner: ir.Value


class Forwarding(Enum):
    """Whether the solve forwards fields: a cart reading its globals through _ENV can write any of them by a name it
    computes, which reads of fields don't see."""
    FIELDS = "fields"
    NONE = "none"


def _tracked(binding: Binding | ir.Cell) -> TypeGuard[LocalRef | ir.Cell]:
    # a closure sharing a boxed local can change it whenever code runs
    return isinstance(binding, ir.Cell) or isinstance(binding, LocalRef) and not binding.var.boxed


def _writes(op: ir.Operation[ir.Solved]) -> bool:
    """Whether the operation may write a table, or run code that does."""
    match op:
        case ir.Store(GlobalRef()):
            return True
        case ir.FoldedAllocate():
            return not op.fields and bool(len(op.contents))
    return isinstance(op, (ir.LoadIndex, ir.StoreIndex, ir.Call, ir.Compute, ir.IterationStart, ir.IterationStep,
                           ir.Append, ir.AppendResults))


Binding_ = LocalRef | ir.Cell


def _order(value: ir.Value) -> int:
    return value.index


@dataclass
class _Known:
    """What is known at a point, as values known to be the same: by member of each set of two or more such values its
    first, which names the set; by plain local, the first of the values it's known to hold; by first of the values
    known to hold a table and a key, the firsts of the values the field was given or found to be. Naming each set by
    its first member makes a state's form follow from what it knows alone, so states knowing the same are equal.

    A field's values are the same as one another only while nothing the solve finds between writes it, which is the
    solve's to check for each read forwarded: so they say nothing of which values are the same, or a read through
    one of them would take what another forward that doesn't hold gave."""
    same: dict[ir.Value, ir.Value]
    locals_: dict[Binding_, ir.Value]
    fields: dict[Field, frozenset[ir.Value]]

    def copy(self) -> "_Known":
        return _Known(dict(self.same), dict(self.locals_), dict(self.fields))

    def first(self, value: ir.Value) -> ir.Value:
        return self.same.get(value, value)

    def members(self, first: ir.Value) -> frozenset[ir.Value]:
        if first not in self.same:
            return frozenset({first})
        return frozenset(value for value, named in self.same.items() if named == first)

    def mentioned(self) -> set[ir.Value]:
        found = set(self.same)
        found.update(self.locals_.values())
        found.update(owner for owner, _ in self.fields)
        for values in self.fields.values():
            found.update(values)
        return found

    def rename(self, old: ir.Value, new: ir.Value) -> None:
        """Names old's set by new, which a value it took or lost makes its first."""
        for value, named in self.same.items():
            if named == old:
                self.same[value] = new
        for local, value in self.locals_.items():
            if value == old:
                self.locals_[local] = new
        for field in [field for field in self.fields if field[0] == old]:
            self.fields[new, field[1]] = self.fields.pop(field)
        for field, values in self.fields.items():
            if old in values:
                self.fields[field] = values - {old} | {new}

    def join(self, value: ir.Value, other: ir.Value) -> None:
        """Puts value, which nothing knows of yet, in other's set."""
        first = self.first(other)
        self.same.setdefault(first, first)
        if _order(first) < _order(value):
            self.same[value] = first
            return
        self.rename(first, value)
        self.same[value] = value

    def forget(self, values: set[ir.Value]) -> None:
        """Forgets what is known of values, which an operation defines again."""
        for first in {self.same[value] for value in values if value in self.same}:
            members = self.members(first)
            rest = [value for value in members if value not in values]
            for value in members & values:
                del self.same[value]
            if len(rest) == 1:
                del self.same[rest[0]]
            if first in values and rest:
                self.rename(first, min(rest, key=_order))
        for local in [local for local, value in self.locals_.items() if value in values]:
            del self.locals_[local]
        for field, held in list(self.fields.items()):
            left = held - values
            if field[0] in values or not left:
                del self.fields[field]
            elif left != held:
                self.fields[field] = left


def _meet(states: list[_Known]) -> _Known:
    met, *rest = states
    if not rest:
        return met.copy()
    for other in rest:
        met = _meet_two(met, other)
    return met


def _meet_two(one: _Known, other: _Known) -> _Known:
    """What both know: two values are the same where both know them so, and a local or field is known to be a value
    where both know it to be one of a set, and the two sets share it."""
    # by the two sets a value is in, the first of the values in both
    shared: dict[tuple[ir.Value, ir.Value], ir.Value] = {}
    for value in one.same.keys() & other.same.keys():
        pair = one.same[value], other.same[value]
        least = shared.get(pair)
        if least is None or _order(value) < _order(least):
            shared[pair] = value

    def common(first: ir.Value, second: ir.Value) -> Optional[ir.Value]:
        found = shared.get((first, second))
        if found is not None:
            return found
        if first not in one.same and other.first(first) == second:
            return first
        if second not in other.same and one.first(second) == first:
            return second
        return None

    same: dict[ir.Value, ir.Value] = {}
    counts: dict[ir.Value, int] = {}
    for value in one.same.keys() & other.same.keys():
        first = shared[one.same[value], other.same[value]]
        same[value] = first
        counts[first] = counts.get(first, 0) + 1
    same = {value: first for value, first in same.items() if counts[first] > 1}
    locals_ = {}
    for local in one.locals_.keys() & other.locals_.keys():
        held = common(one.locals_[local], other.locals_[local])
        if held is not None:
            locals_[local] = held
    members: dict[ir.Value, list[ir.Value]] = {}
    for value, first in one.same.items():
        members.setdefault(first, []).append(value)
    fields = {}
    for (owner, key), values in one.fields.items():
        for named in {other.first(member) for member in members.get(owner, (owner,))}:
            there = other.fields.get((named, key))
            if there is None:
                continue
            table = common(owner, named)
            found = frozenset(both for value in values for held in there if (both := common(value, held)) is not None)
            if table is not None and found:
                fields[table, key] = found
    return _Known(same, locals_, fields)


class _Fields:
    """By point, what each field holds there on every path along the edges taken so far, through the locals and
    renamings holding its table, as the code alone says: what writes the solve finds between is not this pass's to
    know. What a point knows only shrinks as edges are taken, whichever order they come in, so the blocks an edge
    leads to settle again from what they knew."""

    def __init__(self, function: ir.Function[ir.Solved]):
        self.blocks = {block.index: block for block in function.blocks}
        self.entry = function.blocks[0].index
        self.constants = {value: constant for value, constant in function.constants.items()
                          if isinstance(constant, (bytes, int)) and not isinstance(constant, bool)}
        self.successors: dict[int, list[int]] = {index: [] for index in self.blocks}
        self.predecessors: dict[int, list[int]] = {index: [] for index in self.blocks}
        self.ins: dict[int, _Known] = {}
        self.outs: dict[int, _Known] = {}
        # the blocks to settle again, as an edge taken reached them or gave them less than they knew
        self.pending: set[int] = {self.entry}
        self.positions = {id(op): (block.index, position) for block in function.blocks
                          for position, op in enumerate(block.operations)}
        writing = {block.index: [position for position, op in enumerate(block.operations) if _writes(op)]
                   for block in function.blocks}
        self.writing = {index: positions for index, positions in writing.items() if positions}
        self.aliases = self.may_alias(function)
        # what was found over the edges taken so far, which the next edge or block settled again makes stale
        self.idom: Optional[dict[int, int]] = None
        self.forwards: dict[int, Optional[Forward]] = {}

    def may_alias(self, function: ir.Function[ir.Solved]) -> dict[ir.Value, frozenset[ir.Value]]:
        """By value, every value that some point could know is the same as it, through any of the function's code: a
        write through one of them changes what the others are known to hold, wherever it isn't known which of them is
        the same as the table written."""
        parent: dict[object, object] = {}

        def find(item: object) -> object:
            while (above := parent.get(item, item)) != item:
                parent[item] = parent.get(above, above)
                item = above
            return item

        def union(one: object, other: object) -> None:
            parent[find(one)] = find(other)
        for block in function.blocks:
            for op in block.operations:
                match op:
                    case ir.Load(result, binding) if _tracked(binding):
                        union(result, ("local", binding))
                    case ir.Store(binding, value, _) if _tracked(binding):
                        union(value, ("local", binding))
                    case ir.Alias(result, value) | ir.SetMetatable(result, value, _) | ir.Pick(result, value, 0):
                        union(result, value)
        classes: dict[object, list[ir.Value]] = {}
        for item in list(parent):
            if isinstance(item, ir.Value):
                classes.setdefault(find(item), []).append(item)
        aliases: dict[ir.Value, frozenset[ir.Value]] = {}
        for root, members in classes.items():
            if isinstance(root, ir.Value):
                members.append(root)
            if len(members) > 1:
                aliases.update(dict.fromkeys(members, frozenset(members)))
        return aliases

    def take(self, source: int, target: int) -> None:
        """Takes the edge from source to target too."""
        # in the code's order, which the blocks settle in
        taken = self.successors[source]
        self.successors[source] = [each for each in ir.successors(self.blocks[source].end)
                                   if each == target or each in taken]
        self.predecessors[target].append(source)
        self.idom = None
        self.forwards.clear()
        if source in self.outs:
            self.pending.add(target)

    def forward(self, op: ir.LoadIndex[ir.Solved]) -> Optional[Forward]:
        """The forward of a read the edges taken so far reach, if it takes an earlier access's value."""
        index, position = self.positions[id(op)]
        self.run(index)
        found = self.forwards.get(id(op), ...)
        if found is not ...:
            return found
        found = self.find(op, index, position)
        self.forwards[id(op)] = found
        return found

    def find(self, op: ir.LoadIndex[ir.Solved], index: int, position: int) -> Optional[Forward]:
        if op.key not in self.constants:
            return None
        known = self.ins[index].copy()
        mentioned = known.mentioned()
        for before in self.blocks[index].operations[:position]:
            self.step(before, known, mentioned)
        # what the read defines is what it was in a loop's last run, which says nothing of what it finds now
        known.forget(set(ir.results(op)))
        key = self.constants[op.key]
        owner = known.first(op.owner)
        held = known.fields.get((owner, key))
        if held is None:
            return None
        values = frozenset(value for first in held for value in known.members(first))
        if self.idom is None:
            self.idom = _dominators(self.entry, self.successors)
        definition = _nearest(self.blocks, self.constants, self.idom, index, position, key, known.members(owner),
                              values)
        if definition is None:
            return None
        between = _between(self.successors, self.predecessors, self.positions[id(definition)], (index, position),
                           self.writing)
        return Forward(op, definition, owner, key, tuple(self.blocks[block].operations[at] for block, at in between))

    def step(self, op: ir.Operation[ir.Solved], known: _Known, mentioned: set[ir.Value]) -> None:
        """Steps the state over the operation in place: a block runs on a copy of its own, as copying every field
        known at each operation of a long block would take time growing with its square."""
        # in a loop an operation defines its results again, so what was known of their last values no longer holds
        defined = set(ir.results(op))
        if not mentioned.isdisjoint(defined):
            known.forget(defined)
        match op:
            case ir.Load(result, binding) if _tracked(binding):
                if binding in known.locals_:
                    known.join(result, known.locals_[binding])
                else:
                    known.locals_[binding] = result
            case ir.Store(binding, value, _) if _tracked(binding):
                known.locals_[binding] = known.first(value)
            case ir.Alias(result, value) | ir.SetMetatable(result, value, _) | ir.Pick(result, value, 0):
                known.join(result, value)
            case ir.LoadIndex(result, owner, key, _) if key in self.constants:
                field = known.first(owner), self.constants[key]
                known.fields[field] = known.fields.get(field, frozenset()) | {result}
            case ir.StoreIndex(owner, key, value, _) if key in self.constants:
                table, name = known.first(owner), self.constants[key]
                # a table some point knows to be this one, which this point doesn't, may be: what the field held
                # there would otherwise be known here but not there, where more is known
                aliases = self.aliases.get(table, frozenset())
                # a local stored to again and again gathers many values, while few fields are known at most points
                if len(aliases) <= len(known.fields):
                    stale = [(alias, name) for alias in aliases if alias != table and (alias, name) in known.fields]
                else:
                    stale = [field for field in known.fields
                             if field[1] == name and field[0] != table and field[0] in aliases]
                for field in stale:
                    del known.fields[field]
                known.fields[table, name] = frozenset({known.first(value)})

    def run(self, goal: int) -> None:
        """Settles goal, and with it the blocks before it that the edges taken since reach or that start from less
        for them. The blocks after it wait for a read in them: until then, more edges taken would only change them
        again."""
        pending = self.pending
        if not pending:
            return
        before = self.reaching(goal)
        if before.isdisjoint(pending):
            return
        ins, outs, blocks, successors = self.ins, self.outs, self.blocks, self.successors
        # a block settled before its predecessors that don't loop back to it would only settle again
        order = _reverse_postorder(self.entry, successors)
        number = {index: position for position, index in enumerate(order)}
        queue = [number[index] for index in pending & before]
        heapq.heapify(queue)
        changed = False
        while queue:
            index = order[heapq.heappop(queue)]
            pending.remove(index)
            incoming = [outs[p] for p in self.predecessors[index] if p in outs]
            if index == self.entry:
                incoming.append(_Known({}, {}, {}))
            if index in ins:
                incoming.append(ins[index])
            known = _meet(incoming)
            if ins.get(index) == known and index in outs:
                continue
            ins[index] = known
            changed = True
            mentioned = known.mentioned()
            known = known.copy()
            for op in blocks[index].operations:
                self.step(op, known, mentioned)
            if outs.get(index) == known:
                continue
            outs[index] = known
            for target in successors[index]:
                if target in pending:
                    continue
                pending.add(target)
                if target in before:
                    heapq.heappush(queue, number[target])
        if changed:
            self.forwards.clear()

    def reaching(self, goal: int) -> set[int]:
        """goal and the blocks with a path to it along the edges taken."""
        found = {goal}
        stack = [goal]
        while stack:
            for predecessor in self.predecessors[stack.pop()]:
                if predecessor not in found:
                    found.add(predecessor)
                    stack.append(predecessor)
        return found


def _reverse_postorder(entry: int, successors: Mapping[int, list[int]]) -> list[int]:
    """The blocks reached from the entry, each after every block before it on a path that doesn't loop."""
    order: list[int] = []
    seen = {entry}
    stack = [(entry, iter(successors[entry]))]
    while stack:
        index, rest = stack[-1]
        successor = next((s for s in rest if s not in seen), None)
        if successor is None:
            stack.pop()
            order.append(index)
            continue
        seen.add(successor)
        stack.append((successor, iter(successors[successor])))
    order.reverse()
    return order


def _dominators(entry: int, successors: Mapping[int, list[int]]) -> dict[int, int]:
    """By block reached from the entry, its immediate dominator; the entry's is itself (Cooper, Harvey and Kennedy)."""
    order = _reverse_postorder(entry, successors)
    number = {index: position for position, index in enumerate(order)}
    predecessors: dict[int, list[int]] = {index: [] for index in order}
    for index in order:
        for successor in successors[index]:
            predecessors[successor].append(index)
    idom = {entry: entry}

    def intersect(left: int, right: int) -> int:
        while left != right:
            while number[left] > number[right]:
                left = idom[left]
            while number[right] > number[left]:
                right = idom[right]
        return left
    changed = True
    while changed:
        changed = False
        for index in order[1:]:
            done = [p for p in predecessors[index] if p in idom]
            found = done[0]
            for other in done[1:]:
                found = intersect(other, found)
            if idom.get(index) != found:
                idom[index] = found
                changed = True
    return idom


def _between(successors: Mapping[int, list[int]], predecessors: Mapping[int, list[int]], start: tuple[int, int],
             end: tuple[int, int], writing: Mapping[int, list[int]]) -> list[tuple[int, int]]:
    """The positions of writing operations (by block, their positions) on a path from the operation at start to the
    one at end that doesn't run the one at start again."""
    (first, at), (last, to) = start, end
    # forwards from start: its block's rest, and every block reached past it, but for its own block's head
    ahead: set[int] = set()
    pending = list(successors[first])
    while pending:
        index = pending.pop()
        if index in ahead:
            continue
        ahead.add(index)
        if index != first:
            pending.extend(successors[index])
    # backwards from end, stopping at start
    if first == last and at < to:
        return [(first, p) for p in writing.get(first, ()) if at < p < to]
    behind: set[int] = set()
    pending = list(predecessors[last])
    while pending:
        index = pending.pop()
        if index in behind:
            continue
        behind.add(index)
        if index != first:
            pending.extend(predecessors[index])
    found = []
    for index, positions in writing.items():
        for position in positions:
            forward = index in ahead and (index != first or position < at) or index == first and position > at
            backward = index in behind and (index != first or position > at) or index == last and position < to
            if forward and backward:
                found.append((index, position))
    return found


def field_forwards(function: ir.Function[ir.Solved], taken: Iterable[tuple[int, int]]) -> dict[ir.Value, Forward]:
    """By result, each read of a field by a constant key that takes an earlier access's value while nothing between
    them writes the field, on the paths along the edges taken."""
    fields = _Fields(function)
    for source, target in taken:
        fields.take(source, target)
    return {op.result: forward for block in function.blocks for op in block.operations
            if isinstance(op, ir.LoadIndex) and (forward := fields.forward(op)) is not None}


def _nearest(blocks: Mapping[int, ir.Block[ir.Solved]], constants: Mapping[ir.Value, bytes | int],
             idom: Mapping[int, int], index: int, position: int, key: bytes | int, owners: frozenset[ir.Value],
             held: frozenset[ir.Value]) -> Optional[Access]:
    """The access nearest the read at position of block index that every path to it goes through and that gave the
    field of a table among owners a value among held: a store of it, or a read finding it. Paths can each give the
    field the same value by an access of their own, with none that all go through."""
    while True:
        for op in reversed(blocks[index].operations[:position]):
            match op:
                case ir.StoreIndex(owner, name, value, _) if value in held:
                    pass
                case ir.LoadIndex(value, owner, name, _) if value in held:
                    pass
                case _:
                    continue
            if owner in owners and constants.get(name) == key:
                return op
        if idom[index] == index:
            return None
        index = idom[index]
        position = len(blocks[index].operations)


class _Written:
    """What an operation may write: anything, after code the solve doesn't follow, or the keys of tables of sites,
    EscapedTables.ALL among them for every escaped table."""

    def __init__(self) -> None:
        self.anything = False
        self.writes: dict[int | EscapedTables, set[Key]] = {}

    def write(self, sites: Iterable[int | EscapedTables], keys: Iterable[Key]) -> None:
        keys = frozenset(keys)
        for site in sites:
            self.writes.setdefault(site, set()).update(keys)

    def take(self, other: "_Written") -> None:
        self.anything |= other.anything
        for site, keys in other.writes.items():
            self.writes.setdefault(site, set()).update(keys)

    def hits(self, sites: Collection[int], key: bytes | int, escaped: AbstractSet[int]) -> bool:
        """Whether a write can be to the tables of sites under key, escaped the sites of the escaped tables."""
        if self.anything:
            return True
        single = frozenset({key})
        through = self.writes.get(EscapedTables.ALL)
        if through is not None and overlaps(frozenset(through), single) and not escaped.isdisjoint(sites):
            return True
        return any(overlaps(frozenset(written), single) for site in sites
                   if (written := self.writes.get(site)) is not None)


class FieldForwarding:
    """The solve's side of field forwarding: each read field_forwards finds over the edges the solve took so far takes
    its definition's value as the solve reaches it, and what reading the table finds as well once the solve at rest
    finds the forward doesn't hold: an edge it took since leaves the field unknown there, the table's metatables can
    take one of the two accesses past its own field, or an operation between them can write the field. The solve only
    takes more edges and finds more, so a forward only ever stops holding, and the read only gains values; a path
    taken since can make a read nearer it the field's definition, whose value the read then takes as well."""

    def __init__(self, solver: "_Solver", forwarding: Forwarding):
        from . import valueflow
        self.vf = valueflow
        self.solver, self.mode = solver, forwarding
        # by function, the fields known over the edges any of its contexts took
        self.analyses: dict[int, _Fields] = {}
        # by function and read, the read, and its forward as last found, while that holds
        self.loads: dict[tuple[int, ir.Value], ir.LoadIndex[ir.Solved]] = {}
        self.forwards: dict[tuple[int, ir.Value], Forward] = {}
        # the forwards found not to hold, by function and read
        self.dropped: set[tuple[int, ir.Value]] = set()
        # by function and read, each context's node of what reading the table finds and the read's own
        self.reads: dict[tuple[int, ir.Value], list[tuple["Context", NodeId, NodeId]]] = {}
        self.contexts: dict[int, list["Context"]] = {}
        # by function, the operations the solve ran in any of its contexts
        self.ran = solver.ran
        self.code: dict[int, _Code] = {}

    def code_of(self, function: int) -> "_Code":
        code = self.code.get(function)
        if code is None:
            code = self.code[function] = _Code(self.solver.functions[function])
        return code

    def running(self, context: "Context") -> None:
        self.contexts.setdefault(context.function, []).append(context)

    def edge_taken(self, function: int, source: int, target: int) -> None:
        """A context of function took the edge from source to target, the first to."""
        analysis = self.analyses.get(function)
        if analysis is not None:
            analysis.take(source, target)

    def found(self, function: int, op: ir.LoadIndex[ir.Solved]) -> Optional[Forward]:
        """The forward of a read of function's over the edges its contexts took so far."""
        analysis = self.analyses.get(function)
        if analysis is None:
            analysis = self.analyses[function] = _Fields(self.solver.functions[function])
            for source, target in self.solver.taken.get(function, ()):
                analysis.take(source, target)
        return analysis.forward(op)

    def target(self, context: "Context", op: ir.LoadIndex[ir.Solved]) -> NodeId:
        """The node a context's read puts what it finds in the table: its own, but for a forwarded read, whose own
        takes its definition's value."""
        solver = self.solver
        result = solver.v(context, op.result)
        key = context.function, op.result
        if self.mode == Forwarding.NONE or key in self.dropped:
            return result
        forward = self.forwards.get(key)
        if forward is None:
            # the edges this context took to reach the read are among those the forward is found over
            forward = self.found(context.function, op)
            if forward is None:
                # a read some context reached unforwarded stays so: more edges only forward fewer reads
                self.dropped.add(key)
                return result
            self.loads[key] = op
            self.forwards[key] = forward
        found = solver.nodes.forwarded[context, op.result]
        solver.edge(solver.v(context, forward.value), result)
        self.reads.setdefault(key, []).append((context, found, result))
        return found

    def release(self) -> None:
        vars(self).clear()

    def forwarded(self) -> dict[int, dict[ir.Value, ForwardedRead]]:
        """By function and read, each read the solve reached whose forward holds."""
        found: dict[int, dict[ir.Value, ForwardedRead]] = {}
        for function, result in self.reads:
            if (function, result) in self.dropped:
                continue
            forward = self.forwards[function, result]
            found.setdefault(function, {})[result] = ForwardedRead(forward.value, forward.load.owner)
        return found

    def check(self) -> bool:
        """Drops the forwards that don't hold in what the solve found so far, whose reads then take what reading
        their tables finds, and gives a read a nearer definition's value where the edges taken since make one its
        definition; whether it changed any."""
        changed = False
        for key in list(self.reads):
            if key in self.dropped:
                continue
            forward = self.found(key[0], self.loads[key])
            if forward is None:
                self.drop(key)
                changed = True
                continue
            if forward.value != self.forwards[key].value:
                for context, _, result in self.reads[key]:
                    self.solver.edge(self.solver.v(context, forward.value), result)
                changed = True
            self.forwards[key] = forward
        found = _Round(self)
        privacy = _Privacy(found)
        dropping = True
        while dropping:
            dropping = False
            for key in self.reads:
                if key in self.dropped or found.holds(key[0], self.forwards[key], privacy):
                    continue
                self.drop(key)
                dropping = changed = True
        return changed

    def drop(self, key: tuple[int, ir.Value]) -> None:
        self.dropped.add(key)
        for _, read, result in self.reads[key]:
            self.solver.edge(read, result)

    def holding(self, key: tuple[int, ir.Value]) -> bool:
        return key in self.reads and key not in self.dropped


class _Round:
    """What a check of the forwards reads of the solve as it is, each part found once."""

    def __init__(self, forwarding: FieldForwarding):
        self.forwarding, self.solver, self.vf = forwarding, forwarding.solver, forwarding.vf
        self.plain_sites: dict[int, bool] = {}
        self.kills: dict[tuple[int, int], _Written] = {}
        self.unfollowed_writes: dict[int, _Written] = {}
        # by function, the loop of each call that starts one
        self.call_loops: dict[int, dict[ir.Value, int]] = {}
        self.defined: Optional[frozenset[str]] = None

    def held(self, node: Optional[NodeId]) -> frozenset["AbstractValue"]:
        return self.solver.held(node) if node is not None else frozenset()

    def value(self, function: int, value: ir.Value) -> frozenset["AbstractValue"]:
        return self.solver.decode(self.solver.function_bits(function, value))

    def items(self, key: tuple[object, ...]) -> frozenset[object]:
        graph = self.solver.effect_graph.graph
        node = graph.ids.get(key)
        return graph.held(node) if node is not None else frozenset()

    def contexts(self, function: int) -> list["Context"]:
        retired = self.solver.retired
        return [context for context in self.forwarding.contexts.get(function, ()) if context not in retired]

    def site(self, value: "AbstractValue") -> int:
        assert isinstance(value, self.vf.Table)
        site: int = value.site
        return self.solver.constructors.get(site, site)

    def sites(self, values: Iterable["AbstractValue"]) -> set[int]:
        return {self.site(value) for value in values if isinstance(value, self.vf.Table)}

    def plain(self, site: int) -> bool:
        """Whether no metatable of site's tables can take an access past their own fields."""
        found = self.plain_sites.get(site)
        if found is None:
            nil, nodes = self.vf.NIL_VALUE, self.solver.nodes
            found = self.plain_sites[site] = all(
                self.held(nodes.field.get((meta.site, b"__index")))
                | self.held(nodes.field.get((meta.site, b"__newindex")))
                | self.held(nodes.strings.get(meta.site)) <= nil
                for meta in self.held(nodes.meta.get(site)) if isinstance(meta, self.vf.Table))
        return found

    def holds(self, function: int, forward: Forward, privacy: "_Privacy") -> bool:
        vf = self.vf
        definition, load = forward.definition, forward.load
        owners = self.value(function, definition.owner) | self.value(function, load.owner)
        # a string's field is a piece of it, which the runtime lends from a ring that later reads overwrite
        if any(isinstance(value, vf.Str) or value == vf.Primitive.STRING for value in owners):
            return False
        # whatever else the tables can be fails to index, so where both accesses went through they were on tables
        if not all(self.plain(value.site) for value in owners if isinstance(value, vf.Table)):
            # metatables with __index but no __newindex leave what is written to the table there, and a read of a
            # key the table holds a value other than nil under finds it there without asking __index
            if isinstance(definition, ir.StoreIndex) and definition.mode == ir.IndexMode.LUA \
                    and self.redirects(function, definition):
                return False
            if isinstance(definition, ir.LoadIndex) and definition.mode == ir.IndexMode.LUA \
                    and not self.forwarding.holding((function, definition.result)):
                return False
            if load.mode == ir.IndexMode.LUA and vf.Primitive.NIL in self.value(function, forward.value):
                return False
        sites = self.sites(self.value(function, forward.root))
        escaped = self.solver.effect_graph.escaped_sites()
        # what the solve never ran writes nothing
        ran = self.forwarding.ran.get(function, {})
        private: Optional[frozenset[ir.Value]] = None
        for op in forward.between:
            if id(op) not in ran or not self.kill(function, op).hits(sites, forward.key, escaped):
                continue
            if private is None:
                private = privacy.private(function, forward.root)
            # a write through another table of the root's sites can't be to a table only the function's own values
            # ever held, unless it is handed one of them
            if private and private.isdisjoint(ir.operands(op)):
                continue
            return False
        return True

    def handlers(self, function: int, name: bytes, access: tuple[str, int | ir.Value]) -> frozenset["AbstractValue"]:
        """What the chains of an access's tables call or go on to under its metamethod name, in the function's
        contexts."""
        found: frozenset["AbstractValue"] = frozenset()
        family = self.solver.access_handlers(name)
        for context in self.contexts(function):
            found |= self.held(family.get((access[0], context, access[1])))
        return found

    def redirects(self, function: int, op: ir.StoreIndex[ir.Solved]) -> bool:
        return any(self.vf._functions(handler) or isinstance(handler, self.vf.Table)
                   for handler in self.handlers(function, b"__newindex", ("store", id(op))))

    def invokes(self, function: int, name: bytes, access: tuple[str, int | ir.Value]) -> bool:
        return any(map(self.vf._functions, self.handlers(function, name, access)))

    def keys(self, function: int, key: ir.Value) -> frozenset[Key]:
        """The keys a write by key writes, as TableWrites.keys tells them."""
        constant = self.solver.functions[function].constants.get(key)
        if isinstance(constant, (bytes, int)) and not isinstance(constant, bool):
            return frozenset({constant})
        vf = self.vf
        found: set[Key] = set()
        for held in self.value(function, key):
            if isinstance(held, vf.Str):
                found.add(held.value)
            elif held == vf.Primitive.NUMBER or isinstance(held, vf.Num):
                found.add(KeyClass.NUMBERS)
            elif held == vf.Primitive.STRING:
                found.add(KeyClass.STRINGS)
            else:
                # a computed string can equal any name, and other keys aren't told apart from each other
                return frozenset({KeyClass.ANY})
        return frozenset(found)

    def written(self, written: _Written, key: tuple[object, ...]) -> None:
        """written takes the writes an item node of the effect graph holds."""
        for item in self.items(key):
            if isinstance(item, WriteItem):
                written.write((item.site,), (item.key,))

    def may_define(self, name: str) -> bool:
        """Whether some table's metatable may hold a function or table under name (TypeSummaries.may_define)."""
        if self.defined is None:
            self.defined = self.solver.defined_metamethods()
        return name in self.defined

    def calls_back(self, name: str) -> bool:
        match self.solver.facts[name].calls:
            case Calls.NEVER:
                return False
            case Calls.EQUALITY:
                return self.may_define("__eq")
            case Calls.ITERATION:
                metamethod = ir.IteratorKind[name.upper()].metamethod
                return metamethod is not None and self.may_define(metamethod.decode())
            case Calls.TOSTR:
                return self.solver.tostr_replaced()
        return True

    def builtin(self, function: int, result: ir.Value, name: str, arguments: Optional[ir.Arguments],
                written: _Written, followed: bool) -> None:
        """What a builtin called with arguments writes (TableWrites.builtin)."""
        facts = self.solver.facts[name]
        if name in ir.EACH_WALKS:
            # a call the solve found to be foreach's loop in every context is that loop, which compiling makes of
            # its step and the call its body makes, each an operation of its own
            if self.looped(function, result):
                return
            # the functions foreach calls are followed as the solve calls them, which a call running the function
            # meets as their own items; the call itself doesn't hold them. Its step compares with __eq (stepped)
            written.anything |= followed or any(map(self.vf._callable, self.each_equality(function, result)))
        elif self.calls_back(name) or facts.suspends:
            written.anything = True
        if not builtin_tables(facts).table_writes:
            return
        if arguments is None or not arguments.prefix:
            # a table among a call's results could be any the cart holds
            written.anything = True
            return
        if name == "rawset":
            # rawset writes the one key its second argument names
            keys = self.keys(function, arguments.prefix[1]) if len(arguments.prefix) > 1 \
                else frozenset({KeyClass.ANY})
        else:
            keys = frozenset({KeyClass.NUMBERS if facts.array_writes else KeyClass.ANY})
        written.write(self.sites(self.value(function, arguments.prefix[0])), keys)

    def callees(self, function: int, op: ir.Operation[ir.Solved]) \
            -> Optional[tuple[frozenset["AbstractValue"], Optional[ir.Arguments]]]:
        """What an operation calls and passes it, if it calls anything."""
        vf = self.vf
        match op:
            case ir.Call(_, ir.Direct(callee), arguments):
                return frozenset({vf.Fn(callee)}), arguments
            case ir.Call(_, ir.Builtin(name), arguments):
                return frozenset({vf.Native(name)}), arguments
            case ir.Call(_, ir.Indirect(value), arguments):
                return self.value(function, value), arguments
            case ir.Call(result, ir.Method(), arguments):
                return self.held(self.solver.nodes.method.get((function, result))), arguments
            case ir.Compute(result):
                return self.held(self.solver.nodes.operator.get((function, result))), op.handler_arguments()
            case ir.IterationStep():
                # a step calls its function once the solve found its loop is no builtin's (step_iteration)
                walks = self.held(self.solver.nodes.loop_walks.get((function, op.loop)))
                start = self.solver.starts[function, op.start]
                # a call's loop that is no builtin's is the call itself, which makes all of it (walked)
                if len(walks) <= 1 and vf.CALLING not in walks or start.origin == ir.IterationOrigin.CALL:
                    return None
                return self.value(function, start.function), ir.Arguments((start.invariant, op.control))
        return None

    def local(self, function: int, op: ir.Operation[ir.Solved], followed: bool) -> _Written:
        """What an operation writes but through the cart functions it calls: what the solve doesn't follow
        (TableWrites.not_followed), and with followed what it writes itself as well."""
        vf = self.vf
        written = _Written()
        match op:
            case ir.StoreIndex(_, key, _, _, slot):
                for handler in self.handlers(function, b"__newindex", ("store", id(op))):
                    if vf._functions(handler):
                        written.anything = True
                    elif isinstance(handler, vf.Table):
                        written.write((self.site(handler),), self.keys(function, key))
                # a constructor filling the table it builds changes no table anything else can know of
                if followed and slot is None:
                    self.written(written, ("op writes", function, id(op)))
            case ir.LoadIndex(result):
                written.anything = self.invokes(function, b"__index", ("load", result))
            case ir.Store(GlobalRef(name)) if followed:
                # the globals are the global table's fields, which a read through an __index chain can find
                globals_site = self.solver.constructors.get(vf.GLOBALS, vf.GLOBALS)
                written.write((globals_site,), (p8scii.encode(name),))
            case ir.FoldedAllocate() | ir.Append() | ir.AppendResults() if followed:
                self.written(written, ("op writes", function, id(op)))
            case ir.IterationStart(result):
                written.anything = any(self.iteration_calls(function, step) for step in self.steps(function, result))
            case ir.IterationStep():
                written.anything = self.iteration_calls(function, op)
        if isinstance(op, ir.Call) and isinstance(op.target, ir.Method):
            written.anything |= self.invokes(function, b"__index", ("call", op.result))
        called = self.callees(function, op)
        if called is None:
            return written
        values, arguments = called
        if isinstance(op, ir.Compute) and values and arguments is None:
            written.anything = True
        written.anything |= any(isinstance(value, (vf.Table, vf.Iterator)) for value in values)
        for value in values:
            if isinstance(value, vf.Native):
                own = _Written()
                self.builtin(function, ir.results(op)[0], value.name, arguments, own, followed)
                written.anything |= own.anything
                if followed:
                    written.take(own)
        return written

    def looped(self, function: int, call: ir.Value) -> bool:
        """Whether a call is the start of a builtin's loop in every context of the function (ValueFlow.walk)."""
        loops = self.call_loops.get(function)
        if loops is None:
            loops = self.call_loops[function] = {
                op.call: op.loop for op in self.forwarding.ran.get(function, {}).values()
                if isinstance(op, ir.IterationStart) and op.origin == ir.IterationOrigin.CALL and op.call is not None}
        loop = loops.get(call)
        if loop is None:
            return False
        walks = self.held(self.solver.nodes.loop_walks.get((function, loop)))
        return len(walks) == 1 and all(isinstance(walk, self.vf.Walking) and walk.kind is not None for walk in walks)

    def each_equality(self, function: int, result: ir.Value) -> frozenset["AbstractValue"]:
        found: frozenset["AbstractValue"] = frozenset()
        for context in self.contexts(function):
            found |= self.held(self.solver.nodes.eq_handlers.get(("step", "call", context, result)))
        return found

    def iteration_calls(self, function: int, step: ir.IterationStep[ir.Solved]) -> bool:
        """Whether a loop's step runs code of the cart's: what __pairs or __ipairs gave where they take the loop
        over, or the __eq all() compares elements with."""
        found: frozenset["AbstractValue"] = frozenset()
        # all() compares only where its step may find an element equal to the last one (IteratorNext)
        walks = self.held(self.solver.nodes.loop_walks.get((function, step.loop)))
        equality = step.may_equal and self.vf.Walking(ir.IteratorKind.ALL) in walks
        for context in self.contexts(function):
            found |= self.held(self.solver.nodes.custom_handlers.get(("custom", context, step.result)))
            if equality:
                found |= self.held(self.solver.nodes.eq_handlers.get(("step", "iterator", context, step.result)))
        return any(map(self.vf._callable, found))

    def steps(self, function: int, start: ir.Value) -> list[ir.IterationStep[ir.Solved]]:
        return [op for op in self.forwarding.ran.get(function, {}).values()
                if isinstance(op, ir.IterationStep) and op.start == start]

    def unfollowed(self, function: int) -> _Written:
        """What a function's code writes that the solve doesn't follow, which a call running it writes too."""
        found = self.unfollowed_writes.get(function)
        if found is None:
            found = self.unfollowed_writes[function] = _Written()
            for op in self.forwarding.ran.get(function, {}).values():
                found.take(self.local(function, op, followed=False))
        return found

    def kill(self, function: int, op: ir.Operation[ir.Solved]) -> _Written:
        """What an operation may write, its callees included (TableWrites.operation)."""
        found = self.kills.get((function, id(op)))
        if found is not None:
            return found
        found = self.kills[function, id(op)] = self.local(function, op, followed=True)
        called = self.callees(function, op)
        if called is None or not any(isinstance(value, self.vf.Fn) for value in called[0]):
            return found
        result = ir.results(op)[0]
        for item in self.items((CALL_OUTWARD, function, result)):
            if isinstance(item, Running):
                found.take(self.unfollowed(item.function))
            elif isinstance(item, WriteItem):
                found.write((item.site,), (item.key,))
        arguments = called[1]
        for index in range(len(arguments.prefix) if arguments is not None else 0):
            self.written(found, ("written", function, ("call", result, index)))
        return found


class _Code:
    """A function's code as privacy reads it: where each value is defined and used, and the values its plain locals
    are given and give back."""

    def __init__(self, function: ir.Function[ir.Solved]):
        self.function = function
        self.defined: dict[ir.Value, ir.Operation[ir.Solved]] = {}
        self.uses: dict[ir.Value, list[ir.Operation[ir.Solved] | ir.Terminator]] = {}
        self.loads: dict[Var, list[ir.Value]] = {}
        self.stores: dict[Var, list[ir.Value]] = {}
        self.returns: list[ir.Return] = []
        for block in function.blocks:
            for op in block.operations:
                for result in ir.results(op):
                    self.defined[result] = op
                for value in dict.fromkeys(ir.operands(op)):
                    self.uses.setdefault(value, []).append(op)
                match op:
                    case ir.Load(result, LocalRef(var)) if not var.boxed:
                        self.loads.setdefault(var, []).append(result)
                    case ir.Store(LocalRef(var), value, _) if not var.boxed:
                        self.stores.setdefault(var, []).append(value)
            for value in dict.fromkeys(ir.operands(block.end)):
                self.uses.setdefault(value, []).append(block.end)
            if isinstance(block.end, ir.Return):
                self.returns.append(block.end)
        self.params = {param.var for param in function.params}


class Returning(Enum):
    """What a function returning the table does to it."""
    # the caller gets it once the function's frame is done, so nothing the frame runs can have reached it that way
    ENDS = "ends"
    # the caller gets it as the call's result, which it can keep anywhere
    ESCAPES = "escapes"


class _Privacy:
    """Which tables only a function's own values ever hold: tables it builds, or that every function a call reaches
    builds and hands back that way, which nothing stores, captures, or hands to code that may keep them. No other
    table, global or closure can reach such a table, so code writing through anything but those values writes some
    other table, whatever the sites. What the solve runs and reaches only grows, so a table only stops being private
    as it does: this is found again from the solve as it is, at each check. Functions calling one another are
    assumed to keep what they are handed private until found otherwise, the largest answer that holds."""

    def __init__(self, round_: "_Round"):
        self.round = round_
        self.vf = round_.vf
        # by summary, whether it holds: ("fresh", function) for a function handing back only private tables,
        # ("kept", function, index) for one keeping the parameter at index to its own values
        self.summaries: dict[tuple[object, ...], bool] = {}
        self.assuming: set[tuple[object, ...]] = set()
        self.assumed: set[tuple[object, ...]] = set()
        self.refuted = False

    def private(self, function: int, root: ir.Value) -> frozenset[ir.Value]:
        """The values of function's that may hold root's tables, where those tables are private; empty if not."""
        while True:
            self.refuted = False
            found = self.found(function, root)
            if not self.refuted:
                return found
            # what was found assuming a summary that turned out not to hold is found again without it
            self.summaries = {key: holds for key, holds in self.summaries.items() if not holds}

    def found(self, function: int, root: ir.Value) -> frozenset[ir.Value]:
        seeds = self.origins(function, root, set())
        if not seeds:
            return frozenset()
        held = self.holders(function, seeds, Returning.ENDS)
        return held if held is not None else frozenset()

    def summary(self, key: tuple[object, ...], find: Callable[[], bool]) -> bool:
        found = self.summaries.get(key)
        if found is not None:
            if key in self.assuming:
                self.assumed.add(key)
            return found
        self.summaries[key] = True
        self.assuming.add(key)
        holds = find()
        self.assuming.discard(key)
        self.summaries[key] = holds
        if not holds and key in self.assumed:
            self.refuted = True
        self.assumed.discard(key)
        return holds

    def fresh(self, callee: int) -> bool:
        """Whether every table a function hands back is private to it until it returns."""
        def find() -> bool:
            code = self.round.forwarding.code_of(callee)
            seeds: set[ir.Value] = set()
            for end in code.returns:
                for value in end.values.values():
                    found = self.origins(callee, value, set())
                    if found is None:
                        return False
                    seeds.update(found)
            return self.holders(callee, frozenset(seeds), Returning.ENDS) is not None
        return self.summary(("fresh", callee), find)

    def kept(self, callee: int, index: int) -> bool:
        """Whether a function keeps what it is passed at index to its own values, handing it back to nothing."""
        def find() -> bool:
            function = self.round.solver.functions[callee]
            if index >= len(function.params):
                return not function.variadic
            var = function.params[index].var
            if var.boxed:
                return False
            loads = self.round.forwarding.code_of(callee).loads.get(var, [])
            return self.holders(callee, frozenset(loads), Returning.ESCAPES) is not None
        return self.summary(("kept", callee, index), find)

    def calls_fresh(self, function: int, op: ir.Call[ir.Solved]) -> bool:
        called = self.round.callees(function, op)
        assert called is not None
        for value in called[0]:
            if isinstance(value, self.vf.Fn):
                if not self.fresh(value.function):
                    return False
            elif self.vf._callable(value):
                return False
        return True

    def origins(self, function: int, value: ir.Value, seen: set[ir.Value]) -> Optional[frozenset[ir.Value]]:
        """The values building or handed back the tables value can hold, where each is private to function from
        where it is made; None if value can hold any other table."""
        if value in seen or not any(isinstance(each, self.vf.Table) for each in self.round.value(function, value)):
            return frozenset()
        seen.add(value)
        code = self.round.forwarding.code_of(function)
        op = code.defined.get(value)
        sources: Iterable[ir.Value]
        match op:
            case ir.Allocate():
                return frozenset({value})
            case ir.Call() if self.calls_fresh(function, op):
                return frozenset({value})
            case ir.Alias(_, source) | ir.Pick(_, source, _) | ir.SetMetatable(_, source, _):
                return self.origins(function, source, seen)
            case ir.Phi(_, incoming):
                sources = [source for _, source in incoming]
            case ir.Load(_, LocalRef(var)) if not var.boxed and var not in code.params:
                sources = code.stores.get(var, [])
            case _:
                return None
        found: set[ir.Value] = set()
        for source in sources:
            each = self.origins(function, source, seen)
            if each is None:
                return None
            found.update(each)
        return frozenset(found)

    def holders(self, function: int, seeds: frozenset[ir.Value], returning: Returning) \
            -> Optional[frozenset[ir.Value]]:
        """Every value of function's that can hold what seeds hold, where nothing the solve ran of it lets any other
        table, global, closure or code that may keep it reach one of those tables; None where something can."""
        code = self.round.forwarding.code_of(function)
        ran = self.round.forwarding.ran.get(function, {})
        held = set(seeds)
        pending = sorted(seeds, key=_order)
        while pending:
            value = pending.pop()
            for use in code.uses.get(value, ()):
                if isinstance(use, ir.Return):
                    if returning == Returning.ESCAPES:
                        return None
                    continue
                if isinstance(use, (ir.Jump, ir.Branch, ir.Unreachable)):
                    continue
                if id(use) not in ran:
                    continue
                given = self.gives(function, use, value, held, code)
                if given is None:
                    return None
                for each in given:
                    if each not in held:
                        held.add(each)
                        pending.append(each)
        return frozenset(held)

    def gives(self, function: int, op: ir.Operation[ir.Solved], value: ir.Value, held: set[ir.Value],
              code: _Code) -> Optional[Iterable[ir.Value]]:
        """The values an operation using value makes hold its table as well, None if it lets anything else reach
        it."""
        round_ = self.round
        match op:
            case ir.Alias(result) | ir.Pick(result) | ir.Phi(result):
                return (result,)
            case ir.SetMetatable(result, _, metatable) if metatable not in held:
                return (result,)
            case ir.Store(LocalRef(var), _, _) if not var.boxed:
                return code.loads.get(var, [])
            case ir.LoadIndex(result, _, key, _) if key not in held:
                if round_.invokes(function, b"__index", ("load", result)):
                    return None
                return ()
            case ir.StoreIndex(_, key, stored, _) if key not in held and stored not in held:
                handlers = round_.handlers(function, b"__newindex", ("store", id(op)))
                if any(map(self.vf._functions, handlers)):
                    return None
                return ()
            case ir.Append(_, stored, position, arguments) if stored not in held and position not in held \
                    and (arguments is None or held.isdisjoint(arguments.values())):
                return ()
            case ir.AppendResults(_, _, bundle) if bundle not in held:
                return ()
            case ir.Call():
                return self.passes(function, op, held)
        return None

    def passes(self, function: int, op: ir.Call[ir.Solved], held: set[ir.Value]) -> Optional[Iterable[ir.Value]]:
        """What a call handed one of the tables does with it: nothing else reaches it where every function the call
        reaches keeps the parameter it takes it as."""
        round_ = self.round
        target, arguments = op.target, op.arguments
        if isinstance(target, ir.Builtin) or arguments.tail is not None and arguments.tail in held:
            return None
        if isinstance(target, ir.Indirect) and target.value in held:
            return None
        if isinstance(target, ir.Method) and round_.invokes(function, b"__index", ("call", op.result)):
            return None
        called = round_.callees(function, op)
        assert called is not None
        for index, argument in enumerate(arguments.prefix):
            if argument not in held:
                continue
            for value in called[0]:
                if isinstance(value, self.vf.Fn):
                    if not self.kept(value.function, index):
                        return None
                elif isinstance(value, (self.vf.Native, self.vf.Table)):
                    return None
        return ()
