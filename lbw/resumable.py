"""Finds the functions that may yield, which are compiled to resume where they suspended.

A context of the solve may yield when a call it runs calls `yield`, or enters a context that may yield; a function
may yield when any of its contexts does. A function cocreate can be given is resumable too, since it is a coroutine
body.
"""
from collections import defaultdict
from typing import AbstractSet, Mapping

from . import ir
from .flow_facts import FunctionFacts, OperationKey, Reach, operation_key
from .uses import UNUSED_SKIPPED, Uses
from .nodes import Context
from .valueflow import ValueFlow


def resumable_functions(functions: Mapping[int, ir.Function[ir.Lowered]], reach: Mapping[int, Reach],
                        flow: ValueFlow) -> frozenset[int]:
    """ids of the FunctionInfos that may yield, by the calls each context of the solve ran and the contexts they
    entered, and those calling one of them by name: a direct call goes into the callee's body as it is compiled,
    which only a resumable function can resume."""
    callers: dict[Context, set[Context]] = defaultdict(set)
    direct: dict[int, set[int]] = defaultdict(set)
    pending: set[Context] = set()
    for fid, function in functions.items():
        calls = [op for block in function.blocks for op in block.operations if isinstance(op, ir.Call)]
        for context in reach[fid]:
            for op in calls:
                call = flow.own_calls.get((context, op.result))
                if call is None:
                    continue
                if "yield" in call.builtins:
                    pending.add(context)
                if isinstance(op.target, ir.Direct):
                    direct[op.target.function].add(fid)
                for callee in flow.entered.get((context, op.result), ()):
                    callers[callee].add(context)
    resumable: set[Context] = set()
    while pending:
        context = pending.pop()
        if context in resumable:
            continue
        resumable.add(context)
        pending |= callers[context] - resumable
    found = set(flow.coroutine_bodies()) | {context.function for context in resumable}
    named = list(found)
    while named:
        for caller in direct[named.pop()] - found:
            found.add(caller)
            named.append(caller)
    return frozenset(found)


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
