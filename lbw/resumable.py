"""Finds the functions that may yield, which are compiled to resume where they suspended.

A function may yield when its own body calls `yield`, or calls a function that may yield, by name or through a
value: the value flow resolves both. A function cocreate can be given is resumable too, since it is a
coroutine body.
"""
from collections import defaultdict
from typing import Mapping

from . import ir
from .calls import Callees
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
