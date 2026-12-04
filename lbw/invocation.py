from typing import Callable

from . import ir
from .effect_facts import runs_code
from .lattice import TAB, Shapes, TypeSummaries, operator_metamethods
from .valueflow import Table, _callable


class Invocations:
    def __init__(self, summaries: TypeSummaries, types: Callable[[ir.Value], int],
                 shapes: Callable[[ir.Value], Shapes]):
        self.summaries, self.types, self.shapes = summaries, types, shapes

    def handles(self, value: ir.Value, names: tuple[str, ...]) -> bool:
        if not names or not self.types(value) & TAB:
            return False
        shapes, flow = self.shapes(value), self.summaries.flow
        if flow is None or shapes.unknown or not shapes.sites:
            return self.summaries.may_define(*names)
        return any(_callable(handler)
                   for site in shapes.sites for meta in flow.metatable(site) if isinstance(meta, Table)
                   for name in names for handler in flow.field(meta.site, name.encode("latin1"))
                   | flow.string_writes(meta.site))

    def operator(self, op: ir.Compute) -> bool:
        names = operator_metamethods(op.operator.value, len(op.inputs))
        return any(self.handles(value, names) for value in op.inputs)

    def runs_code(self, op: ir.Operation) -> bool:
        return runs_code(op, self.summaries, self.operator)
