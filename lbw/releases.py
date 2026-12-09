"""What the emitted code releases and moves, decided before the emitter runs: where the reference each value is
held, which an operation that is the value's last use takes over rather than copying, as long as nothing reads where
it is held after; which references each operation takes over; what is released after each operation, and on each
edge after its phis take what dies there."""
from collections import Counter
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, AbstractSet, Callable, Mapping, Optional, Sequence

from . import ir
from .bindings import BindingKind, Bindings, Live, is_local
from .borrows import Borrows
from .definitions import Definitions, Position
from .fieldcode import Reach
from .flow_facts import FunctionFacts, operation_key
from .idioms import Idioms
from .lattice import NIL, NUM, TAB, only
from .ownership import Ownerships
from .representation import Repr, Representations
from .resolve import BindingKey, FunctionInfo, LocalRef, binding_order
from .uses import UNUSED_SKIPPED, Bundle, Uses
from .value_liveness import Liveness
from .writes import AppendForm, CartWrites, StoreForm, append_form, counted_values, index_write, index_write_takes, store_form, \
    written_elements

if TYPE_CHECKING:
    from .codegen import ReturnKind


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


def sort_key(item: Live) -> tuple[int, int | BindingKey]:
    """The order items are released in: values, then cells, then locals."""
    match item:
        case ir.Value(index):
            return (0, index)
        case ir.Cell(index):
            return (1, index)
    return (2, binding_order(item))


@dataclass(frozen=True)
class Edge:
    """What an edge moves and releases: by phi of its target, where the reference it takes over from what dies on the
    edge is held, and what else dies there, released after the phis take their values."""
    moves: Mapping[ir.Value, Live]
    released: tuple[Live, ...]


NO_TAKES: Mapping[ir.Value, Optional[Live]] = MappingProxyType({})


@dataclass(frozen=True)
class Releases:
    # by operation, and by block end at the index past its last operation, each value it can hand on rather than
    # copy, with where the reference it takes over is held: None where something reads there after
    takes: Mapping[Position, Mapping[ir.Value, Optional[Live]]]
    # by operation, what dies there and was neither taken over nor never held, in the order it is released
    released: Mapping[Position, tuple[Live, ...]]
    # by edge, source block and target block
    edges: Mapping[tuple[int, int], Edge]
    # by store to a local or a global, how it goes, which what is live around it decides
    stores: Mapping[Position, StoreForm]

    def taken(self, position: Position) -> Mapping[ir.Value, Optional[Live]]:
        return self.takes.get(position, NO_TAKES)


@dataclass(frozen=True)
class FunctionWrites:
    """What deciding the takes reads of the function as the cart makes it."""
    # what a native entry of this body gives, None for a closure's body
    returns: Optional["ReturnKind"]
    # whether a closure of a function is made with what it captures: one that runs and has upvalues
    captures: Callable[[int], bool]


