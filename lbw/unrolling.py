"""The loops whose runs the value-flow solve can follow one at a time (valueflow._Solver.enter_loop): a generic for,
or a foreach, walking a table by its positions, and a numeric for from a constant up to a table's length. Each run of
such a loop's body over a table whose length the solve knows is solved in a frame of its own, so that what the body
makes of the element at one position, a name it writes or a function it calls, stays apart from what it makes of the
others, as it would were the loop written out a run at a time."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Optional

from . import ir
from .resolve import GlobalRef, LocalRef, UpvalueRef


@dataclass(frozen=True)
class Walked:
    """A generic for or a foreach, which walks what its start gives."""
    start: ir.IterationStart[ir.Solved]


@dataclass(frozen=True)
class Counted:
    """`for i = first, #t, stride`, with first and stride constants and stride above zero: what #t measures is the
    measured value."""
    first: int
    stride: int
    measured: ir.Value


@dataclass(frozen=True)
class Environment:
    """`_ENV` as the global one, which every name a run makes reaches."""


@dataclass(frozen=True)
class Outside:
    """What value holds, which the code before the loop made."""
    value: ir.Value


@dataclass(frozen=True)
class AtEntry:
    """What a variable or cell holds where the loop is entered, which the body reads it for."""
    binding: object


# a table the body names something of by what one run takes
Owner = Environment | Outside | AtEntry


@dataclass(frozen=True)
class LoopShape:
    loop: int
    walk: Walked | Counted
    header: int
    preheader: int
    # the blocks of the loop's body, the header among them
    blocks: frozenset[int]
    # the tables the body writes or reads a name of that it makes of what a run takes: the runs are solved apart only
    # where one of them is _ENV or a table that escaped (valueflow._Solver.enter_loop)
    owners: frozenset[Owner]


def _natural_blocks(header: int, back: list[int], predecessors: dict[int, list[int]]) -> frozenset[int]:
    found = {header}
    pending = list(back)
    while pending:
        index = pending.pop()
        if index in found:
            continue
        found.add(index)
        pending.extend(predecessors[index])
    return frozenset(found)


def _counted(function: ir.Function[ir.Solved], state: ir.NumericState[ir.Solved],
             definitions: dict[ir.Value, ir.Operation[ir.Solved]]) -> Optional[Counted]:
    first, stride = function.constants.get(state.start), function.constants.get(state.step)
    if type(first) is not int or type(stride) is not int or stride <= 0:
        return None
    last = definitions.get(state.stop)
    if not isinstance(last, ir.Compute) or last.operator != ir.Operator.LENGTH:
        return None
    return Counted(first, stride, last.inputs[0])


def _walked_by(start: ir.IterationStart[ir.Solved], definitions: dict[ir.Value, ir.Operation[ir.Solved]]) \
        -> Optional[str]:
    """The builtin whose loop the generic for is as the source writes it, `for ... in ipairs(t)` or
    `for ... in inext,t`, if it names one."""
    if start.call is not None:
        made = definitions.get(start.call)
        return made.target.name if isinstance(made, ir.Call) and isinstance(made.target, ir.Builtin) else None
    loaded = definitions.get(start.function)
    return loaded.binding.name if isinstance(loaded, ir.Load) and isinstance(loaded.binding, GlobalRef) else None


def _contained(function: ir.Function[ir.Solved], definitions: dict[ir.Value, ir.Operation[ir.Solved]]) \
        -> frozenset[ir.Value]:
    """The values reading a local that only ever holds tables the function constructs, and that the function only
    indexes: a table no other code can see, whose keys matter only to the function's own reads of it."""
    stores: dict[object, list[ir.Value]] = defaultdict(list)
    loads: dict[object, list[ir.Value]] = defaultdict(list)
    for block in function.blocks:
        for op in block.operations:
            if isinstance(op, ir.Store) and isinstance(op.binding, LocalRef):
                stores[op.binding].append(op.value)
            elif isinstance(op, ir.Load) and isinstance(op.binding, LocalRef):
                loads[op.binding].append(op.result)
    indexed: set[ir.Value] = set()
    escaping: set[ir.Value] = set()
    for block in function.blocks:
        for op in block.operations:
            owner = op.owner if isinstance(op, (ir.LoadIndex, ir.StoreIndex)) else None
            escaping.update(value for value in ir.operands(op) if value != owner)
            if owner is not None:
                indexed.add(owner)
        escaping.update(ir.operands(block.end))
    found: set[ir.Value] = set()
    for binding, results in loads.items():
        if binding in function.params or not stores[binding]:
            continue
        if not all(isinstance(definitions.get(value), ir.Allocate) for value in stores[binding]):
            continue
        if any(result in escaping for result in results):
            continue
        found.update(results)
    return frozenset(found)


