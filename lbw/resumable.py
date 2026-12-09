"""Finds the functions that may yield, which are compiled to resume where they suspended.

A function may yield when its own body calls `yield`, or calls a function that may yield, by name or through a
value: the value flow resolves both. A function cocreate can be given is resumable too, since it is a
coroutine body.
"""
from collections import defaultdict
from typing import AbstractSet, Mapping

from . import ir
from .calls import Callees
from .flow_facts import FunctionFacts, OperationKey, operation_key
from .uses import UNUSED_SKIPPED, Uses
from .valueflow import ValueFlow


def resumable_functions(callees: Mapping[int, Mapping[ir.Value, Callees]], flow: ValueFlow) -> frozenset[int]:
    """ids of the FunctionInfos that may yield, given each reached function's calls with what they can call."""
    callers: dict[int, set[int]] = defaultdict(set)
    pending = set(flow.coroutine_bodies())
    for fid, calls in callees.items():
        for found in calls.values():
            if "yield" in found.builtins:
                pending.add(fid)
            for callee in found.functions:
                callers[callee].add(fid)
    resumable: set[int] = set()
    while pending:
        fid = pending.pop()
        if fid in resumable:
            continue
        resumable.add(fid)
        pending |= callers[fid] - resumable
    return frozenset(resumable)


def _suspends(op: ir.Call[ir.Lowered], resumable: AbstractSet[int]) -> bool:
    match op.target:
        case ir.Method() | ir.Indirect():
            return True
        case ir.Direct(function):
            return function in resumable
    return False


def resumable_tail_calls(function: ir.Function[ir.Lowered], used: Uses, facts: FunctionFacts,
                         resumable: AbstractSet[int]) -> frozenset[OperationKey]:
    """Of a resumable function, the calls that may suspend whose function returns straight after them what they
    gave, or never gets past them: a call known to give nothing that the function returns nothing after (at its end,
    say) gives what it would have."""
    blocks = {block.index: block for block in function.blocks}

    def emits(op: ir.Operation[ir.Lowered]) -> bool:
        # as the emitter leaves out
        unused = isinstance(op, UNUSED_SKIPPED) and op.result not in used
        return not (unused or isinstance(op, ir.Line))

    def ending(block: ir.Block[ir.Lowered]) -> ir.Jump | ir.Branch | ir.Return | ir.Unreachable:
        while isinstance(block.end, ir.Jump):
            following = blocks[block.end.target]
            if any(map(emits, following.operations)):
                return block.end
            block = following
        return block.end

    found = set()
    for block in function.blocks:
        last = next(filter(emits, reversed(block.operations)), None)
        if not isinstance(last, ir.Call) or not _suspends(last, resumable):
            continue
        match ending(block):
            case ir.Unreachable():
                found.add(operation_key(last))
            case ir.Return(values) if values == ir.Arguments((), last.result):
                found.add(operation_key(last))
            case ir.Return(values) if values == ir.Arguments(()) and facts.count(last.result).value == 0:
                found.add(operation_key(last))
    return frozenset(found)
