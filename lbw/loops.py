"""Every for loop of a function as one iteration domain: the table it walks, the keys it visits (ir.Visit), and the
values each step gives its body, the key and the element read with it.

The analyses of loops work on domains rather than on each kind of loop: the range of a loop's key (bounds.py),
whether its body leaves the walked table alone so each element can be lent (effects.borrowed_loops), and how many
times it runs, to presize the tables its body grows (presize.py). What stays by kind is the step itself and what
the body may change under it, which ir.IteratorKind and the backend's step functions hold.
"""
from dataclasses import dataclass
from typing import Callable, Generic, Optional

from . import ir


@dataclass(frozen=True)
class Domain(Generic[ir.Stage]):
    # the for statement's ordinal (Resolution.ordinal)
    loop: int
    header: ir.Block[ir.Stage]
    visit: ir.Visit
    step: ir.IteratorNext[ir.Stage] | ir.NumericNext[ir.Stage]
    # a numeric for's start, stop and step; nothing for a loop walking a table
    count: Optional[ir.NumericState[ir.Stage]]
    # the table walked, before any metamethod could take the loop over; nothing for a numeric for
    source: Optional[ir.Value]
    # what the body sees of each step, where it uses it: the key, and the element read with it
    key: Optional[ir.Value]
    element: Optional[ir.Value]
    # the blocks each step runs, reached from the header without going back through it or leaving the loop; a
    # break or a return ends a path
    body: tuple[ir.Block[ir.Stage], ...]
    # the loop's exit, where the header goes once the steps end; nothing where pruning left the header no branch
    exit: Optional[int]


def _body(blocks: dict[int, ir.Block[ir.Stage]], header: ir.Block[ir.Stage], entered: Callable[[ir.Block[ir.Stage]], bool]) \
        -> tuple[tuple[ir.Block[ir.Stage], ...], Optional[int]]:
    # pruning leaves a jump when the loop never exits or never runs its body, and nothing when no step returns;
    # the body is told apart by its first operations taking the step's values
    exit: Optional[int]
    match header.end:
        case ir.Branch(_, yes, no, _):
            seen, pending, exit = {header.index, no}, [yes], no
        case ir.Jump(target) if entered(blocks[target]):
            seen, pending, exit = {header.index}, [target], None
        case ir.Jump(_) | ir.Unreachable():
            return (), None
        case end:
            raise AssertionError(f"loop header ending in {end}")
    body = []
    while pending:
        index = pending.pop()
        if index in seen:
            continue
        seen.add(index)
        body.append(blocks[index])
        pending += ir.successors(blocks[index].end)
    return tuple(body), exit


def domains(function: ir.Function[ir.Stage]) -> tuple[Domain[ir.Stage], ...]:
    blocks = {block.index: block for block in function.blocks}
    states = {op.result: op for block in function.blocks for op in block.operations
              if isinstance(op, (ir.IteratorState, ir.NumericState))}
    picks: dict[tuple[ir.Value, int], ir.Value] = {}
    for block in function.blocks:
        for op in block.operations:
            if isinstance(op, ir.IterationPick):
                picks[op.bundle, op.index] = op.result
    found = []
    for header in function.blocks:
        for op in header.operations:
            match op:
                case ir.IteratorNext(result, kind, state, _, _, loop):
                    iterated = states[state]
                    assert isinstance(iterated, ir.IteratorState)
                    body, exit = _body(blocks, header, lambda block: any(
                        isinstance(o, ir.IterationPick) and o.bundle == result for o in block.operations))
                    if kind.visit == ir.Visit.ELEMENTS:
                        key, element = None, picks.get((result, 0))
                    else:
                        key, element = picks.get((result, 0)), picks.get((result, 1))
                    found.append(Domain(loop, header, kind.visit, op, None, iterated.table, key, element, body, exit))
                case ir.NumericNext(state, value, _):
                    count = states[state]
                    assert isinstance(count, ir.NumericState)
                    body, exit = _body(blocks, header, lambda block: any(
                        value in ir.operands(o) for o in block.operations))
                    found.append(Domain(op.loop, header, ir.Visit.COUNT, op, count, None, value, None, body, exit))
    return tuple(found)
