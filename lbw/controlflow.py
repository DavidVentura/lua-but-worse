from collections import deque
from collections.abc import Mapping
from dataclasses import replace
from types import MappingProxyType
from typing import Optional

from . import ir
from .lattice import Body
from .resolve import LocalRef
from .table_facts import TableFacts
from .table_writes import TableWrites, Writes, overlaps
from .valueflow import ValueFlow


def executable(function: ir.Function, flow: ValueFlow, body: Body = Body.GENERIC) -> ir.Function:
    reached, edges = flow.reached(function.index, body), flow.edges(function.index, body)
    blocks = []
    for block in function.blocks:
        if (block.index, 0) not in reached:
            continue
        operations = tuple(op for position, op in enumerate(block.operations) if (block.index, position) in reached)
        operations = tuple(replace(op, incoming=tuple((source, value) for source, value in op.incoming
                                                     if (source, block.index) in edges))
                           if isinstance(op, ir.Phi) else op for op in operations)
        end = block.end
        if (block.index, len(block.operations)) not in reached:
            end = ir.Unreachable()
        elif isinstance(end, ir.Branch):
            targets = tuple(target for target in ir.successors(end) if (block.index, target) in edges)
            if not targets:
                end = ir.Unreachable()
            elif len(set(targets)) == 1:
                end = ir.Jump(targets[0])
        blocks.append(replace(block, operations=operations, end=end))
    if not blocks:
        blocks = [ir.Block(function.blocks[0].index, (), ir.Unreachable())]
    blocks = without_unfinished_constructors(reverse_postorder(blocks))
    results = {value for block in blocks for op in block.operations for value in ir.results(op)}
    # a body of known kinds can run less than the generic one storage was planned for
    targets = {op.storage if isinstance(op, ir.Allocate) else op.result_storage
               for block in blocks for op in block.operations if isinstance(op, (ir.Allocate, ir.Call, ir.Compute))}
    return replace(function, blocks=tuple(blocks), unreachable=(),
                   frame_storage=tuple(target for target in function.frame_storage if target in targets),
                   calls={source: call for source, call in function.calls.items() if call.result in results},
                   expressions={source: value for source, value in function.expressions.items() if value in results})


def without_unfinished_constructors(blocks: list[ir.Block]) -> list[ir.Block]:
    """The blocks without the constructors whose last store never runs: a field value that always fails leaves a
    table nothing but the constructor's own stores ever sees."""
    needed = {op.result: len(op.keys) or op.fields for block in blocks for op in block.operations
              if isinstance(op, ir.Allocate) and (op.keys or op.positional)}
    finished = {op.owner for block in blocks for op in block.operations
                if isinstance(op, ir.StoreIndex) and op.slot is not None and op.slot == needed[op.owner] - 1}
    unfinished = needed.keys() - finished
    if not unfinished:
        return blocks
    kept = [replace(block, operations=tuple(
        op for op in block.operations
        if not (isinstance(op, ir.Allocate) and op.result in unfinished)
        and not (isinstance(op, ir.StoreIndex) and op.slot is not None and op.owner in unfinished)))
        for block in blocks]
    assert not any(value in unfinished for block in kept for op in block.operations for value in ir.operands(op)), \
        "an unfinished constructor's table is used by more than its own stores"
    return kept


def reverse_postorder(blocks: list[ir.Block]) -> list[ir.Block]:
    """The blocks with each after every block that dominates it. Code is emitted in this order, and once paths
    that never run are gone, a block can be dominated by one the lowering made after it: the arm of an `if` whose
    other arm always fails dominates the code after the `if`."""
    by_index = {block.index: block for block in blocks}
    order = []
    visited = {blocks[0].index}
    stack = [(blocks[0].index, iter(ir.successors(blocks[0].end)))]
    while stack:
        index, successors = stack[-1]
        successor = next((s for s in successors if s not in visited), None)
        if successor is None:
            stack.pop()
            order.append(by_index[index])
            continue
        visited.add(successor)
        stack.append((successor, iter(ir.successors(by_index[successor].end))))
    assert len(order) == len(blocks), "a block that runs is reached from the entry"
    return order[::-1]


Fields = dict[tuple[ir.Value, bytes | int, ir.IndexMode], ir.Value]
Locals = dict[object, ir.Value]
Known = tuple[Fields, Locals, dict[ir.Value, ir.Value]]


