"""What the emitted code releases and moves, decided before the emitter runs. So far: where the reference each value
is held, which an operation that is the value's last use takes over rather than copying, as long as nothing reads
where it is held after."""
from types import MappingProxyType
from typing import Mapping, Optional

from . import ir
from .bindings import BindingKind, Bindings, Live, is_local
from .borrows import Borrows
from .definitions import Definitions
from .representation import Repr, Representations
from .resolve import FunctionInfo, LocalRef
from .uses import Bundle


class _Holders:
    def __init__(self, function: ir.Function[ir.Lowered], info: FunctionInfo, defined: Definitions,
                 bundles: Mapping[ir.Value, Bundle], held: Bindings, borrows: Borrows, reprs: Representations):
        self.info = info
        self.defined = defined
        self.bundles = bundles
        self.held = held
        self.borrows = borrows
        self.reprs = reprs
        self.params = frozenset(function.params)

    def slot_local(self, binding: Live) -> bool:
        """Whether a local is held in a slot of the frame's, whose reference it owns."""
        if not isinstance(binding, (LocalRef, ir.Cell)) or not is_local(binding, self.info):
            return False
        kind = self.held.kind(binding)
        if kind is None and isinstance(binding, LocalRef) and binding in self.params:
            return binding.var.reassigned
        return kind in (None, BindingKind.SLOT)

    def read_from(self, value: ir.Value) -> Optional[ir.Value | Live]:
        """What a value is, read as it is where it is held, when it is that without a local of its own: the value it
        renames, or the local a load of it reads."""
        if self.reprs.values[value].owned or value in self.borrows.snapshots:
            return None
        match self.defined.operation(value):
            case ir.Alias(_, source) | ir.Pick(_, source, 0) if source not in self.bundles:
                return source
            case ir.Load(_, binding) if self.slot_local(binding):
                return binding
        return None

    def holder(self, value: ir.Value) -> Optional[Live]:
        while not self.reprs.values[value].owned:
            borrowed = self.held.borrows.get(value)
            if borrowed is None:
                return None
            source = borrowed[0]
            if isinstance(source, ir.Value) and self.read_from(value) == source:
                value = source
                continue
            # the value is the local's slot itself, read where it is
            if self.slot_local(source) and self.reads_local(value, source):
                return source
            return None
        return value if self.reprs.values[value].repr == Repr.VALUE else None

    def reads_local(self, value: ir.Value, binding: Live) -> bool:
        read = self.read_from(value)
        while isinstance(read, ir.Value):
            read = self.read_from(read)
        return read == binding


def reference_holders(function: ir.Function[ir.Lowered], info: FunctionInfo, defined: Definitions,
                      bundles: Mapping[ir.Value, Bundle], held: Bindings, borrows: Borrows,
                      reprs: Representations) -> Mapping[ir.Value, Live]:
    """By value, where the reference it is is held: a slot of its own, of the value it renames, or of the local it
    was read from; absent where it holds none of a slot's."""
    holders = _Holders(function, info, defined, bundles, held, borrows, reprs)
    found = {}
    for value in reprs.values:
        holder = holders.holder(value)
        if holder is not None:
            found[value] = holder
    return MappingProxyType(found)
