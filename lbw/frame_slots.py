"""Which slot of the frame's r[] each reference the emitted code owns is held in: values defined into one, the
items of calls and loop steps, locals held in one, the tables loops walk. A slot is handed out again once what held
it is released or given up in the block that made it, as long as no other pass through a loop or path through the
function can still find it there; locals, phis and loops keep theirs for the whole call. Numbered in program order,
as the emitter writes the code."""
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Mapping, Optional

from . import ir
from .bindings import BindingKind, Bindings, Live, is_local
from .callplan import CallPlan, Dispatched, Expanded, Fixed, JoinedNumber, NativeFirst, OptionalValue, \
    ResumableTail, TailCall
from .definitions import Definitions, Position
from .flow_facts import operation_key
from .idioms import Idioms
from .releases import Releases
from .writes import StoreForm
from .representation import COMPARE, Representations, routed
from .resolve import Binding, FunctionInfo
from .uses import UNUSED_SKIPPED, Bundle, Uses
from .walks import AllWalk, CalledWalk, IteratorPlan, TableWalk, Walked, WalkStep

if TYPE_CHECKING:
    from .codegen import Dispatch


@dataclass(frozen=True)
class LoopSlots:
    """The slots a loop over an iterator holds until it ends: the table it walks and the reference its step keeps
    of what it gave, or the three results of pairs or ipairs a called loop calls, from first on."""
    first: int
    last: Optional[int]


@dataclass(frozen=True)
class FrameSlots:
    # by value defined into a slot of its own, the slot
    values: Mapping[ir.Value, int]
    # by bundle of a call or a loop step, the slot of each item it gives that holds its own reference
    items: Mapping[ir.Value, tuple[Optional[int], ...]]
    # by call or operator made through native entries or dispatched to its targets, the slot each target's call
    # gives its result in, before it is handed on
    results: Mapping[ir.Value, tuple[Optional[int], ...]]
    # by local held in a slot
    bindings: Mapping[Live, int]
    # by iterator state
    loops: Mapping[ir.Value, LoopSlots]
    # the values and bundles whose slots are handed out again where they are released or given up
    reused: frozenset[ir.Value]
    count: int

    def item(self, bundle: ir.Value, index: int) -> int:
        slot = self.items[bundle][index]
        assert slot is not None, "an item holding its own reference has a slot"
        return slot

    def last(self, state: ir.Value) -> int:
        slot = self.loops[state].last
        assert slot is not None, "a loop keeping what its step gave has a slot for it"
        return slot


# the kinds of local whose C is something other than a slot of the frame
UNSLOTTED = (BindingKind.NUM, BindingKind.SCALAR, BindingKind.BOX, BindingKind.BUILDER, BindingKind.ELEMENT)
UNSLOTTED_PARAMETERS = (BindingKind.NUM, BindingKind.PARAM, BindingKind.SCALAR, BindingKind.BOX)


