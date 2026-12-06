from typing import Optional
from enum import Enum
from dataclasses import dataclass

from . import ir
from .lattice import NO_SHAPES, Shapes, TypeSummaries
from .valueflow import AbstractValue, Primitive, Str, Table, ValueFlow, _functions


class Access(Enum):
    READ = 'read'
    WRITE = 'write'


@dataclass(frozen=True)
class Indexing:
    destinations: Shapes
    redirected: Shapes
    invokes: bool


class TableFacts:
    def __init__(self, flow: Optional[ValueFlow], summaries: Optional[TypeSummaries] = None):
        self.flow, self.summaries = flow, summaries

    def handlers(self, shapes: Shapes, names: tuple[str, ...]) -> Optional[frozenset[AbstractValue]]:
        if self.flow is None or shapes.unknown or not shapes.sites:
            return None
        return frozenset(handler for site in shapes.sites
                         for meta in self.flow.metatable(site) if isinstance(meta, Table)
                         for name in names for handler in self.flow.field(meta.site, name.encode('latin1'))
                         | self.flow.string_writes(meta.site))

    def indexing(self, shapes: Shapes, mode: ir.IndexMode, key: bytes | int | None = None,
                 access: Access = Access.READ) -> Indexing:
        if mode == ir.IndexMode.RAW:
            return Indexing(shapes, NO_SHAPES, False)
        name = '__newindex' if access == Access.WRITE else '__index'
        pending, seen = [shapes], set(shapes.sites)
        # gathered as sites, then made shapes once: an access of many tables can be redirected to as many
        redirected_sites: set[int] = set()
        unknown, invokes = False, False
        while pending:
            current = pending.pop()
            if isinstance(key, bytes) and self.flow is not None and not current.unknown:
                sites = frozenset(site for site in current.sites
                                  if key not in self.flow.constructed.get(site, ())
                                  or not self.flow.field(site, key)
                                  or Primitive.NIL in self.flow.field(site, key) | self.flow.string_writes(site))
                if current.sites and not sites:
                    continue
                current = Shapes(sites)
            handlers = self.handlers(current, (name,))
            if handlers is None:
                possible = self.summaries is None or self.summaries.may_define(name)
                invokes |= possible if access == Access.WRITE or self.summaries is None else self.summaries.may_call_index()
                unknown |= possible
                continue
            if any(_functions(handler) for handler in handlers):
                invokes = True
            for handler in handlers:
                if isinstance(handler, Table):
                    redirected_sites.add(handler.site)
                    if handler.site not in seen:
                        seen.add(handler.site)
                        pending.append(Shapes(frozenset({handler.site})))
        redirected = Shapes(frozenset(redirected_sites), unknown)
        return Indexing(shapes | redirected, redirected, invokes)

    def index_invokes(self, shapes: Shapes, mode: ir.IndexMode, key: bytes | int | None = None,
                      access: Access = Access.READ) -> bool:
        return self.indexing(shapes, mode, key, access).invokes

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
