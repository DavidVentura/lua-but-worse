"""What a build that checks kinds tests, decided before the emitter runs: each value an operation gives that the code
holds as an rt_value, and each parameter's argument, against the kinds the solve found it can be, where it found
something narrower than anything."""
from dataclasses import dataclass
from types import MappingProxyType
from typing import Mapping

from . import ir
from .c import KindChecks
from .definitions import Position
from .flow_facts import FunctionFacts
from .lattice import ANY, NONE
from .representation import Repr, Representations


@dataclass(frozen=True)
class CheckedKinds:
    # by operation, the values it gives that are tested once it has given them, each with what the solve found it can
    # be
    results: Mapping[Position, tuple[tuple[ir.Value, int], ...]]
    # by parameter, what the solve found its argument can be, which is tested on entry
    params: Mapping[int, int]


NO_CHECKS = CheckedKinds(MappingProxyType({}), MappingProxyType({}))


def tested(types: int) -> bool:
    """Whether a value the solve found can be these is tested: not one it found nothing for, or anything."""
    return types not in (NONE, ANY)


def _built_later(op: ir.Operation[ir.Lowered]) -> bool:
    # a constructor's table of a layout or of positional values is built where its last store is, which gives no value
    # of its own to test
    return isinstance(op, ir.Allocate) and not isinstance(op, ir.FoldedAllocate) and bool(op.keys or op.positional)


def _source_tested(op: ir.Operation[ir.Lowered], facts: FunctionFacts) -> bool:
    # an alias is its source's value, which was tested where it was given, so nothing new is learned by testing it
    # again unless the solve found the alias narrower than its source
    if not isinstance(op, ir.Alias):
        return False
    source = facts.get(op.value)
    return source != NONE and source & ~facts.get(op.result) == 0


def checked_kinds(function: ir.Function[ir.Lowered], facts: FunctionFacts, reprs: Representations,
                  mode: KindChecks) -> CheckedKinds:
    if mode != KindChecks.CHECKED:
        return NO_CHECKS
    results: dict[Position, tuple[tuple[ir.Value, int], ...]] = {}
    for block in function.blocks:
        for i, op in enumerate(block.operations):
            if _built_later(op) or _source_tested(op, facts):
                continue
            # numbers and booleans held unboxed were converted from values already checked here
            checked = tuple((value, facts.get(value)) for value in ir.results(op)
                            if value in reprs.values and reprs.values[value].repr not in (Repr.NUMBER, Repr.BOOLEAN)
                            and tested(facts.get(value)))
            if checked:
                results[Position(block.index, i)] = checked
    params = {i: facts.initial.get(binding, ANY) for i, binding in enumerate(function.params)}
    return CheckedKinds(MappingProxyType(results),
                        MappingProxyType({i: types for i, types in params.items() if tested(types)}))
