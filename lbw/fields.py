"""Field forwarding: a read of a table's field that the same function already knows the value of becomes that value.

What a function knows maps a table value and a constant key to the value its field holds: the last read of that
field gave it, or the last write stored it. It also knows which value each of its plain locals holds, so that reading
a local again gives the same table rather than a new value. A read or write only counts on tables nothing can give a metatable, so
that neither runs code nor ends up somewhere else, and so that neither can fail. Knowing is lost to anything that
may write tables: a write by one constant key to the same table, any write to a table the function didn't build
itself, anything that may run the cart's code. Tables a call builds are new to it, so the call's writes to them
can't touch what the caller already holds. Paths that meet keep what every one of them knows, which makes the value
defined on all of them, so it dominates the read it replaces.
"""
from dataclasses import replace
from typing import Optional

from . import ir
from .effect_facts import Effects, FreshTable, Origins, UNKNOWN_TABLE
from .effects import EffectSummaries
from .resolve import LocalRef
from .valueflow import Table, ValueFlow

Fields = dict[tuple[ir.Value, bytes | int], ir.Value]
Locals = dict[object, ir.Value]
Known = tuple[Fields, Locals]


class _Forwarding:
    def __init__(self, fid: int, function: ir.Function, effects: EffectSummaries, flow: ValueFlow):
        self.fid, self.function, self.flow = fid, function, flow
        self.scan, self.summaries = effects.scans[fid], effects.functions
        self.constants = {op.result: op.value for block in function.blocks for op in block.operations
                          if isinstance(op, ir.Constant) and isinstance(op.value, (bytes, int))
                          and not isinstance(op.value, bool)}
        self.plain_owners: dict[ir.Value, bool] = {}
        # the value each value is known to be: a local's load gives what it was last given
        self.same: dict[ir.Value, ir.Value] = {}

    def canonical(self, value: ir.Value) -> ir.Value:
        return self.same.get(value, value)

    @staticmethod
    def tracked(binding) -> bool:
        # a closure sharing a boxed local can change it whenever code runs
        return isinstance(binding, ir.Cell) or isinstance(binding, LocalRef) and not binding.var.boxed

    def plain(self, owner: ir.Value) -> bool:
        """Whether the value is only ever tables no metatable is given."""
        if owner not in self.plain_owners:
            values = self.flow.value(self.fid, owner)
            self.plain_owners[owner] = bool(values) and all(
                isinstance(value, Table) and not self.flow.metatable(value.site) for value in values)
        return self.plain_owners[owner]

    def field(self, owner: ir.Value, key: ir.Value) -> Optional[tuple[ir.Value, bytes | int]]:
        constant = self.constants.get(key)
        if constant is None or not self.plain(owner):
            return None
        return self.canonical(owner), constant

    def effect(self, op) -> Effects:
        effect = self.scan.effect(op)
        if isinstance(op, ir.Call) and isinstance(op.target, ir.Direct):
            callee = self.summaries[op.target.function]
            # the tables a call builds didn't exist before it, so nothing known can be one of them
            built = frozenset(origin for origin in callee.table_writes if isinstance(origin, FreshTable))
            effect = effect.join(self.scan.instantiate(replace(callee, table_writes=callee.table_writes - built),
                                                       op.arguments))
        return effect

    def kept(self, fields: Fields, writes: Origins) -> Fields:
        # only tables this function built itself are told apart; any other may be any table it holds
        if any(not isinstance(origin, FreshTable) for origin in writes):
            return {}
        return {field: value for field, value in fields.items()
                if not self.scan.get(field[0]) & (writes | {UNKNOWN_TABLE})}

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
            case ir.Alias(result, value):
                self.same[result] = self.canonical(value)
                return None, (fields, locals_)
            case ir.LoadIndex(result, owner, key, _) if (field := self.field(owner, key)) is not None:
                if field in fields:
                    return ir.Alias(result, fields[field]), (fields, locals_)
                return None, ({**fields, field: result}, locals_)
            case ir.StoreIndex(owner, key, value, _) if (field := self.field(owner, key)) is not None:
                # a write by one key changes no other key, of this table or any other
                others = {item: known for item, known in fields.items() if item[1] != field[1]}
                same_key = {item: known for item, known in fields.items() if item[1] == field[1]}
                return None, ({**others, **self.kept(same_key, self.scan.get(owner)), field: value}, locals_)
        effect = self.effect(op)
        if effect.callbacks or effect.unknown or effect.suspends:
            return None, ({}, locals_)
        if effect.table_writes:
            return None, (self.kept(fields, effect.table_writes), locals_)
        return None, (fields, locals_)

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
        return replace(self.function, blocks=tuple(rewritten))

    @staticmethod
    def meet(states: list[Known]) -> Known:
        """What every one of these states knows alike."""
        return tuple({item: value for item, value in first.items() if all(other.get(item) == value for other in rest)}
                     for first, *rest in zip(*states))

    def entering(self, index: int, entry: int, predecessors: dict[int, list[int]], outs: dict[int, Known]) -> Known:
        if index == entry:
            return {}, {}
        # a predecessor not yet reached hasn't said what it knows; the passes go on until it has
        reached = [outs[p] for p in predecessors[index] if p in outs]
        if not reached:
            return {}, {}
        return self.meet(reached)


def forward_fields(functions: dict[int, ir.Function], effects: EffectSummaries, flow: ValueFlow) -> dict[int, ir.Function]:
    return {fid: _Forwarding(fid, function, effects, flow).run() for fid, function in functions.items()}
