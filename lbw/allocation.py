from dataclasses import dataclass, replace
from typing import Optional

from . import ir
from .storage import FunctionStorage


@dataclass(frozen=True)
class FrameBudget:
    limit: int = 512
    value_bytes: int = 8
    overhead_bytes: int = 40

    def __post_init__(self):
        assert self.limit >= 0 and self.value_bytes > 0 and self.overhead_bytes > 0


@dataclass(frozen=True)
class AllocationPlan:
    normal: ir.Function
    caller: Optional[ir.Function]


class _Planner:
    def __init__(self, function: ir.Function, summary: FunctionStorage, caller_entries: frozenset[int],
                 budget: FrameBudget, result: Optional[ir.CallerStorage], metamethod_calls: dict[ir.Value, int],
                 direct_calls: dict[ir.Value, int]):
        self.function, self.summary, self.caller_entries = function, summary, caller_entries
        self.metamethod_calls, self.direct_calls = metamethod_calls, direct_calls
        self.budget, self.result = budget, result
        self.frame: list[ir.FrameStorage] = []
        self.frame_bytes = 0

    def target(self, expression: int) -> ir.StorageTarget:
        if self.summary.disabled:
            return ir.HEAP_STORAGE
        if self.result is not None and expression in self.summary.returned:
            return self.result
        if expression in self.summary.arena:
            return ir.ArenaStorage(self.summary.arena[expression])
        fields = self.summary.local.get(expression, 0)
        if not fields:
            return ir.HEAP_STORAGE
        size = fields * self.budget.value_bytes + self.budget.overhead_bytes
        if self.frame_bytes + size > self.budget.limit:
            return ir.HEAP_STORAGE
        target = ir.FrameStorage(len(self.frame), fields)
        self.frame.append(target)
        self.frame_bytes += size
        return target

    def block(self, block: ir.Block) -> ir.Block:
        operations = []
        for op in block.operations:
            if isinstance(op, ir.Allocate):
                target = self.target(op.source.expression)
                assert isinstance(target, ir.HeapStorage) or 0 < op.fields <= target.fields
                op = replace(op, storage=target)
            elif isinstance(op, ir.Call):
                callee = op.target.function if isinstance(op.target, ir.Direct) else self.direct_calls.get(op.result)
                target = self.target(op.source.expression) if callee in self.caller_entries else ir.HEAP_STORAGE
                op = replace(op, result_storage=target)
            elif isinstance(op, ir.Compute) and self.metamethod_calls.get(op.result) in self.caller_entries:
                op = replace(op, result_storage=self.target(op.source.expression))
            operations.append(op)
        return replace(block, operations=tuple(operations))

    def plan(self) -> ir.Function:
        blocks = tuple(self.block(block) for block in self.function.blocks)
        unreachable = tuple(self.block(block) for block in self.function.unreachable)
        return replace(self.function, blocks=blocks, unreachable=unreachable,
                       frame_storage=tuple(self.frame), result_storage=self.result)


def plan_allocations(functions: dict[int, ir.Function], summaries: dict[int, FunctionStorage],
                     caller_entries: frozenset[int], metamethod_calls: dict[int, dict[ir.Value, int]],
                     direct_calls: dict[int, dict[ir.Value, int]], budget: FrameBudget = FrameBudget()) -> dict[int, AllocationPlan]:
    plans = {}
    for fid, function in functions.items():
        summary = summaries[fid]
        normal = _Planner(function, summary, caller_entries, budget, None, metamethod_calls[fid], direct_calls[fid]).plan()
        caller = None
        if fid in caller_entries:
            assert not summary.disabled and summary.result_fields
            result = ir.CallerStorage(summary.result_fields)
            caller = _Planner(function, summary, caller_entries, budget, result, metamethod_calls[fid], direct_calls[fid]).plan()
        plans[fid] = AllocationPlan(normal, caller)
    return plans
