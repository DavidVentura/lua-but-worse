"""How each loop of a function over an iterator steps: an all() loop or a pairs or ipairs loop that walks its table
itself, which is every one no __pairs or __ipairs can take over, with how each step holds what it gives, or a loop
calling what pairs or ipairs gave."""
from dataclasses import dataclass
from enum import Enum, auto
from types import MappingProxyType
from typing import AbstractSet, Callable, Mapping, Optional

from . import ir
from .bindings import BindingKind, Bindings
from .definitions import Definitions
from .flow_facts import FunctionFacts, operation_key
from .lattice import NIL, STR, TAB, only
from .slots import Elements, Kept, read_elements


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


class Walked(Enum):
    """What an all() loop can walk, which picks its step."""
    # tables or nil: a step finds its place again where the body removed the element it gave last, unless lent
    TABLES = auto()
    # strings or nil: a step gives the next character, which nothing the body does can move
    STRINGS = auto()
    # either: the generic step tells them apart
    EITHER = auto()


@dataclass(frozen=True)
class AllWalk:
    """An all() loop."""
    walked: Walked
    # each element lent from the table, which the body leaves alone
    borrowed: bool
    # what every table walked keeps its elements as, for a typed step; None for the generic one
    elements: Optional[Kept]
    # the step keeps a reference of the element it gave last, to find its place again
    keeps_last: bool


@dataclass(frozen=True)
class TableWalk:
    """A pairs or ipairs loop that walks its table itself (walk_steps)."""
    step: WalkStep
    # a counted pairs step keeps its key to find its place again; an ipairs step finds it from its cursor alone
    keeps_last: bool


@dataclass(frozen=True)
class CalledWalk:
    """A loop calling what pairs or ipairs gave."""


IteratorPlan = AllWalk | TableWalk | CalledWalk


def _walked(types: int) -> Walked:
    if not types & STR:
        return Walked.TABLES
    return Walked.STRINGS if only(types, STR | NIL) else Walked.EITHER


def _lends_element(function: ir.Function[ir.Lowered], state: ir.Value, borrowed_loops: AbstractSet[int],
                   held: Bindings, defined: Definitions) -> bool:
    step = next((op for block in function.blocks for op in block.operations
                 if isinstance(op, ir.IteratorNext) and op.state == state), None)
    if step is None or step.loop not in borrowed_loops:
        return False
    # the loop variable has to be the one lending the element
    for block in function.blocks:
        for op in block.operations:
            if isinstance(op, ir.Store) and held.kind(op.binding) == BindingKind.ELEMENT:
                source = defined.operation(op.value)
                if isinstance(source, ir.Pick) and source.bundle == step.result:
                    return True
    return False


def iterator_plans(function: ir.Function[ir.Lowered], facts: FunctionFacts, walks: Mapping[ir.Value, WalkStep],
                   borrowed_loops: AbstractSet[int], held: Bindings, defined: Definitions,
                   elements_read: Callable[[frozenset[int]], Elements]) -> Mapping[ir.Value, IteratorPlan]:
    """How each loop over an iterator steps, by its state."""
    plans: dict[ir.Value, IteratorPlan] = {}
    for block in function.blocks:
        for op in block.operations:
            if not isinstance(op, ir.IteratorState):
                continue
            if op.kind == ir.IteratorKind.ALL:
                walked = _walked(facts.get(op.table))
                borrowed = walked == Walked.TABLES and _lends_element(function, op.result, borrowed_loops, held, defined)
                # the typed steps take only a table or nil
                elements = read_elements(facts.shape(op.table), facts.get(op.table), elements_read) \
                    if only(facts.get(op.table), TAB | NIL) else None
                plans[op.result] = AllWalk(walked, borrowed, elements, not borrowed and walked != Walked.STRINGS)
            elif op.result in walks:
                step = walks[op.result]
                plans[op.result] = TableWalk(step, step == WalkStep.COUNTED and op.kind.visit == ir.Visit.ENTRIES)
            else:
                plans[op.result] = CalledWalk()
    return MappingProxyType(plans)
