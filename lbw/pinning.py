"""The tables a cart keeps from when it builds them until it is reset, which count no references.

A function runs once at most when it is the main chunk, an _init only the engine calls, or a function nothing calls
through a value whose one direct call is in such a function, on no path back to itself. A constructor of such a
function on no path back to itself builds one table at most, when no other constructor has its site. Its table lives
as long as the cart once a global holds it that only ever holds that table: every assignment of the global gives it
the one table, so nothing can take it out again. It is pinned when, on every path from the constructor out of the
function, the function assigns it to such a global; until then the value the constructor gave holds it.
"""
from dataclasses import dataclass
from collections import Counter, defaultdict
from typing import Iterable, Mapping

from . import ir
from .resolve import GlobalRef
from .valueflow import GLOBALS, Table, ValueFlow, loop_free_allocations, loop_free_blocks


def pinned_sites(functions: Mapping[int, ir.Function[ir.Lowered]], starts: Iterable[int], flow: ValueFlow,
                 framed: frozenset[int]) -> tuple[int, ...]:
    """The constructor sites whose tables are pinned, in the order the functions that run once are found and their
    operations: each one's handle is its place here. `starts` are the main chunk and an _init only the engine calls,
    and `framed` the sites built in a frame's storage."""
    built = Counter(op.source.expression for function in functions.values() for block in function.blocks
                    for op in block.operations if isinstance(op, ir.Allocate))
    found = []
    for fid in run_once(functions, starts, flow):
        function = functions[fid]
        for allocate in loop_free_allocations(function):
            site = allocate.source.expression
            if built[site] != 1 or site in framed or not isinstance(allocate.storage, ir.HeapStorage):
                continue
            if allocate.construction == ir.Construction.DATA and held_by_folded_table(function, allocate.result):
                continue
            if any(kept_forever(function, allocate, store, flow) for store in global_stores(function)):
                found.append(site)
    return tuple(found)


def run_once(functions: Mapping[int, ir.Function[ir.Lowered]], starts: Iterable[int], flow: ValueFlow) -> list[int]:
    """The functions that run once at most, each after the one calling it."""
    calls: dict[int, list[tuple[int, int]]] = defaultdict(list)
    for fid, function in functions.items():
        for block in function.blocks:
            for op in block.operations:
                if isinstance(op, ir.Call) and isinstance(op.target, ir.Direct):
                    calls[op.target.function].append((fid, block.index))
    found = list(starts)
    for caller in found:
        loop_free = loop_free_blocks(functions[caller])
        found.extend(callee for callee, sites in sorted(calls.items())
                     if callee not in found and callee not in flow.through_values and callee in functions
                     and sites == [(caller, sites[0][1])] and sites[0][1] in loop_free)
    return found


def held_by_folded_table(function: ir.Function[ir.Lowered], table: ir.Value) -> bool:
    """Whether a folded table is stored into another of its run's, which then holds it before anything else could
    pin it."""
    folded = {op.result for block in function.blocks for op in block.operations
              if isinstance(op, ir.Allocate) and op.construction == ir.Construction.DATA}
    return any(isinstance(op, ir.StoreIndex) and op.value == table and op.owner in folded
               for block in function.blocks for op in block.operations)


@dataclass(frozen=True)
class GlobalStore:
    """A store of a value into a global, at its block and position there."""
    block: int
    position: int
    value: ir.Value
    name: str


def global_stores(function: ir.Function[ir.Lowered]) -> list[GlobalStore]:
    return [GlobalStore(block.index, position, op.value, op.binding.name)
            for block in function.blocks for position, op in enumerate(block.operations)
            if isinstance(op, ir.Store) and isinstance(op.binding, GlobalRef)]


def kept_forever(function: ir.Function[ir.Lowered], allocate: ir.Allocate[ir.Lowered], store: GlobalStore,
                 flow: ValueFlow) -> bool:
    """Whether the store assigns the constructor's table, on every path from it out of the function, to a global
    that holds nothing else ever."""
    table = frozenset({Table(allocate.source.expression)})
    if flow.value(function.index, store.value) != table:
        return False
    if flow.global_(store.name) | flow.string_writes(GLOBALS) != table:
        return False
    return passes_through(function, allocate, store.block, store.position)


def passes_through(function: ir.Function[ir.Lowered], allocate: ir.Allocate[ir.Lowered], block: int, position: int) -> bool:
    """Whether every path from the constructor that leaves the function goes through the operation at `position`
    of `block`. The constructor runs once, so a path never comes back to it; one that ends in an error stops the
    cart, which then holds on to everything until it is reset."""
    blocks = {b.index: b for b in function.blocks}
    start, at = next((b.index, i) for b in function.blocks for i, op in enumerate(b.operations) if op is allocate)
    if start == block and position > at:
        return True
    seen, pending = set(), [start]
    while pending:
        index = pending.pop()
        if index in seen:
            continue
        seen.add(index)
        if index == block and index != start:
            continue
        end = blocks[index].end
        if isinstance(end, ir.Return):
            return False
        pending.extend(ir.successors(end))
    return True
