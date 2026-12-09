"""The pairs and ipairs loops of a function that walk their table themselves rather than call what pairs or ipairs
gave: every one no __pairs or __ipairs can take over, by its state, with how each step holds what it gives."""
from enum import Enum, auto
from types import MappingProxyType
from typing import AbstractSet, Mapping

from . import ir
from .flow_facts import FunctionFacts, operation_key


class WalkStep(Enum):
    """How a pairs or ipairs loop that walks its table itself, rather than what __pairs or __ipairs gave, steps."""
    # each key and value counted, a pairs loop's key also kept to find its place again if the body moved it
    COUNTED = auto()
    # lent from the table, which the body can't write
    LENT = auto()


def walk_steps(function: ir.Function[ir.Lowered], facts: FunctionFacts,
               borrowed_loops: AbstractSet[int]) -> Mapping[ir.Value, WalkStep]:
    """By state, the pairs and ipairs loops that walk their table themselves, and how each steps: lending what it
    gives when the loop is one whose body leaves its table alone (effects.borrowed_loops)."""
    states = {op.result for block in function.blocks for op in block.operations
              if isinstance(op, ir.IteratorState) and op.kind.visit in (ir.Visit.ENTRIES, ir.Visit.SEQUENCE)
              and not facts.operation_facts[operation_key(op)].custom_iteration}
    return MappingProxyType({op.state: WalkStep.LENT if op.loop in borrowed_loops else WalkStep.COUNTED
                             for block in function.blocks for op in block.operations
                             if isinstance(op, ir.IteratorNext) and op.state in states})
