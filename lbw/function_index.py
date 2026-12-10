"""The shape of a lowered function's code, found once for the passes after the solve, which read the function through
it rather than each working out again what its operations are known by, what they give, where each value is made,
and what its loops and their bounds are."""
from functools import cached_property
from types import MappingProxyType
from typing import Mapping

from . import ir
from .bounds import Bounds, access_bounds
from .definitions import Defined, Definitions, Position
from .loops import Domain, domains

# what an operation is known by among a function's facts: its first result, or its id if it gives none. Compiling
# keeps both for an operation it keeps (controlflow.executable), so this is how a fact the solve found of an operation
# of the solved code is read for the operation of the lowered code it became
OperationKey = ir.Value | int


def operation_key(op: ir.Operation[ir.Stage]) -> OperationKey:
    results = ir.results(op)
    return results[0] if results else id(op)


class FunctionIndex:
    def __init__(self, function: ir.Function[ir.Lowered]):
        self.function = function
        operations: list[ir.Operation[ir.Lowered]] = []
        keys: list[OperationKey] = []
        results: list[tuple[ir.Value, ...]] = []
        at: dict[ir.Value, Defined] = {}
        for block in function.blocks:
            for i, op in enumerate(block.operations):
                made = ir.results(op)
                operations.append(op)
                keys.append(made[0] if made else id(op))
                results.append(made)
                if made:
                    defined = Defined(Position(block.index, i), op)
                    for value in made:
                        at[value] = defined
        # every operation of the blocks in order, with what each is known by and gives
        self.operations = tuple(operations)
        self.keys = tuple(keys)
        self.results = tuple(results)
        self.definitions = Definitions(MappingProxyType(at))
        self.blocks: Mapping[int, ir.Block[ir.Lowered]] = MappingProxyType({block.index: block for block in function.blocks})

    @cached_property
    def domains(self) -> tuple[Domain[ir.Lowered], ...]:
        return domains(self.function)

    @cached_property
    def bounds(self) -> Bounds:
        return access_bounds(self.function)