class _Planner:
    def __init__(self, function: ir.Function[ir.Lowered], info: FunctionInfo, facts: FunctionFacts,
                 defined: Definitions, used: Uses, held: Bindings, owners: Ownerships, reprs: Representations,
                 holders: Mapping[ir.Value, Live], idioms: Idioms, live: Liveness, cart: CartWrites,
                 writes: FunctionWrites):
        self.function = function
        self.info = info
        self.facts = facts
        self.defined = defined
        self.used = used
        self.held = held
        self.owners = owners
        self.reprs = reprs
        self.holders = holders
        self.idioms = idioms
        self.live = live
        self.cart = cart
        self.writes = writes
        self.params = frozenset(function.params)
        self.blocks = {block.index: block for block in function.blocks}
        # by constructor, the value each of its slots is given, as its stores give them
        self.constructed: dict[ir.Value, list[Optional[ir.Value]]] = {}
        self.takes: dict[Position, Mapping[ir.Value, Optional[Live]]] = {}
        self.released: dict[Position, tuple[Live, ...]] = {}
        self.edges: dict[tuple[int, int], Edge] = {}
        self.stores: dict[Position, StoreForm] = {}

    def ending(self, value: ir.Value, ending: AbstractSet[Live], held: AbstractSet[Live]) -> Optional[Live]:
        """Where the reference a value is holds it, when that is a slot nothing reads after: of the items `held`
        hold references, those in `ending` aren't read again."""
        holder = self.holders.get(value)
        if holder is None or holder not in ending:
            return None
        if not isinstance(holder, ir.Value) and holder not in held:
            return None
        return holder

    def run(self) -> Releases:
        for block in self.function.blocks:
            self.block(block)
        return Releases(MappingProxyType(self.takes), MappingProxyType(self.released), MappingProxyType(self.edges),
                        MappingProxyType(self.stores))

    def block(self, block: ir.Block[ir.Lowered]) -> None:
        uses_at = self.used.by_position[block.index]
        for (i, op), (live_after, live_before) in zip(enumerate(block.operations), self.live.block_liveness(block),
                                                      strict=True):
            position = Position(block.index, i)
            ending = self.live.with_sources(uses_at[i] | self.live.binding_uses(op)) - live_after
            takes = self.operation(op, position, live_after, live_before,
                                   lambda value: self.ending(value, ending, live_before))
            if takes:
                self.takes[position] = MappingProxyType(takes)
            taken = {holder for holder in takes.values() if holder is not None}
            defined = self.live.binding_definitions(op)
            # what wasn't live before this operation holds nothing, unless the operation filled it: a local's slot
            # isn't, since a store nothing reads is skipped
            results = set(ir.results(op))
            items = {item for item in self.live.with_sources(results | uses_at[i] | self.live.binding_uses(op) | defined)
                     if item in live_before or item in results
                     or item in defined and self.held.kind(item) != BindingKind.SLOT}
            released = items - live_after - taken
            if released:
                self.released[position] = tuple(sorted(released, key=sort_key))
        self.terminator(block, uses_at[len(block.operations)])

    def terminator(self, block: ir.Block[ir.Lowered], used: AbstractSet[Live]) -> None:
        # what dies with this block goes on its edges, after any phi there has read it
        live_out = self.live.live_out[block.index]
        dying = self.live.with_sources(used | self.live.phi_inputs(block)) - live_out
        match block.end:
            case ir.Return(values, _):
                held = live_out | self.live.with_sources(used)
                takes = self.returned(values, lambda value: self.ending(value, dying, held))
                if takes:
                    self.takes[Position(block.index, len(block.operations))] = MappingProxyType(takes)
            case end:
                for target in ir.successors(end):
                    self.edges[(block.index, target)] = self.edge(block, target, dying)

    def edge(self, source: ir.Block[ir.Lowered], target: int, dying: AbstractSet[Live]) -> Edge:
        # phis take their values before what the target doesn't need is released
        live_in = self.live.live_in[target]
        live_out = self.live.live_out[source.index]
        leaving = set(live_out - live_in) | (dying - live_in)
        phis = [(op.result, dict(op.incoming)[source.index]) for op in self.blocks[target].operations
                if isinstance(op, ir.Phi)]
        incoming_counts = Counter(incoming for _, incoming in phis)
        valued = {phi for phi, _ in phis if self.reprs.values[phi].repr == Repr.VALUE}
        moves: dict[ir.Value, Live] = {}
        for phi, incoming in phis:
            if phi not in valued or incoming_counts[incoming] != 1:
                continue
            holder = self.ending(incoming, leaving, live_out | dying)
            # a phi's own slot moves into none of them
            if holder is None or holder in valued:
                continue
            # what dies on this edge gives the phi its reference; its slot stays the value's, as another edge from
            # the same block may still release it
            moves[phi] = holder
            leaving.discard(holder)
        return Edge(MappingProxyType(moves), tuple(sorted(leaving, key=sort_key)))

    def operation(self, op: ir.Operation[ir.Lowered], position: Position, live_after: AbstractSet[Live],
                  live_before: AbstractSet[Live], ending: Callable[[ir.Value], Optional[Live]]) \
            -> dict[ir.Value, Optional[Live]]:
        """Each value the operation can hand on rather than copy, as the path the emitter writes it by does, with
        where the reference it takes over is held."""
        if isinstance(op, UNUSED_SKIPPED) and op.result not in self.used:
            return {}
        key = operation_key(op)
        if key in self.idioms.data_runs or key in self.idioms.folded:
            return {}
        if isinstance(op, ir.Store) and key in self.idioms.appends:
            self.stores[position] = StoreForm.APPEND if op.binding in live_after else StoreForm.SKIPPED
            return {}
        match op:
            case ir.Store(binding, value):
                form = store_form(binding, self.info, self.held, self.params, live_after, live_before,
                                  self.cart.globals)
                self.stores[position] = form
                return {value: ending(value)} if form.stores_slot else {}
            case ir.StoreIndex(owner, _, value) if key in self.idioms.constructors:
                pending = self.constructed[owner]
                pending[self.idioms.constructors[key].slot] = value
                if self.idioms.constructor_ends[owner] != position:
                    return {}
                del self.constructed[owner]
                return self.built(self.defined.allocation(owner), pending, ending)
            case ir.StoreIndex(_, _, _, ir.IndexMode.RAW):
                return {}
            case ir.StoreIndex(owner, key_value, value):
                reach = Reach.WITHIN if id(op) in self.facts.kept_elements else Reach.TESTED
                write = index_write(owner, key_value, reach, self.facts, self.is_num, self.cart)
                return {value: ending(value)} if index_write_takes(write) else {}
            case ir.FoldedAllocate(keys=keys, grown=grown) if keys or op.positional or grown:
                values = [op.held[piece.index] if isinstance(piece, ir.Held) else None
                          for _, piece in op.contents.entries()]
                return self.built(op, values, ending)
            case ir.Allocate(result, keys=keys, fields=fields) if keys or op.positional:
                self.constructed[result] = [None] * (len(keys) or fields)
            case ir.Append(owner, value):
                if append_form(op, self.facts, self.reprs.expanded) != AppendForm.VALUE:
                    return {}
                kept = written_elements(self.facts, owner, self.cart.array_kind, TAB | NIL)
                # a value nothing reads after gives the array its reference rather than lending it one to copy
                return {value: ending(value)} if kept is not None and kept.is_reference else {}
            # setmetatable gives back the table it was given, so only a result something reads takes a reference
            case ir.SetMetatable(result, owner) if result in self.used:
                return {owner: ending(owner)}
            case ir.Closure(_, captures, function) if self.writes.captures(function):
                return self.captured(captures, ending)
        return {}

    def is_num(self, value: ir.Value) -> bool:
        return self.reprs.is_number(value) or only(self.facts.get(value), NUM)

    def built(self, allocate: ir.Allocate[ir.Lowered], values: Sequence[Optional[ir.Value]],
              ending: Callable[[ir.Value], Optional[Live]]) -> dict[ir.Value, Optional[Live]]:
        """The values nothing reads after give the table their references, rather than lend them for it to take its
        own: each a slot nothing reads after, which no other of them is."""
        _, counted = counted_values(allocate, values, self.owners, self.defined, self.held, self.cart)
        holders: dict[int, Optional[Live]] = {}
        for i in counted:
            value = values[i]
            assert value is not None, "a constant counts no reference"
            holders[i] = ending(value)
        slots = Counter(holder for holder in holders.values() if holder is not None)
        takes: dict[ir.Value, Optional[Live]] = {}
        for i, holder in holders.items():
            value = values[i]
            assert value is not None
            takes[value] = holder if holder is not None and slots[holder] == 1 else None
        return takes

    @staticmethod
    def captured(captures: tuple[ir.CaptureValue | ir.CaptureCell, ...],
                 ending: Callable[[ir.Value], Optional[Live]]) -> dict[ir.Value, Optional[Live]]:
        """A value nothing reads after gives the closure its reference, once every capture has read it."""
        captured = Counter(capture.value for capture in captures if isinstance(capture, ir.CaptureValue))
        takes: dict[ir.Value, Optional[Live]] = {}
        given: set[Live] = set()
        for capture in captures:
            if not isinstance(capture, ir.CaptureValue) or captured[capture.value] != 1:
                continue
            holder = ending(capture.value)
            if holder is not None and holder not in given:
                given.add(holder)
                takes[capture.value] = holder
            else:
                takes[capture.value] = None
        return takes

    def returned(self, values: ir.Arguments, ending: Callable[[ir.Value], Optional[Live]]) \
            -> dict[ir.Value, Optional[Live]]:
        """A native entry giving a value takes over the reference of the first value it returns, when that isn't in a
        slot of its own already."""
        from .codegen import ReturnKind
        if self.writes.returns in (None, ReturnKind.NONE, ReturnKind.NUMBER, ReturnKind.SCALAR) or not values.prefix:
            return {}
        first = values.prefix[0]
        if self.reprs.values[first].owned:
            return {}
        return {first: ending(first)}


def release_plan(function: ir.Function[ir.Lowered], info: FunctionInfo, facts: FunctionFacts, defined: Definitions,
                 used: Uses, held: Bindings, owners: Ownerships, reprs: Representations,
                 holders: Mapping[ir.Value, Live], idioms: Idioms, live: Liveness, cart: CartWrites,
                 writes: FunctionWrites) -> Releases:
    """Which references each operation of the function takes over, and what is released after each operation and on
    each edge."""
    return _Planner(function, info, facts, defined, used, held, owners, reprs, holders, idioms, live, cart,
                    writes).run()
