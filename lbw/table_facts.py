from typing import Optional

from . import ir
from .lattice import Shapes
from .valueflow import AbstractValue, Primitive, Str, Table, ValueFlow


class TableFacts:
    def __init__(self, flow: Optional[ValueFlow]):
        self.flow = flow

    def handlers(self, shapes: Shapes, names: tuple[str, ...]) -> Optional[frozenset[AbstractValue]]:
        if self.flow is None or shapes.unknown or not shapes.sites:
            return None
        return self.flow.handlers(shapes.sites, names)

    def plain(self, values: frozenset[AbstractValue], mode: ir.IndexMode) -> bool:
        if any(isinstance(value, Str) or value == Primitive.STRING for value in values):
            return False
        if mode == ir.IndexMode.RAW:
            return True
        sites = frozenset(value.site for value in values if isinstance(value, Table))
        if not sites:
            return True
        handlers = self.handlers(Shapes(sites), ('__index', '__newindex'))
        return handlers is not None and all(handler == Primitive.NIL for handler in handlers)
