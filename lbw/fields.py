"""Field forwarding: a read of a table's field that the same function already knows the value of becomes that value.

What a function knows maps a table value and a constant key to the value its field holds: the last read of that
field gave it, or the last write stored it. It also knows which value each of its plain locals holds, so that
reading a local again gives the same table rather than a new value. A read or write only counts when the table's
metatables cannot redirect it; whatever else the value can be fails to
index, so a read that an earlier access of the same value went through can't fail either. Knowing a field is lost
to a write that may reach it: one by a key that can be its key, to a table built where its table may have been
(table_writes.py), and to anything that may run code that isn't followed. Tables a call builds are new to it, so the
call's writes to them can't touch what the caller already holds. Paths that meet keep what every one of them knows,
which makes the value defined on all of them, so it dominates the read it replaces.
"""
from dataclasses import replace
from typing import Optional

from . import ir
from .resolve import LocalRef
from .table_facts import TableFacts
from .table_writes import TableWrites, Writes
from .valueflow import ValueFlow

Fields = dict[tuple[ir.Value, bytes | int, ir.IndexMode], ir.Value]
Locals = dict[object, ir.Value]
Known = tuple[Fields, Locals]


class _Forwarding:
    def __init__(self, fid: int, function: ir.Function, writes: TableWrites, flow: ValueFlow):
        self.fid, self.function, self.flow, self.writes = fid, function, flow, writes
        self.constants = {op.result: op.value for block in function.blocks for op in block.operations
                          if isinstance(op, ir.Constant) and isinstance(op.value, (bytes, int))
                          and not isinstance(op.value, bool)}
        self.tables = TableFacts(flow)
        self.plain_owners: dict[tuple[ir.Value, ir.IndexMode], bool] = {}
        # the value each value is known to be: a local's load gives what it was last given
        self.same: dict[ir.Value, ir.Value] = {}

    def canonical(self, value: ir.Value) -> ir.Value:
        return self.same.get(value, value)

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

    def field(self, owner: ir.Value, key: ir.Value, mode: ir.IndexMode) -> Optional[tuple[ir.Value, bytes | int, ir.IndexMode]]:
        constant = self.constants.get(key)
        if constant is None or not self.plain(owner, mode):
            return None
        if mode == ir.IndexMode.RAW and self.plain(owner, ir.IndexMode.LUA):
            mode = ir.IndexMode.LUA
        return self.canonical(owner), constant, mode

    def kept(self, fields: Fields, writes: Writes) -> Fields:
        return {field: value for field, value in fields.items()
                if not writes.affects(self.writes.sites(self.fid, field[0]), frozenset({field[1]}))}

    def step(self, op, known: Known) -> tuple[Optional[ir.Alias], Known]:
        fields, locals_ = known
        # in a loop an operation defines its results again, so what was known of their last values no longer holds
        defined = set(ir.results(op))
        if defined:
            fields = {field: value for field, value in fields.items() if field[0] not in defined and value not in defined}
            locals_ = {binding: value for binding, value in locals_.items() if value not in defined}
        match op:
            case ir.Load(result, binding) if self.tracked(binding):
                if binding in locals_:
                    self.same[result] = locals_[binding]
                else:
                    self.same.pop(result, None)
                    locals_ = {**locals_, binding: result}
                return None, (fields, locals_)
            case ir.Store(binding, value, _) if self.tracked(binding):
                return None, (fields, {**locals_, binding: self.canonical(value)})
            case ir.Alias(result, value) | ir.SetMetatable(result, value, _) | ir.Pick(result, value, 0):
                self.same[result] = self.canonical(value)
                return None, (fields, locals_)
            case ir.LoadIndex(result, owner, key, mode) if (field := self.field(owner, key, mode)) is not None:
                if field in fields:
                    return ir.Alias(result, fields[field]), (fields, locals_)
                return None, ({**fields, field: result}, locals_)
            case ir.StoreIndex(owner, key, value, mode) if (field := self.field(owner, key, mode)) is not None:
                # a write by one key changes no other key, of this table or any other; the owner's metatables
                # cannot redirect this write, so __newindex can't run here
                writes = replace(self.writes.of(self.fid, op), anything=False)
                return None, ({**self.kept(fields, writes), field: value}, locals_)
        writes = self.writes.of(self.fid, op)
        if writes.anything:
            return None, ({}, locals_)
        return None, (self.kept(fields, writes), locals_)

    def run(self) -> ir.Function:
        blocks = {block.index: block for block in self.function.blocks}
        predecessors: dict[int, list[int]] = {index: [] for index in blocks}
        for block in self.function.blocks:
            for successor in ir.successors(block.end):
                predecessors[successor].append(block.index)
        entry = self.function.blocks[0].index
        ins: dict[int, Known] = {}
        outs: dict[int, Known] = {}
        changed = True
        while changed:
            changed = False
            for block in self.function.blocks:
                known = self.entering(block.index, entry, predecessors, outs)
                if known is None:
                    continue
                # what a block knows on entry only ever shrinks: a read of what isn't known yet makes something
                # known, so knowing less can make a path know more, and the passes could otherwise go round forever
                if block.index in ins:
                    known = self.meet([ins[block.index], known])
                if ins.get(block.index) != known:
                    ins[block.index] = known
                    changed = True
                for op in block.operations:
                    _, known = self.step(op, known)
                outs[block.index] = known
        rewritten = []
        for block in self.function.blocks:
            known = ins[block.index]
            operations = []
            for op in block.operations:
                alias, known = self.step(op, known)
                operations.append(alias or op)
            rewritten.append(replace(block, operations=tuple(operations)))
        if tuple(rewritten) == self.function.blocks:
            return self.function
        return replace(self.function, blocks=tuple(rewritten))

    @staticmethod
    def meet(states: list[Known]) -> Known:
        """What every one of these states knows alike."""
        return tuple({item: value for item, value in first.items() if all(other.get(item) == value for other in rest)}
                     for first, *rest in zip(*states))

    def entering(self, index: int, entry: int, predecessors: dict[int, list[int]],
                 outs: dict[int, Known]) -> Optional[Known]:
        """What a block knows on entry, or None while none of its predecessors has been reached."""
        if index == entry:
            return {}, {}
        # a predecessor not yet reached hasn't said what it knows; the passes go on until it has
        reached = [outs[p] for p in predecessors[index] if p in outs]
        if not reached:
            # knowing nothing here would stick, as what a block knows on entry only shrinks
            return None
        return self.meet(reached)


def forward_fields(functions: dict[int, ir.Function], writes: TableWrites, flow: ValueFlow) -> dict[int, ir.Function]:
    return {fid: _Forwarding(fid, function, writes, flow).run() for fid, function in functions.items()}