class _Numbering:
    def __init__(self, function: ir.Function[ir.Lowered], info: FunctionInfo, defined: Definitions, used: Uses,
                 bundles: Mapping[ir.Value, Bundle], held: Bindings, idioms: Idioms,
                 walks: Mapping[ir.Value, WalkStep], loops: Mapping[ir.Value, IteratorPlan],
                 calls: Mapping[ir.Value, CallPlan], reprs: Representations, releases: Releases,
                 dispatches: Mapping[ir.Value, "Dispatch"]):
        self.function = function
        self.info = info
        self.defined = defined
        self.used = used
        self.bundles = bundles
        self.held = held
        self.idioms = idioms
        self.walks = walks
        self.loop_plans = loops
        self.calls = calls
        self.reprs = reprs
        self.releases = releases
        self.dispatches = dispatches
        self.count = 0
        # the slots handed out and given back since, the last given back handed out first
        self.free: list[int] = []
        self.values: dict[ir.Value, int] = {}
        self.items: dict[ir.Value, tuple[Optional[int], ...]] = {}
        self.results: dict[ir.Value, tuple[Optional[int], ...]] = {}
        self.bindings: dict[Live, int] = {}
        self.touched: set[Live] = set()
        self.loops: dict[ir.Value, LoopSlots] = {}
        self.reused: set[ir.Value] = set()
        # what each value and item holds a slot for now: none once given up
        self.holding: dict[ir.Value, Optional[int]] = {}
        self.holding_items: dict[ir.Value, list[Optional[int]]] = {}

    def fresh(self) -> int:
        if self.free:
            return self.free.pop()
        self.count += 1
        return self.count - 1

    def run_of(self, n: int) -> int:
        """The first of n slots side by side, which the runtime writes as one array."""
        first = self.count
        self.count += n
        return first

    def block_local(self, value: ir.Value) -> bool:
        if value not in self.defined:
            return False
        block = self.defined[value].position.block
        return all(b == block for b, _ in self.used.storage.get(value, ()))

    def own(self, value: ir.Value, slot: int) -> None:
        self.values[value] = slot
        self.holding[value] = slot
        # a slot another pass through a loop writes again stays this value's, and one still live on another path
        # through the function can't be handed out again here
        if self.block_local(value):
            self.reused.add(value)

    def define(self, value: ir.Value) -> None:
        if self.reprs.values[value].owned:
            self.own(value, self.fresh())

    def give_items(self, bundle: ir.Value, slots: list[Optional[int]]) -> None:
        self.items[bundle] = tuple(slots)
        self.holding_items[bundle] = slots
        if self.block_local(bundle):
            self.reused.add(bundle)

    def touch(self, binding: Binding | ir.Cell) -> None:
        if not is_local(binding, self.info) or binding in self.touched:
            return
        self.touched.add(binding)
        if (self.held.kind(binding) or BindingKind.SLOT) not in UNSLOTTED:
            self.bindings[binding] = self.fresh()

    def run(self) -> FrameSlots:
        for binding in self.function.params:
            self.touched.add(binding)
            kind = self.held.kind(binding) or (BindingKind.PARAM if not binding.var.reassigned else BindingKind.SLOT)
            if kind not in UNSLOTTED_PARAMETERS:
                self.bindings[binding] = self.fresh()
        for block in self.function.blocks:
            for op in block.operations:
                if isinstance(op, ir.Phi) and self.reprs.values[op.result].owned:
                    self.values[op.result] = self.fresh()
                    self.holding[op.result] = self.values[op.result]
        # every local starts on entry, numbered where first touched
        for block in self.function.blocks:
            for op in block.operations:
                if isinstance(op, (ir.Load, ir.Store)) and op.binding in self.held.kinds:
                    self.touch(op.binding)
        for block in self.function.blocks:
            for i, op in enumerate(block.operations):
                position = Position(block.index, i)
                self.operation(op, position)
                self.given_up(position)
                self.released(position)
            self.given_up(Position(block.index, len(block.operations)))
        return FrameSlots(MappingProxyType(self.values), MappingProxyType(self.items),
                          MappingProxyType(self.results), MappingProxyType(self.bindings),
                          MappingProxyType(self.loops), frozenset(self.reused), self.count)

    def given_up(self, position: Position) -> None:
        """Where the operation took over references from, emptied once it has written what it does."""
        for holder in self.releases.taken(position).values():
            if not isinstance(holder, ir.Value) or holder not in self.reused:
                continue
            slot = self.holding[holder]
            assert slot is not None, "a value's reference is taken from the slot it owns"
            self.free.append(slot)
            self.holding[holder] = None

    def released(self, position: Position) -> None:
        for item in self.releases.released.get(position, ()):
            if not isinstance(item, ir.Value) or item not in self.reused:
                continue
            if item in self.holding_items:
                slots = self.holding_items[item]
                for i, slot in enumerate(slots):
                    if slot is not None:
                        self.free.append(slot)
                        slots[i] = None
                continue
            slot = self.holding.get(item)
            if slot is not None:
                self.free.append(slot)
                self.holding[item] = None

    def operation(self, op: ir.Operation[ir.Lowered], position: Position) -> None:
        if isinstance(op, UNUSED_SKIPPED) and op.result not in self.used:
            return
        key = operation_key(op)
        if key in self.idioms.data_runs:
            outputs = [table.result for table in self.idioms.data_runs[key].tables if table.result in self.used]
            first = self.run_of(len(outputs))
            for j, table in enumerate(outputs):
                self.own(table, first + j)
            return
        if key in self.idioms.folded:
            return
        if isinstance(op, ir.Store) and key in self.idioms.appends:
            if self.releases.stores[position] != StoreForm.SKIPPED:
                self.touch(op.binding)
            return
        match op:
            case ir.Load(result, binding):
                self.touch(binding)
                self.define(result)
            case ir.Store(binding):
                if self.releases.stores[position] not in (StoreForm.SKIPPED, StoreForm.UPVALUE, StoreForm.ENV,
                                                           StoreForm.GLOBAL_SCALAR, StoreForm.GLOBAL):
                    self.touch(binding)
            case ir.StoreIndex(owner) if key in self.idioms.constructors:
                if self.idioms.constructor_ends[owner] == position:
                    self.own(owner, self.fresh())
            case ir.Allocate(result, keys=keys) if not isinstance(op, ir.FoldedAllocate) and (keys or op.positional):
                # built where its last store is
                pass
            case ir.Allocate(result):
                self.define(result)
            case ir.Compute(result) if result in self.dispatches:
                self.dispatched(op, self.dispatches[result], 1)
            case ir.Pick(result, bundle, index):
                self.pick(result, bundle, index)
            case ir.Closure(result, captures):
                self.own(result, self.fresh())
                for capture in captures:
                    if isinstance(capture, ir.CaptureCell):
                        self.touch(capture.binding)
            case ir.Call():
                self.call(op)
            case ir.IteratorState():
                self.iterator_state(op)
            case ir.IteratorNext():
                self.iterator_next(op)
            case ir.Phi():
                pass
            case ir.LoadIndex(result) | ir.Compute(result) | ir.ReadMemory(result) | ir.Alias(result) \
                    | ir.Random(result) | ir.SetMetatable(result):
                if result in self.reprs.values:
                    self.define(result)

    def pick(self, result: ir.Value, bundle: ir.Value, index: int) -> None:
        if not self.reprs.values[result].owned:
            return
        claims = bundle in self.bundles and bundle not in self.reprs.expanded \
            and not isinstance(self.defined.operation(bundle), ir.Variadic)
        if not claims:
            self.own(result, self.fresh())
            return
        # the only pick of an item, next to the call, takes its reference and the slot it is in
        slots = self.holding_items[bundle]
        slot = slots[index]
        assert slot is not None, "a pick takes the reference its item holds"
        slots[index] = None
        self.own(result, slot)

    def target(self, route_owned: Optional[bool], wanted: int) -> Optional[int]:
        """The slot one target's call gives its result in: a native entry's owned result, or a builtin's generic
        entry's one wanted result (route_owned None)."""
        if route_owned is None:
            return self.fresh() if wanted >= 1 else None
        return self.fresh() if route_owned else None

    def dispatched(self, op: ir.Call[ir.Lowered] | ir.Compute[ir.Lowered], dispatch: "Dispatch",
                   wanted: int) -> None:
        routes = self.reprs.targets[op.result]
        owned = [routed(route).owned if route is not None else None for route in routes]
        compare = isinstance(op, ir.Compute) and op.operator.value in COMPARE
        if not dispatch.tested:
            slot = self.target(owned[0], wanted)
            self.results[op.result] = (slot,)
            if isinstance(op, ir.Call):
                self.give_items(op.result, [slot] if wanted >= 1 or slot is not None else [])
            elif compare:
                # its truth is all the comparison keeps
                if slot is not None:
                    self.free.append(slot)
            elif slot is not None:
                self.own(op.result, slot)
            return
        # where every branch gives its result
        if isinstance(op, ir.Call):
            out = self.fresh() if wanted >= 1 else None
            self.give_items(op.result, [out] if out is not None else [])
        elif not compare:
            self.define(op.result)
        slots = []
        for target_owned in owned:
            slot = self.target(target_owned, wanted)
            slots.append(slot)
            # moved into where the branches give their result, or released as nothing wants it
            if slot is not None:
                self.free.append(slot)
        self.results[op.result] = tuple(slots)

    def call(self, op: ir.Call[ir.Lowered]) -> None:
        result = op.result
        match self.calls[result]:
            case ResumableTail() | TailCall() | Expanded() | Fixed(0) | JoinedNumber():
                pass
            case OptionalValue(as_value):
                slot = self.fresh() if routed(self.reprs.routes[result]).owned else None
                self.results[result] = (slot,)
                # an owned result handed on expanded moves into the expansion, which releases it, so its slot is
                # empty again once the call has handed it on
                if slot is not None:
                    assert not as_value, "a value handed on as the one argument is owned by what gave it"
                    self.free.append(slot)
            case Dispatched(dispatch, wanted):
                self.dispatched(op, dispatch, wanted)
            case NativeFirst(wanted, otherwise):
                route = self.reprs.routes.get(result)
                if route is None:
                    self.unrouted(result, otherwise)
                    return
                slot = self.fresh() if routed(route).owned else None
                self.results[result] = (slot,)
                self.give_items(result, [slot] if wanted >= 1 or slot is not None else [])
            case Fixed(_) as plan:
                self.unrouted(result, plan)

    def unrouted(self, result: ir.Value, plan: TailCall | Expanded | Fixed) -> None:
        match plan:
            case Fixed(1):
                self.give_items(result, [self.fresh()])
            case Fixed(wanted) if wanted > 1:
                first = self.run_of(wanted)
                self.give_items(result, [first + i for i in range(wanted)])

    def iterator_state(self, op: ir.IteratorState[ir.Lowered]) -> None:
        match self.loop_plans[op.result]:
            case AllWalk(keeps_last=keeps_last) | TableWalk(keeps_last=keeps_last):
                table = self.fresh()
                self.loops[op.result] = LoopSlots(table, self.fresh() if keeps_last else None)
            case CalledWalk():
                self.loops[op.result] = LoopSlots(self.run_of(3), None)

    def iterator_next(self, op: ir.IteratorNext[ir.Lowered]) -> None:
        wanted = max(self.bundles[op.result].picks, 1)
        lent = self.walks.get(op.state) == WalkStep.LENT
        match self.loop_plans[op.state]:
            case AllWalk(walked=Walked.STRINGS):
                self.give_items(op.result, [self.fresh()])
            case AllWalk():
                self.give_items(op.result, [None])
            case TableWalk() if wanted == 1 or lent:
                self.give_items(op.result, [None] * min(wanted, 2))
            case TableWalk():
                self.give_items(op.result, [None, self.fresh()])
            case CalledWalk():
                first = self.run_of(wanted)
                self.give_items(op.result, [first + i for i in range(wanted)])


def frame_slots(function: ir.Function[ir.Lowered], info: FunctionInfo, defined: Definitions, used: Uses,
                bundles: Mapping[ir.Value, Bundle], held: Bindings, idioms: Idioms,
                walks: Mapping[ir.Value, WalkStep], loops: Mapping[ir.Value, IteratorPlan],
                calls: Mapping[ir.Value, CallPlan], reprs: Representations, releases: Releases,
                dispatches: Mapping[ir.Value, "Dispatch"]) -> FrameSlots:
    """The slot of the frame each reference the function's code owns is held in."""
    return _Numbering(function, info, defined, used, bundles, held, idioms, walks, loops, calls, reprs, releases,
                      dispatches).run()
