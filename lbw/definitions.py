"""Where each value of a lowered function is made: the block and position of the operation giving it, and that
operation."""
from dataclasses import dataclass
from types import MappingProxyType
from typing import Mapping, NamedTuple, Optional

from . import ir


class Position(NamedTuple):
    """An operation's place in a function: its block, and its index among the block's operations, the block's end
    being at the index past its last operation."""
    block: int
    at: int


@dataclass(frozen=True, slots=True)
class Defined:
    position: Position
    operation: ir.Operation[ir.Lowered]


@dataclass(frozen=True)
class Definitions:
    at: Mapping[ir.Value, Defined]

    def __contains__(self, value: ir.Value) -> bool:
        return value in self.at

    def __getitem__(self, value: ir.Value) -> Defined:
        return self.at[value]

    def get(self, value: ir.Value) -> Optional[Defined]:
        return self.at.get(value)

    def operation(self, value: ir.Value) -> Optional[ir.Operation[ir.Lowered]]:
        """The operation giving the value, if one of the function's reachable blocks does: a parameter's or a
        captured value's is none."""
        found = self.at.get(value)
        return found.operation if found is not None else None

    def allocation(self, table: ir.Value) -> ir.Allocate[ir.Lowered]:
        found = self.operation(table)
        assert isinstance(found, ir.Allocate), "a table built here is an Allocate's"
        return found


def definitions(function: ir.Function[ir.Lowered]) -> Definitions:
    found = {}
    for block in function.blocks:
        for i, op in enumerate(block.operations):
            for value in ir.results(op):
                found[value] = Defined(Position(block.index, i), op)
    return Definitions(MappingProxyType(found))
