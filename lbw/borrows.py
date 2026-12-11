"""How long each value the emitted code reads where something else holds it stays valid, and which of those keep a
reference of their own (a snapshot) because an operation before their last use can change or free what holds them."""
from dataclasses import dataclass
from enum import Enum, auto
from types import MappingProxyType
from typing import TYPE_CHECKING, AbstractSet, Callable, Iterable, Iterator, Mapping, Optional

from . import ir
from .bindings import BindingKind, Bindings, is_local
from .callplan import CallPlan, Dispatched, Expanded, JoinedNumber, OptionalValue
from .definitions import Definitions, Position
from .flow_facts import FunctionFacts, OperationKey, operation_key
from .idioms import Idioms
from .lattice import NIL, TAB, only
from .resolve import Binding, FunctionInfo, GlobalRef, HeaderRef, LocalRef, UpvalueRef
from .table_writes import METATABLE_KEYS, Keys, OperationEffect, TableWrites
from .uses import UNUSED_SKIPPED, Bundle, Uses
from .valueflow import AccessChain

if TYPE_CHECKING:
    from .codegen import Dispatch


class Validity(Enum):
    ALWAYS = auto()     # held by the caller, the closure or the constant pool for the whole call
    BINDING = auto()    # read from a local's slot: valid until the local is stored to
    MUTABLE = auto()    # valid until any code that could free it runs


@dataclass(frozen=True)
class FieldSource:
    """Where a MUTABLE value was read: keys of the tables owner can be, or of those along their __index chains, which
    `sites` are all of; None when a read can find what no table holds, an __index function's result."""
    owner: ir.Value
    keys: Keys
    sites: Optional[frozenset[int]]


@dataclass(frozen=True)
class GlobalSource:
    binding: GlobalRef


class Disturbance(Enum):
    """Why an operation can free a value borrowed across it, so the value takes a reference of its own."""
    # it calls what the flow can't name, a function or a metamethod
    DYNAMIC = "dynamic callee"
    # the analyses can't place what it writes
    UNKNOWN = "analysis imprecision"
    # it may write the key the value was read by to a table the value can have been read from
    WRITE = "write to the same key of the same sites"
    # it may assign the global the value, or the table it was read from, was read from
    GLOBAL = "global write"
    # it stores to the local the table the value was read from was in
    BINDING = "store to the owner's local"


# what a borrowed value was read from, whose change can free it: a binding or a bundle, or where a read of a field
# or a global found it
ValueSource = Binding | ir.Cell | FieldSource | GlobalSource | ir.Value


@dataclass(frozen=True)
class Held:
    """How long a value, read where it is held, stays valid there."""
    validity: Validity
    # the binding a BINDING value was read from, where a MUTABLE one was
    source: Optional[ValueSource] = None
    # a cart constant: no reference to count
    pinned: bool = False


ALWAYS = Held(Validity.ALWAYS)


@dataclass(frozen=True)
class CartEffects:
    """What the cart's analyses found a function's operations do, which values borrowed across them are checked
    against."""
    operations: Mapping[OperationKey, OperationEffect]
    # the operators effects.py follows as calls
    callees: AbstractSet[ir.Value]
    writes: TableWrites
    read_sites: Callable[[frozenset[int], AccessChain], Optional[frozenset[int]]]
    dispatches: Mapping[ir.Value, "Dispatch"]
    # globals the flow typed, which a read finds in G
    typed_globals: AbstractSet[str]
    is_builtin: Callable[[str], bool]


@dataclass(frozen=True)
class Borrows:
    # how long each value read where it is held stays valid there, after any snapshot; those absent are ALWAYS
    held: Mapping[ir.Value, Held]
    # why each value that keeps a reference of its own does
    snapshots: Mapping[ir.Value, Disturbance]
    # the method calls whose method can replace itself in its receiver while it runs
    disturbed_methods: frozenset[ir.Value]

    def of(self, value: ir.Value) -> Held:
        return self.held.get(value, ALWAYS)


@dataclass(frozen=True)
class Defined:
    """What a value is given where it is defined: held as `held`, and whether a snapshot can be taken of it there or it
    is the very item it copies."""
    held: Held
    snapshots: bool


def _expanded(plan: Optional[CallPlan]) -> bool:
    return isinstance(plan, Expanded) or isinstance(plan, OptionalValue) and not plan.as_value \
        or isinstance(plan, JoinedNumber) and plan.wanted is None and not plan.as_value