class _Forwarding:
    def __init__(self, fid: int, function: ir.Function, writes: TableWrites, flow: ValueFlow):
        self.fid, self.function, self.flow, self.writes = fid, function, flow, writes
        self.constants = {op.result: op.value for block in function.blocks for op in block.operations
                          if isinstance(op, ir.Constant) and isinstance(op.value, (bytes, int))
                          and not isinstance(op.value, bool)}
        self.tables = TableFacts(flow)
        self.plain_owners: dict[tuple[ir.Value, ir.IndexMode], bool] = {}
        # every field any state has known, by the allocation sites of its owner, so a write finds the fields it
        # may change without going through every field known
        self.at_site: dict[int, set] = {}
        # every value any known field has had as its owner or value: only these a redefinition can make stale
        self.mentioned: set[ir.Value] = set()

    @staticmethod
    def tracked(binding) -> bool:
        # a closure sharing a boxed local can change it whenever code runs
        return isinstance(binding, ir.Cell) or isinstance(binding, LocalRef) and not binding.var.boxed

    def plain(self, owner: ir.Value, mode: ir.IndexMode) -> bool:
        """Whether every table the value can be accesses its own fields, and it's never a string. Anything
        else it can be fails to index, so once a read or write of it went through, it was one of those tables."""
        if (owner, mode) not in self.plain_owners:
            values = self.flow.value(self.fid, owner)
            # a string's field is a piece of it, which the runtime lends from a ring that later reads overwrite
            self.plain_owners[owner, mode] = self.tables.plain(values, mode)
        return self.plain_owners[owner, mode]

    def field(self, owner: ir.Value, key: ir.Value, mode: ir.IndexMode, same: dict[ir.Value, ir.Value]) -> Optional[tuple[ir.Value, bytes | int, ir.IndexMode]]:
        constant = self.constants.get(key)
        if constant is None or not self.plain(owner, mode):
            return None
        if mode == ir.IndexMode.RAW and self.plain(owner, ir.IndexMode.LUA):
            mode = ir.IndexMode.LUA
        return same.get(owner, owner), constant, mode

    def kept(self, fields: Fields, writes: Writes) -> Fields:
        if writes.anything:
            return {}
        written = writes.sites()
        changed = {field for site, keys in written.items() for field in self.at_site.get(site, ())
                   if field in fields and overlaps(keys, frozenset({field[1]}))}
        # a long run of operations writing nothing known mustn't copy every field known at each
        if not changed:
            return fields
        return {field: value for field, value in fields.items() if field not in changed}

    def known(self, fields: Fields, field, value: ir.Value) -> Fields:
        for site in self.writes.sites(self.fid, field[0]):
            self.at_site.setdefault(site, set()).add(field)
        self.mentioned.update((field[0], value))
        return {**fields, field: value}

    def step(self, op, known: Known) -> tuple[Optional[ir.Alias], Known]:
        fields, locals_, same = known
        # in a loop an operation defines its results again, so what was known of their last values no longer holds
        defined = set(ir.results(op))
        if defined:
            if not self.mentioned.isdisjoint(defined):
                fields = {field: value for field, value in fields.items()
                          if field[0] not in defined and value not in defined}
            locals_ = {binding: value for binding, value in locals_.items() if value not in defined}
            same = {value: origin for value, origin in same.items() if value not in defined and origin not in defined}
        match op:
            case ir.Load(result, binding) if self.tracked(binding):
                if binding in locals_:
                    same = {**same, result: locals_[binding]}
                else:
                    locals_ = {**locals_, binding: result}
                return None, (fields, locals_, same)
            case ir.Store(binding, value, _) if self.tracked(binding):
                return None, (fields, {**locals_, binding: same.get(value, value)}, same)
            case ir.Alias(result, value) | ir.SetMetatable(result, value, _) | ir.Pick(result, value, 0):
                same = {**same, result: same.get(value, value)}
                return None, (fields, locals_, same)
            case ir.LoadIndex(result, owner, key, mode) if (field := self.field(owner, key, mode, same)) is not None:
                if field in fields:
                    return ir.Alias(result, fields[field]), (fields, locals_, same)
                return None, (self.known(fields, field, result), locals_, same)
            case ir.StoreIndex(owner, key, value, mode) if (field := self.field(owner, key, mode, same)) is not None:
                # a write by one key changes no other key, of this table or any other; the owner's metatables
                # cannot redirect this write, so __newindex can't run here
                writes = replace(self.writes.of(self.fid, op), anything=False)
                return None, (self.known(self.kept(fields, writes), field, value), locals_, same)
        writes = self.writes.of(self.fid, op)
        if writes.anything:
            return None, ({}, locals_, same)
        return None, (self.kept(fields, writes), locals_, same)

    def run(self) -> dict[tuple[int, int], ir.Value]:
        reached = self.flow.reached(self.fid, Body.GENERIC)
        edges = self.flow.edges(self.fid, Body.GENERIC)
        blocks = {block.index: block for block in self.function.blocks}
        entry = self.function.blocks[0].index
        if (entry, 0) not in reached:
            return {}
        successors = {index: {target for source, target in edges if source == index} for index in blocks}
        predecessors = {index: {source for source, target in edges if target == index} for index in blocks}
        ins: dict[int, Known] = {}
        outs: dict[int, Known] = {}
        queue = deque([entry])
        pending = {entry}
        while queue:
            index = queue.popleft()
            pending.remove(index)
            incoming = [outs[p] for p in predecessors[index] if p in outs]
            if index == entry:
                incoming.append(({}, {}, {}))
            if not incoming:
                continue
            known = self.meet(incoming)
            if index in ins:
                known = self.meet([ins[index], known])
            if ins.get(index) == known and index in outs:
                continue
            ins[index] = known
            for position, op in enumerate(blocks[index].operations):
                if (index, position) not in reached:
                    break
                _, known = self.step(op, known)
            if outs.get(index) == known:
                continue
            outs[index] = known
            for target in successors[index] - pending:
                queue.append(target)
                pending.add(target)
        replacements = {}
        for index, known in ins.items():
            for position, op in enumerate(blocks[index].operations):
                if (index, position) not in reached:
                    break
                alias, known = self.step(op, known)
                if alias is not None:
                    replacements[index, position] = alias.value
        return replacements

    @staticmethod
    def meet(states: list[Known]) -> Known:
        return tuple({item: value for item, value in first.items() if all(other.get(item) == value for other in rest)}
                     for first, *rest in zip(*states))


def forwarding(functions: dict[int, ir.Function], writes: TableWrites, flow: ValueFlow) -> Mapping[int, Mapping[tuple[int, int], ir.Value]]:
    return MappingProxyType({fid: MappingProxyType(_Forwarding(fid, function, writes, flow).run())
                             for fid, function in functions.items()})
