from dataclasses import replace

from . import ir
from .lattice import Body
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
    results = {value for block in blocks for op in block.operations for value in ir.results(op)}
    return replace(function, blocks=tuple(blocks), unreachable=(),
                   calls={source: call for source, call in function.calls.items() if call.result in results},
                   expressions={source: value for source, value in function.expressions.items() if value in results})