class _Borrows:
    def __init__(self, function: ir.Function[ir.Lowered], info: FunctionInfo, facts: FunctionFacts,
                 defined: Definitions, used: Uses, bundles: Mapping[ir.Value, Bundle], held: Bindings,
                 idioms: Idioms, calls: Mapping[ir.Value, CallPlan], cart: CartEffects):
        self.function = function
        self.info = info
        self.facts = facts
        self.defined = defined
        self.used = used
        self.bundles = bundles
        self.locals = held
        self.idioms = idioms
        self.calls = calls
        self.cart = cart
        self.blocks = {block.index: block for block in function.blocks}
        self.predecessors: dict[int, list[int]] = {block.index: [] for block in function.blocks}
        for block in function.blocks:
            for successor in ir.successors(block.end):
                self.predecessors[successor].append(block.index)
        # a value's validity reads that of the table it was read from, found first
        self.found: dict[ir.Value, Held] = {}
        self.snapshots: dict[ir.Value, Disturbance] = {}

    # ---- what operations can do to borrowed values ----

    def effect(self, op: ir.Operation[ir.Lowered]) -> OperationEffect:
        return self.cart.operations[operation_key(op)]

    def invokes(self, op: ir.Operation[ir.Lowered]) -> bool:
        """Whether op is a call, or an operator that may run a metamethod, which effects.py follows as one."""
        return isinstance(op, ir.Call) or isinstance(op, ir.Compute) and op.result in self.cart.callees

    def runs_code(self, op: ir.Operation[ir.Lowered]) -> bool:
        # running cart code can reassign globals and boxes or free any table
        if self.invokes(op):
            return not self.effect(op).effects.preserves_values
        return self.facts.operation_facts[operation_key(op)].invokes

    def frees(self, op: ir.Operation[ir.Lowered]) -> bool:
        if self.runs_code(op):
            return True
        match op:
            case ir.StoreIndex() | ir.Append() | ir.AppendResults() | ir.SetMetatable():
                return operation_key(op) not in self.idioms.constructors
            case ir.Store(binding, _):
                # storing over a local's reference can free the table it held, and everything read from it
                return (self.locals.kind(binding) or BindingKind.SLOT) not in (BindingKind.NUM, BindingKind.SCALAR)
        return False

    def snapshot_reason(self, value: ir.Value, validity: Validity,
                        source: Optional[ValueSource]) -> Optional[Disturbance]:
        """Why a load must keep what it observed: operations that can run after it and before one of its uses, or
        the one it's passed to, can change or free its source."""
        if validity == Validity.ALWAYS:
            return None
        uses = self.used.storage.get(value, frozenset())
        if not uses:
            return None
        for op, before_use in self.span(self.defined[value].position, uses):
            reason = self.disturbance(op, before_use, validity, source)
            if reason is not None:
                return reason
        return None

    def span(self, definition: Position,
             uses: AbstractSet[Position]) -> Iterator[tuple[ir.Operation[ir.Lowered], bool]]:
        """The operations that can run after a value's definition and before one of its uses, each with whether a
        use can follow it rather than it being the last one to read the value."""
        last: dict[int, int] = {}
        for block_index, at in uses:
            last[block_index] = max(last.get(block_index, -1), at)
        crossing = any(block_index != definition.block for block_index in last)
        operations = self.blocks[definition.block].operations
        for i in range(definition.at + 1, len(operations)):
            if not crossing and i > last[definition.block]:
                break
            yield operations[i], crossing or i < last[definition.block]
        if not crossing:
            return
        through = self.between(definition.block, frozenset(last) - {definition.block})
        for block in self.function.blocks:
            if block.index in through:
                for op in block.operations:
                    yield op, True
            elif block.index in last and block.index != definition.block:
                at = last[block.index]
                for i in range(min(at + 1, len(block.operations))):
                    yield block.operations[i], i < at

    def between(self, start: int, ends: frozenset[int]) -> frozenset[int]:
        """The blocks a path from start's end to the start of one of ends passes through whole, without passing
        start again: a value start defines is the one each of them sees."""
        forward = self.reach(ir.successors(self.blocks[start].end), lambda b: ir.successors(self.blocks[b].end), start)
        backward = self.reach((p for end in ends for p in self.predecessors[end]), lambda b: self.predecessors[b],
                              start)
        return forward & backward

    @staticmethod
    def reach(first: Iterable[int], following: Callable[[int], Iterable[int]], start: int) -> frozenset[int]:
        found: set[int] = set()
        pending = [b for b in first if b != start]
        while pending:
            b = pending.pop()
            if b in found:
                continue
            found.add(b)
            pending.extend(n for n in following(b) if n != start and n not in found)
        return frozenset(found)

    def disturbance(self, op: ir.Operation[ir.Lowered], before_use: bool, validity: Validity,
                    source: Optional[ValueSource]) -> Optional[Disturbance]:
        if validity == Validity.BINDING and isinstance(op, ir.Store) and op.binding == source and before_use:
            return Disturbance.BINDING
        if validity == Validity.MUTABLE and (before_use or self.runs_code(op)):
            reason = self.disturbs(op, source)
            if reason is not None:
                return reason
        if validity == Validity.MUTABLE and isinstance(source, ir.Value) and source in self.bundles \
                and op is self.bundles[source].consumer and before_use:
            return Disturbance.UNKNOWN
        if validity == Validity.BINDING and isinstance(source, LocalRef) and source.var.boxed and self.runs_code(op):
            return Disturbance.BINDING
        return None

    def disturbs(self, op: ir.Operation[ir.Lowered], source: Optional[ValueSource]) -> Optional[Disturbance]:
        """Why op can free a value read from source, if it can: a field's by writing that key of a table it can have
        been read from, or by freeing that table; a global's by assigning it. What the table writes and effects
        analyses can't place is freed by any operation that frees anything."""
        match source:
            case FieldSource(owner, keys, sites) if sites is not None:
                writes = self.effect(op).writes
                if writes.anything:
                    return self.unfollowed(op)
                if writes.affects(sites, keys):
                    return Disturbance.WRITE
                return self.owner_disturbed(op, owner)
            case GlobalSource(binding):
                if isinstance(op, ir.Store):
                    return Disturbance.GLOBAL if op.binding == binding else None
                if not self.invokes(op):
                    return self.unfollowed(op) if self.runs_code(op) else None
                effect = self.effect(op).effects
                if effect.invalidates_all_bindings:
                    return self.unfollowed(op)
                return Disturbance.GLOBAL if binding in effect.global_writes else None
        return self.unfollowed(op) if self.frees(op) else None

    def unfollowed(self, op: ir.Operation[ir.Lowered]) -> Disturbance:
        """Why the analyses can't tell what op does to a borrowed value: it calls what the flow can't name, or they
        lose track of it."""
        if self.invokes(op):
            assert isinstance(op, (ir.Call, ir.Compute))
            dispatch = self.cart.dispatches.get(op.result)
            named = isinstance(op, ir.Call) and isinstance(op.target, (ir.Direct, ir.Builtin)) \
                or dispatch is not None and not dispatch.guarded
            return Disturbance.UNKNOWN if named else Disturbance.DYNAMIC
        return Disturbance.DYNAMIC if self.runs_code(op) else Disturbance.UNKNOWN

    def owner_disturbed(self, op: ir.Operation[ir.Lowered], owner: ir.Value) -> Optional[Disturbance]:
        """Why op can free the table a value was read from: what holds it is overwritten. A value borrowed from it
        keeps it live (with_sources), so only where it was itself borrowed from matters."""
        held = self.of(owner)
        if held.pinned or held.validity == Validity.ALWAYS:
            return None
        if held.validity == Validity.BINDING:
            if isinstance(op, ir.Store) and op.binding == held.source:
                return Disturbance.BINDING
            if isinstance(held.source, LocalRef) and held.source.var.boxed and self.runs_code(op):
                return Disturbance.BINDING
            return None
        return self.disturbs(op, held.source)

    def field_source(self, owner: ir.Value, key: ir.Value, result: ir.Value) -> Optional[FieldSource]:
        """Where a read of a table's key finds its value, when that's only fields of known tables."""
        facts = self.facts.operation_facts[result]
        if not only(self.facts.get(owner), TAB | NIL) or facts.invokes:
            return None
        assert facts.chain is not None
        sites = self.cart.read_sites(self.cart.writes.sites(self.function.index, owner), facts.chain)
        keys = self.cart.writes.keys(self.function.index, key)
        return FieldSource(owner, keys | METATABLE_KEYS | {b"__index"}, sites)

    def method_disturbed(self, op: ir.Call[ir.Lowered]) -> Optional[Disturbance]:
        """Why a method call can free the closure it found before the method returns, if it can."""
        assert isinstance(op.target, ir.Method)
        receiver = op.arguments.prefix[0]
        chain = self.facts.operation_facts[op.result].chain
        assert chain is not None
        sites = self.cart.read_sites(self.cart.writes.sites(self.function.index, receiver), chain)
        return self.disturbs(op, FieldSource(receiver, frozenset({op.target.name}) | METATABLE_KEYS | {b"__index"},
                                             sites))

    # ---- how each value is held ----

    def load(self, binding: Binding | ir.Cell) -> Defined:
        if is_local(binding, self.info):
            match self.locals.kind(binding) or BindingKind.SLOT:
                case BindingKind.PARAM:
                    return Defined(ALWAYS, True)
                case BindingKind.ELEMENT:
                    element, = self.locals.borrows[binding]
                    assert isinstance(element, ir.Value)
                    return Defined(self.of(element), False)
                case BindingKind.BOX:
                    return Defined(Held(Validity.MUTABLE), True)
            return Defined(Held(Validity.BINDING, binding), True)
        match binding:
            case UpvalueRef(var, _):
                return Defined(Held(Validity.MUTABLE) if var.boxed else ALWAYS, True)
            case GlobalRef("_ENV"):
                return Defined(ALWAYS, True)
            case GlobalRef(name) if name not in self.cart.typed_globals and self.cart.is_builtin(name):
                return Defined(ALWAYS, False)
            case HeaderRef():
                return Defined(ALWAYS, False)
            case GlobalRef():
                return Defined(Held(Validity.MUTABLE, GlobalSource(binding)), True)
        raise AssertionError(f"unhandled binding {binding!r}")

    def pick(self, bundle: ir.Value, index: int) -> Defined:
        if bundle not in self.bundles:
            # a builtin lowered to its own operation gives exactly its one value
            return Defined(self.of(bundle), True) if index == 0 else Defined(ALWAYS, False)
        if _expanded(self.calls.get(bundle)):
            # the expansion is freed once its consumer has run
            return Defined(Held(Validity.MUTABLE, bundle), True)
        # varargs, and what a call or a step gave, are the caller's or the frame's for the whole call
        return Defined(ALWAYS, False)

    def given(self, op: ir.Operation[ir.Lowered]) -> Optional[Defined]:
        match op:
            case ir.Constant(_, value):
                return Defined(Held(Validity.ALWAYS, pinned=isinstance(value, bytes)), False)
            case ir.Load(_, binding):
                return self.load(binding)
            case ir.Alias(_, value):
                return Defined(self.of(value), True)
            case ir.LoadIndex(result, owner, key, mode) if mode != ir.IndexMode.RAW:
                return Defined(Held(Validity.MUTABLE, self.field_source(owner, key, result)), True)
            case ir.Pick(_, bundle, index):
                return self.pick(bundle, index)
        return None

    def of(self, value: ir.Value) -> Held:
        found = self.found.get(value)
        if found is not None:
            return found
        op = self.defined.operation(value)
        given = self.given(op) if op is not None else None
        held = ALWAYS if given is None else given.held
        if given is not None and given.snapshots and not held.pinned:
            reason = self.snapshot_reason(value, held.validity, held.source)
            if reason is not None:
                self.snapshots[value] = reason
                held = ALWAYS
        self.found[value] = held
        return held


def borrows(function: ir.Function[ir.Lowered], info: FunctionInfo, facts: FunctionFacts, defined: Definitions,
            used: Uses, bundles: Mapping[ir.Value, Bundle], held: Bindings, idioms: Idioms, calls: Mapping[ir.Value, CallPlan],
            cart: CartEffects) -> Borrows:
    """How each value the function reads is held, the snapshots it takes, and the methods that can replace
    themselves."""
    found = _Borrows(function, info, facts, defined, used, bundles, held, idioms, calls, cart)
    methods = set()
    for block in function.blocks:
        for op in block.operations:
            # reads nothing uses are never made
            if isinstance(op, UNUSED_SKIPPED) and op.result not in used:
                continue
            if operation_key(op) in idioms.folded:
                continue
            for value in ir.results(op):
                found.of(value)
            if isinstance(op, ir.Call) and isinstance(op.target, ir.Method) and isinstance(calls[op.result], Dispatched) \
                    and found.method_disturbed(op) is not None:
                methods.add(op.result)
    kept = {value: held for value, held in found.found.items() if held != ALWAYS}
    return Borrows(MappingProxyType(kept), MappingProxyType(dict(found.snapshots)), frozenset(methods))
