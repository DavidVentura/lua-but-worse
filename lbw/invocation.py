from typing import Callable, Generic

from . import ir
from .lattice import TAB, Shapes, TypeSummaries, operator_metamethods
from .table_facts import Access, TableFacts
from .valueflow import _callable


class Invocations(Generic[ir.Stage]):
    def __init__(self, summaries: TypeSummaries, types: Callable[[ir.Value], int],
                 shapes: Callable[[ir.Value], Shapes], definitions: dict[ir.Value, ir.Operation[ir.Stage]],
                 constants: dict[ir.Value, bytes | int | bool | None]):
        self.summaries, self.types, self.shapes = summaries, types, shapes
        self.definitions: dict[ir.Value, ir.Operation[ir.Stage]] = definitions
        self.constants = constants
        self.tables = TableFacts(summaries.flow, summaries)

    def handles(self, value: ir.Value, names: tuple[str, ...]) -> bool:
        if not names or not self.types(value) & TAB:
            return False
        handlers = self.tables.handlers(self.shapes(value), names)
        if handlers is None:
            return self.summaries.may_define(*names)
        return any(_callable(handler) for handler in handlers)

    def operator(self, op: ir.Compute[ir.Stage]) -> bool:
        """Whether an operator may call a metamethod; bitwise ones never do in pico-8."""
        names = operator_metamethods(op.operator.value, len(op.inputs))
        return any(self.handles(value, names) for value in op.inputs)

    def lookup(self, op: ir.Call[ir.Stage]) -> bool:
        if not isinstance(op.target, ir.Method):
            return False
        owner = op.arguments.prefix[0]
        return bool(self.types(owner) & TAB) and self.tables.index_invokes(
            self.shapes(owner), ir.IndexMode.LUA, op.target.name)

    def custom(self, kind: ir.IteratorKind, table: ir.Value) -> bool:
        if kind.metamethod is None:
            return False
        return self.handles(table, (kind.metamethod.decode(),))

    def iterator_state(self, state: ir.Value) -> ir.IteratorState[ir.Stage]:
        definition = self.definitions[state]
        assert isinstance(definition, ir.IteratorState)
        return definition

    def custom_state(self, kind: ir.IteratorKind, state: ir.Value) -> bool:
        return self.custom(kind, self.iterator_state(state).table)

    def runs_code(self, op: ir.Operation[ir.Stage]) -> bool:
        """Whether an operation other than a call may run the cart's own code."""
        match op:
            case ir.Compute():
                return self.operator(op)
            case ir.LoadIndex(_, owner, key, mode):
                return bool(self.types(owner) & TAB) and self.tables.index_invokes(
                    self.shapes(owner), mode, self.constants.get(key))
            case ir.StoreIndex(owner, key, _, mode):
                return bool(self.types(owner) & TAB) and self.tables.index_invokes(
                    self.shapes(owner), mode, self.constants.get(key), Access.WRITE)
            case ir.IteratorState(_, kind, table):
                return self.custom(kind, table)
            case ir.IteratorNext(_, kind, state, _, invokes_equality, _):
                if self.custom_state(kind, state):
                    return True
                if not invokes_equality:
                    return False
                contents = self.summaries.contents(self.shapes(self.iterator_state(state).table))
                if not contents.types & TAB:
                    return False
                handlers = self.tables.handlers(contents.shapes, ('__eq',))
                return self.summaries.may_define('__eq') if handlers is None else any(_callable(h) for h in handlers)
        return False
