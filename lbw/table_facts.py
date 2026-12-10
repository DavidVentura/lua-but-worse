from typing import Optional

from .lattice import Shapes
from .valueflow import AbstractValue, ValueFlow


class TableFacts:
    def __init__(self, flow: Optional[ValueFlow]):
        self.flow = flow

    def handlers(self, shapes: Shapes, names: tuple[str, ...]) -> Optional[frozenset[AbstractValue]]:
        if self.flow is None or shapes.unknown or not shapes.sites:
            return None
        return self.flow.handlers(shapes.sites, names)