def _named_owners(function: ir.Function[ir.Solved], blocks: list[ir.Block[ir.Solved]], walk: Walked | Counted,
                  header: ir.Block[ir.Solved], definitions: dict[ir.Value, ir.Operation[ir.Solved]]) \
        -> frozenset[Owner]:
    """The tables the loop's body writes or reads a key of that it makes of the element one run takes, rather than of
    its position, and that code other than the function's can see. Only in such a table, `_ENV` or one that escaped,
    does a run's element, solved apart, stay a name of its own that the cart's other code reads by, where it would
    otherwise be any string, as the names of a list of them are; whether a table is one the solve finds (enter_loop).
    A body that reads its element's fields, calls it, or reads or writes tables by position gains nothing of it."""
    taken: set[ir.Value] = set()
    stepped: set[ir.Value] = set()
    if isinstance(walk, Walked):
        stepped = {op.result for op in header.operations
                   if isinstance(op, ir.IterationStep) and op.start == walk.start.result}
        taken |= stepped
        # ipairs and inext give a run its position first, all gives the element
        sequence = _walked_by(walk.start, definitions) in ("ipairs", "inext")
        positions = {op.result for block in blocks for op in block.operations
                     if isinstance(op, (ir.Pick, ir.IterationPick)) and op.bundle in stepped and op.index == 0} \
            if sequence else set()
    else:
        taken |= {op.value for op in header.operations if isinstance(op, ir.NumericNext)}
        positions = set(taken)

    # and so is a local holding one
    stored = {op.binding for block in blocks for op in block.operations
              if isinstance(op, ir.Store) and op.value in positions}
    positions |= {op.result for block in blocks for op in block.operations
                  if isinstance(op, ir.Load) and op.binding in stored}

    held: set[object] = set()
    changed = True
    while changed:
        changed = False
        for block in blocks:
            for op in block.operations:
                if isinstance(op, ir.Store):
                    if op.value in taken and op.binding not in held:
                        held.add(op.binding)
                        changed = True
                    continue
                if isinstance(op, ir.Load):
                    found = op.binding in held
                elif isinstance(op, ir.IterationStep):
                    # the elements of a table a run builds are those of every run's, at the one site the runs build
                    # it at, so a loop inside the body walking one names nothing apart for the run
                    continue
                else:
                    found = any(value in taken for value in ir.operands(op))
                if found and not taken.issuperset(ir.results(op)):
                    taken.update(ir.results(op))
                    changed = True

    def named(key: ir.Value) -> bool:
        if key not in taken or key in positions:
            return False
        # a number worked out is a position or a cell of a grid, which no run names apart from the others
        made = definitions.get(key)
        return not isinstance(made, ir.Compute) or made.operator == ir.Operator.CONCATENATE
    body = {result for block in blocks for op in block.operations for result in ir.results(op)}

    def owner_of(value: ir.Value) -> Optional[Owner]:
        """The table an access of the body is of, as the solve can tell it where the loop is entered: a table the
        body makes or reads of another's field is none it can."""
        if value not in body:
            return Outside(value)
        loaded = definitions.get(value)
        if not isinstance(loaded, ir.Load):
            return None
        binding = loaded.binding
        if isinstance(binding, GlobalRef) and binding.name == "_ENV":
            return Environment()
        if isinstance(binding, (LocalRef, UpvalueRef, GlobalRef, ir.Cell)):
            return AtEntry(binding)
        return None
    contained = _contained(function, definitions)
    owners: set[Owner] = set()
    # a call of a function a run names reads it by that name first, `_ENV[name]()`
    for block in blocks:
        for op in block.operations:
            if not isinstance(op, (ir.StoreIndex, ir.LoadIndex)) or not named(op.key) or op.owner in contained:
                continue
            owner = owner_of(op.owner)
            if owner is not None:
                owners.add(owner)
    return frozenset(owners)


def loop_shapes(function: ir.Function[ir.Solved]) -> dict[int, LoopShape]:
    """By header block, each loop of the function whose runs can be solved apart: entered only at its header, from
    the block before it, with a way round, no value its body makes used past it, and a body that names something by
    what each run takes of a table other code can see (_named_owners)."""
    blocks = {block.index: block for block in function.blocks}
    predecessors: dict[int, list[int]] = defaultdict(list)
    for block in function.blocks:
        for successor in set(ir.successors(block.end)):
            predecessors[successor].append(block.index)
    definitions = {result: op for block in function.blocks for op in block.operations for result in ir.results(op)}
    defined_in = {result: block.index for block in function.blocks for op in block.operations
                  for result in ir.results(op)}
    uses = {index: [value for op in blocks[index].operations for value in ir.operands(op)]
            + list(ir.operands(blocks[index].end)) for index in blocks}
    found: dict[int, LoopShape] = {}
    for before in function.blocks:
        if not isinstance(before.end, ir.Jump) or not before.operations:
            continue
        header = blocks[before.end.target]
        walk: Walked | Counted | None = None
        loop: Optional[int] = None
        for op in before.operations:
            if isinstance(op, ir.IterationStart) and any(
                    isinstance(step, ir.IterationStep) and step.start == op.result for step in header.operations):
                # a walk of a table's keys meets them in an order the solve doesn't know
                if _walked_by(op, definitions) in ("pairs", "next"):
                    continue
                walk, loop = Walked(op), op.loop
            elif isinstance(op, ir.NumericState) and any(
                    isinstance(step, ir.NumericNext) and step.state == op.result for step in header.operations):
                counted = _counted(function, op, definitions)
                if counted is not None:
                    walk = counted
                    loop = next(step.loop for step in header.operations
                                if isinstance(step, ir.NumericNext) and step.state == op.result)
        if walk is None or loop is None:
            continue
        back = [index for index in predecessors[header.index] if index != before.index]
        if not back:
            continue
        body = _natural_blocks(header.index, back, predecessors)
        # a block outside the loop that leads to its header too would take everything up to the function's start
        # into the body
        if before.index in body or function.blocks[0].index in body or any(
                index not in body for block in body if block != header.index for index in predecessors[block]):
            continue
        if any(defined_in.get(value) in body for index, used in uses.items() if index not in body for value in used):
            continue
        owners = _named_owners(function, [blocks[index] for index in sorted(body)], walk, header, definitions)
        if not owners:
            continue
        found[header.index] = LoopShape(loop, walk, header.index, before.index, body, owners)
    return found
