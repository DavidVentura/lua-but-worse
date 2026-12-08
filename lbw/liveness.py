from typing import Callable, Sequence, TypeVar

from . import ir
from .resolve import LocalRef, Var

T = TypeVar("T")


def solve(blocks: Sequence[ir.Block[ir.Stage]], uses: dict[int, set[T]], definitions: dict[int, set[T]],
          arriving: Callable[[int, set[T]], set[T]]) -> tuple[dict[int, set[T]], dict[int, set[T]]]:
    live_in: dict[int, set[T]] = {block.index: set() for block in blocks}
    live_out: dict[int, set[T]] = {block.index: set() for block in blocks}
    changed = True
    while changed:
        changed = False
        for block in reversed(blocks):
            outward: set[T] = set().union(*(arriving(target, live_in[target]) for target in ir.successors(block.end)))
            inward = uses[block.index] | (outward - definitions[block.index])
            if inward != live_in[block.index] or outward != live_out[block.index]:
                live_in[block.index], live_out[block.index] = inward, outward
                changed = True
    return live_in, live_out


def color_locals(function: ir.Function[ir.Stage], variables: frozenset[Var]) -> dict[Var, int]:
    blocks = function.blocks + function.unreachable
    uses: dict[int, set[Var]] = {}
    definitions: dict[int, set[Var]] = {}
    order = list(binding.var for binding in function.params if binding.var in variables)
    for block in blocks:
        seen: set[Var] = set()
        needed: set[Var] = set()
        for op in block.operations:
            if not isinstance(op, (ir.Load, ir.Store)) or not isinstance(op.binding, LocalRef):
                continue
            var = op.binding.var
            if var not in variables:
                continue
            if var not in order:
                order.append(var)
            if isinstance(op, ir.Load):
                needed.update({var} - seen)
            else:
                seen.add(var)
        uses[block.index], definitions[block.index] = needed, seen
    live_in, live_out = solve(blocks, uses, definitions, lambda target, live: live)
    graph: dict[Var, set[Var]] = {var: set() for var in order}
    for block in blocks:
        live = set(live_out[block.index])
        for op in reversed(block.operations):
            if not isinstance(op, (ir.Load, ir.Store)) or not isinstance(op.binding, LocalRef):
                continue
            var = op.binding.var
            if var not in variables:
                continue
            if isinstance(op, ir.Load):
                live.add(var)
                continue
            for other in live - {var}:
                graph[var].add(other)
                graph[other].add(var)
            live.discard(var)
    live = set(live_in[0])
    for binding in reversed(function.params):
        var = binding.var
        if var not in variables:
            continue
        for other in live - {var}:
            graph[var].add(other)
            graph[other].add(var)
        live.discard(var)
    colors: dict[Var, int] = {}
    for var in sorted(order, key=lambda v: -len(graph[v])):
        occupied = {colors[other] for other in graph[var] if other in colors}
        color = 0
        while color in occupied:
            color += 1
        colors[var] = color
    return colors
