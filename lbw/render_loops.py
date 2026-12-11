"""Loops over iterators that walk their tables themselves or call what pairs or ipairs gave, and numeric loops."""
from typing import Optional

from . import ir
from .c import Type as CType
from .presize import Growth
from .walks import AllWalk, CalledWalk, TableWalk, Walked, WalkStep
from .representation import Repr
from .slots import Kept, Repr as SlotRepr, SlotKind
from .render_base import Renderer, AllLoop, WalkLoop, CalledLoop, IteratorSlots, WALK_CHECKS, Emitted


# the runtime's own closures the solve takes as a builtin: pairs gives next as the step, and a function that ends at
# once for nil, and ipairs gives inext as its step, but for nil, which it ends at once too
RUNTIME_CLOSURES = {"next": ("RT_CLOSURE_NEXT", "RT_CLOSURE_EMPTY_ITER"), "inext": ("RT_CLOSURE_IPAIRS_ITER",)}


class Loops(Renderer):
    def numeric_state(self, state: ir.Value, start: ir.Value, stop: ir.Value, step: ir.Value) -> None:
        bounds = []
        for value, name, what in ((start, "start", "initial value"), (stop, "limit", "limit"), (step, "step", "step")):
            label = self.new_label(name, persistent=True)
            self.declare(CType.NUMBER, label, self.number_c(value) if self.is_num(value)
                         else f'rt_for_number({self.value_c(value)}, "{what}").bits')
            bounds.append(label)
        counter = self.new_label("i", persistent=True)
        # 64-bit counter: stepping past a limit near the edge of the 16.16 range must not wrap around
        self.declare(CType.COUNTER, counter, f"(int64_t){bounds[0]} - {bounds[2]}")
        self.numeric_loops[state] = (counter, bounds[1], bounds[2])
        self.reserve(state, f"rt_for_steps({bounds[0]}, {bounds[1]}, {bounds[2]})")

    def reserve(self, state: ir.Value, steps: str) -> None:
        """Room in each table the loop grows by the same count every step (presize.py), given its count of steps."""
        for presize in self.cart.presized[self.function.index].get(state, ()):
            table = self.held_by(presize.binding)
            if presize.growth == Growth.KEYED:
                self.emit(f"rt_reserve_elements({table}, {steps});")
            elif presize.per_step == 1:
                self.emit(f"rt_reserve_appends({table}, {steps});")
            else:
                self.emit(f"rt_reserve_appends({table}, {presize.per_step} * {steps});")

    # ---- loops over iterators ----

    @staticmethod
    def all_step(step: str, elements: Optional[Kept], args: tuple[str, ...]) -> str:
        """An all() step: the generic one, or the one for arrays of the kind every table iterated reads as."""
        match None if elements is None else elements.kind:
            case None:
                return f"{step}({', '.join(args)})"
            case SlotKind.BOXED | SlotKind.NUMBER | SlotKind.TRUTH as kind:
                return f"{step}_{kind.name.lower()}({', '.join(args)})"
            case handle:
                assert elements is not None and handle.facts.repr == SlotRepr.HANDLE, handle
                return f"{step}_handle({', '.join(args + (handle.c, elements.counting.c))})"

    def called_loop(self, state: ir.Value) -> CalledLoop:
        found = self.iterators[state]
        assert isinstance(found, CalledLoop), "a loop that neither all() nor a walk steps calls what it was given"
        return found

    def iterator_state(self, op: ir.IteratorState[ir.Lowered]) -> None:
        state: IteratorSlots
        if op.called is not None:
            self.other_than_builtin(op, op.called)
        plan = self.iterator_plans[op.result]
        match plan:
            case AllWalk():
                table = self.slots.loops[op.result].first
                self.fill_copy(self.slot_ref(table), self.value_c(op.table), self.owners.values[op.table])
                self.emit(f"rt_all_check({self.slot_ref(table)});")
                if plan.walked == Walked.TABLES:
                    self.reserve(op.result, self.walk_length(self.slot_ref(table)))
                else:
                    self.reserve(op.result, f"rt_all_length({self.slot_ref(table)})")
                cursor = self.new_label("cursor", persistent=True)
                self.declare(CType.NUMBER, cursor, "1")
                last = None
                if plan.keeps_last:
                    last = self.slots.last(op.result)
                    self.expect_empty(self.slot_ref(last))
                state = AllLoop(table, cursor, plan, last)
            case TableWalk():
                table = self.slots.loops[op.result].first
                self.fill_copy(self.slot_ref(table), self.value_c(op.table), self.owners.values[op.table])
                self.emit(f"{WALK_CHECKS[op.kind]}({self.slot_ref(table)});")
                self.reserve(op.result, self.walk_length(self.slot_ref(table)))
                cursor = self.new_label("cursor", persistent=True)
                self.declare(CType.NUMBER, cursor, "0")
                last = None
                if plan.keeps_last:
                    last = self.slots.last(op.result)
                    self.expect_empty(self.slot_ref(last))
                state = WalkLoop(table, cursor, last)
            case CalledWalk():
                base = self.slots.loops[op.result].first
                builtin = "pairs" if op.kind == ir.IteratorKind.PAIRS else "ipairs"
                array = self.new_label("a")
                self.array(array, "1", (self.value_c(op.table),))
                self.emit(f"{self.cart.builtin_symbol(builtin)}(&{self.slot_ref(base)}, 3, {array}, 1);")
                state = CalledLoop(base)
        self.iterators[op.result] = state

    def other_than_builtin(self, op: ir.IteratorState[ir.Lowered], called: ir.Value) -> None:
        """The loop's start where what it calls may be other than its builtin, which can then be nothing callable
        (IteratorState.called): calling it errors before the loop starts."""
        value = self.value_c(called)
        handles = [self.cart.closure_handle(self.cart.builtin_wrapper(op.builtin)), *RUNTIME_CLOSURES.get(op.builtin, ())]
        identities = [f"{value}.idx == {handle}" for handle in handles]
        identity = identities[0] if len(identities) == 1 else f"({' || '.join(identities)})"
        self.emit(f"if (!({value}.tag == RT_FUN_PINNED && {identity})) rt_call_fails({value});")

    @staticmethod
    def walk_length(table: str) -> str:
        """How many elements a checked table walked by all() or ipairs has, nil walking as none."""
        return f"({table}.tag == RT_NIL ? 0 : rt_rawlen({table}))"

    def iterator_next(self, op: ir.IteratorNext[ir.Lowered]) -> None:
        state = self.iterators[op.state]
        wanted = max(self.bundles[op.result].picks, 1)
        if isinstance(state, AllLoop):
            table = self.slot_ref(state.table)
            if state.plan.walked == Walked.STRINGS:
                slot = self.slots.item(op.result, 0)
                self.fill(self.slot_ref(slot), f"rt_all_next_string({table}, &{state.cursor})")
                self.bundle_items[op.result] = [Emitted(Repr.VALUE, self.slot_ref(slot), owned=slot)]
                return
            element = self.new_label("e", op.result)
            if state.plan.borrowed:
                step = self.all_step("rt_all_next_borrowed", state.plan.elements, (table, f"&{state.cursor}"))
            else:
                assert state.last is not None, "an all() step that lends no element keeps one"
                # lent from the reference the step keeps of it to find its place again, which keeps it alive
                # through a body removing it from the table until the next step
                step = self.all_step("rt_all_next", state.plan.elements,
                                     (table, f"&{state.cursor}", f"&{self.slot_ref(state.last)}"))
            self.declare(CType.VALUE, element, step)
            self.bundle_items[op.result] = [Emitted(Repr.VALUE, element)]
            return
        if isinstance(state, WalkLoop) and op.kind.visit == ir.Visit.SEQUENCE:
            self.ipairs_next(op, state, wanted)
            return
        if isinstance(state, WalkLoop):
            self.pairs_next(op, state, wanted)
            return
        base = state.triple
        results = self.slots.item(op.result, 0)
        array = self.new_label("it")
        self.array(array, "2", (self.slot_ref(base + 1), self.value_c(op.control)))
        self.emit(f"rt_call(&{self.slot_ref(results)}, {wanted}, {self.slot_ref(base)}, {array}, 2);")
        self.bundle_items[op.result] = [Emitted(Repr.VALUE, self.slot_ref(results + i), owned=results + i) for i in range(wanted)]

    def pairs_next(self, op: ir.IteratorNext[ir.Lowered], state: WalkLoop, wanted: int) -> None:
        table, cursor = self.slot_ref(state.table), f"&{state.cursor}"
        key = self.new_label("k", op.result)
        if self.walks[op.state] == WalkStep.LENT:
            value = self.new_label("v", op.result)
            self.declare(CType.VALUE, value)
            self.declare(CType.VALUE, key, f"rt_pairs_next_borrowed({table}, {cursor}, &{value})")
            self.bundle_items[op.result] = [Emitted(Repr.VALUE, key), Emitted(Repr.VALUE, value)][:wanted]
            return
        assert state.last is not None, "a counted pairs step keeps its key"
        # the key is lent from the reference the step keeps of it to find its place again
        last = f"&{self.slot_ref(state.last)}"
        if wanted == 1:
            self.declare(CType.VALUE, key, f"rt_pairs_next({table}, {cursor}, {last}, NULL)")
            self.bundle_items[op.result] = [Emitted(Repr.VALUE, key)]
            return
        slot = self.slots.item(op.result, 1)
        self.expect_empty(self.slot_ref(slot))
        self.declare(CType.VALUE, key, f"rt_pairs_next({table}, {cursor}, {last}, &{self.slot_ref(slot)})")
        self.bundle_items[op.result] = [Emitted(Repr.VALUE, key), Emitted(Repr.VALUE, self.slot_ref(slot), owned=slot)]

    def ipairs_next(self, op: ir.IteratorNext[ir.Lowered], state: WalkLoop, wanted: int) -> None:
        table, cursor = self.slot_ref(state.table), f"&{state.cursor}"
        key = self.new_label("k", op.result)
        if wanted == 1:
            self.declare(CType.VALUE, key, f"rt_ipairs_next_borrowed({table}, {cursor}, NULL)")
            self.bundle_items[op.result] = [Emitted(Repr.VALUE, key)]
            return
        if self.walks[op.state] == WalkStep.LENT:
            value = self.new_label("v", op.result)
            self.declare(CType.VALUE, value)
            self.declare(CType.VALUE, key, f"rt_ipairs_next_borrowed({table}, {cursor}, &{value})")
            self.bundle_items[op.result] = [Emitted(Repr.VALUE, key), Emitted(Repr.VALUE, value)]
            return
        slot = self.slots.item(op.result, 1)
        self.expect_empty(self.slot_ref(slot))
        self.declare(CType.VALUE, key, f"rt_ipairs_next({table}, {cursor}, &{self.slot_ref(slot)})")
        self.bundle_items[op.result] = [Emitted(Repr.VALUE, key),
                                        Emitted(Repr.VALUE, self.slot_ref(slot), owned=slot)]
