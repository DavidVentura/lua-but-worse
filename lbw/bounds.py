"""Reads `t[i + c]` in a loop `for i = a, #t - d, s` that stay within 1..#t whatever t's elements are.

A read like that is of a present element when t's array has no holes and `#t` is its length, which valueflow decides
from what it finds of t's tables (Solver.within); this module only finds the reads and what bounds their index. Both
locals have to hold one value throughout, which the resolver tells: t neither reassigned nor captured, so the loop's
`#t` and every read are of the same table, and i reassigned only by the loop itself.
"""
from dataclasses import dataclass
from typing import Optional

from . import ir
from .resolve import LocalRef, Var

_ONE = 1 << 16


@dataclass(frozen=True)
class Bound:
    """What bounds the index of a read in a numeric for loop over a table's length."""
    start: int
    step: int
    # the read is of t[i + offset], and the loop runs i up to #t - trim
    offset: int
    trim: int

    def within(self, length: Optional[int]) -> bool:
        """Whether every index the loop reads a table of this length at is in 1..length; None for a length that
        isn't known, which only a bound holding at every length passes."""
        if length is None:
            return self.start + self.offset >= 1 and self.offset <= self.trim
        return all(1 <= i + self.offset <= length for i in range(self.start, length - self.trim + 1, self.step))


def _integer(bits: object) -> Optional[int]:
    """The integer a fix32 constant is, if it is one."""
    if type(bits) is not int:
        return None
    signed = (bits + (1 << 31)) % (1 << 32) - (1 << 31)
    return signed >> 16 if signed % _ONE == 0 else None


def _steady(binding: object) -> Optional[Var]:
    """The local a binding is, if it holds one value throughout its scope."""
    if not isinstance(binding, LocalRef) or binding.var.captured or binding.var.reassigned:
        return None
    return binding.var


def bounded_reads(function: ir.Function) -> dict[ir.Value, Bound]:
    """The results of the function's reads whose index a numeric for loop bounds by their table's length."""
    definitions = {result: op for block in function.blocks for op in block.operations for result in ir.results(op)}

    def constant(value: ir.Value) -> Optional[int]:
        op = definitions.get(value)
        return _integer(op.value) if isinstance(op, ir.Constant) else None

    def local(value: ir.Value) -> Optional[Var]:
        op = definitions.get(value)
        return _steady(op.binding) if isinstance(op, ir.Load) else None

    def length_of(value: ir.Value) -> Optional[tuple[Var, int]]:
        """The local whose length a loop's stop is, less how much."""
        op = definitions.get(value)
        match op:
            case ir.Compute(_, ir.Operator.LENGTH, (table,)) if local(table) is not None:
                return local(table), 0
            case ir.Compute(_, ir.Operator.SUBTRACT, (length, trim)) if constant(trim) is not None:
                found = length_of(length)
                return (found[0], found[1] + constant(trim)) if found is not None else None
        return None

    def index_of(value: ir.Value) -> Optional[tuple[Var, int]]:
        """The local a key is, plus how much."""
        if local(value) is not None:
            return local(value), 0
        match definitions.get(value):
            case ir.Compute(_, ir.Operator.ADD, (a, b)) if local(a) is not None and constant(b) is not None:
                return local(a), constant(b)
            case ir.Compute(_, ir.Operator.ADD, (a, b)) if constant(a) is not None and local(b) is not None:
                return local(b), constant(a)
            case ir.Compute(_, ir.Operator.SUBTRACT, (a, b)) if local(a) is not None and constant(b) is not None:
                return local(a), -constant(b)
        return None

    # each loop variable's table, start, step and trim
    loops: dict[Var, tuple[Var, int, int, int]] = {}
    states = {op.result: op for op in definitions.values() if isinstance(op, ir.NumericState)}
    nexts = {op.value: states.get(op.state) for op in definitions.values() if isinstance(op, ir.NumericNext)}
    for block in function.blocks:
        for op in block.operations:
            if not isinstance(op, ir.Store) or nexts.get(op.value) is None or _steady(op.binding) is None:
                continue
            state = nexts[op.value]
            start, step, stop = constant(state.start), constant(state.step), length_of(state.stop)
            if start is None or step is None or step <= 0 or stop is None:
                continue
            loops[op.binding.var] = (stop[0], start, step, stop[1])

    found = {}
    for block in function.blocks:
        for op in block.operations:
            if not isinstance(op, ir.LoadIndex):
                continue
            index = index_of(op.key)
            if index is None or index[0] not in loops:
                continue
            table, start, step, trim = loops[index[0]]
            if local(op.owner) == table:
                found[op.result] = Bound(start, step, index[1], trim)
    return found
