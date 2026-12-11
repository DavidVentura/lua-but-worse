# Values are borrowed where they were read and only held in owned slots when something before a later use could
# free them; slots and locals are released as soon as liveness says nothing reads them again, and the epilogue
# releases whatever is still held, so an error or any other exit leaks nothing.
from collections import Counter
from typing import TYPE_CHECKING, AbstractSet

from . import ir
from .c import KindChecks, Type as CType, kinds
from .lattice import only
from .resolve import Binding, GlobalRef, HeaderRef, LocalRef, UpvalueRef
from .ownership import Ownership
from .flow_facts import operation_key
from .definitions import Position
from .bindings import BindingKind, Live
from .representation import Repr
from .uses import UNUSED_SKIPPED
from .fieldcode import Reach
from .render_calls import Calls
from .render_tables import Tables
from .render_loops import Loops
from .render_frame import Frame
from .render_base import CReference, Emitted, Taken, constant_emitted

if TYPE_CHECKING:
    from .codegen import ReturnKind


class FunctionEmitter(Calls, Tables, Loops, Frame):
    def edge(self, source: ir.Block[ir.Lowered], target: int) -> list[str]:
        saved, self.lines = self.lines, []
        planned = self.releases.edges[(source.index, target)]
        for op in self.blocks[target].operations:
            if not isinstance(op, ir.Phi):
                continue
            phi, incoming = op.result, dict(op.incoming)[source.index]
            holder = planned.moves.get(phi)
            if holder is None:
                self.assign_phi(phi, incoming)
                continue
            taken = self.holder_c(holder)
            self.emit(f"rt_move(&{self.values[phi].c}, {taken}); {taken} = RT_NIL_V;")
        for item in planned.released:
            if isinstance(item, ir.Value):
                self.release_value_on_edge(item)
            else:
                self.release_binding(item)
        lines, self.lines = self.lines, saved
        return [line.strip() for line in lines]

    # ---- the function ----

    def generate(self) -> list[str]:
        from .codegen import ReturnKind
        node = self.info.node
        self.analyze()
        self.parameters()
        self.declare_phis()
        # every local starts here, on entry only: declared where first touched, a later block could reset it
        for block in self.function.blocks:
            for op in block.operations:
                if isinstance(op, (ir.Load, ir.Store)) and op.binding in self.locals.kinds:
                    self.binding_c(op.binding)
        for block in self.function.blocks:
            self.label(f"B{block.index}")
            # a block's own temporaries are used only within it, so scoping them to it lets the C compiler give
            # the same stack to those of blocks that never run at once: a recursive function's frame is only
            # as big as its biggest block needs, rather than the sum of them
            scoped = not self.resumable
            if scoped:
                self.emit("{")
            uses_at = self.uses.by_position[block.index]
            self.c_locals.begin_statement()
            for i, op in enumerate(block.operations):
                if isinstance(op, ir.Line):
                    self.c_locals.end_statement()
                    self.c_locals.begin_statement()
                    self.line = op.number
                self.position = Position(block.index, i)
                self.asked = set()
                self.operation(op)
                self.check_takes()
                for value, types in self.checked.results.get(self.position, ()):
                    self.emit(f"rt_check_kind({self.value_c(value)}, {kinds(types)}, {self.where()});")
                self.release_set(self.releases.released.get(self.position, ()))
            self.position = Position(block.index, len(block.operations))
            self.asked = set()
            self.terminator(block, uses_at[len(block.operations)])
            self.check_takes()
            self.c_locals.end_statement()
            if scoped:
                self.emit("}")
        self.check_representations()
        return self.assemble(node)

    def check_representations(self) -> None:
        """That every value and item was emitted as representation.py decided, which the decisions read before."""
        for value, e in self.values.items():
            planned = self.reprs.values[value]
            assert e.repr == planned.repr and (e.owned is None or planned.owned), (value, e, planned)
        for bundle, items in self.bundle_items.items():
            planned_items = self.reprs.items.get(bundle, ())
            assert [e.repr for e in items] == [item.repr for item in planned_items], (bundle, items, planned_items)
        assert self.values.keys() == self.reprs.values.keys()
        assert self.expanded.keys() == self.reprs.expanded | self.reprs.expanded_varargs, "expanded as planned"

    def check_takes(self) -> None:
        """That the operation at hand asked to take over each reference the release plan has it take, as the path
        it was written by does."""
        assert self.asked == self.releases.taken(self.position).keys(), (self.position, self.asked)

    def terminator(self, block: ir.Block[ir.Lowered], used: AbstractSet[Live]) -> None:
        end = block.end
        match end:
            case ir.Unreachable():
                if self.cart.kind_checks == KindChecks.CHECKED:
                    # the flow found what comes before can't return, so arriving here means a fact it relied on
                    # was wrong, which would otherwise run on into whatever code follows
                    self.emit(f"rt_error(\"%s: reached code the compiler proved can't be reached\", {self.where()});")
                self.emit("__builtin_unreachable();")
            case ir.Jump(target):
                for line in self.edge(block, target):
                    self.emit(line)
                self.emit(f"goto B{target};")
            case ir.Branch(value, yes, no, condition):
                test = self.condition_c(value) if condition == ir.Condition.TRUTHY \
                    else f"{self.value_c(value)}.tag != RT_NIL"
                yes_lines, no_lines = self.edge(block, yes), self.edge(block, no)
                self.emit(f"if ({test}) {{ {' '.join(yes_lines + [f'goto B{yes};'])} }}")
                self.emit(" ".join(no_lines + [f"goto B{no};"]))
            case ir.Return(values, _):
                emptied = self.return_values(values)
                self.exit_slots |= self.held_slots(self.live.with_sources(used)) - emptied
                self.emit("goto exit;")

    # ---- operations ----

    def operation(self, op: ir.Operation[ir.Lowered]) -> None:
        from .codegen import CodegenError
        # reads and allocations nothing uses have no effect worth keeping
        if isinstance(op, UNUSED_SKIPPED) and op.result not in self.uses:
            return
        op_key = operation_key(op)
        if op_key in self.idioms.data_runs:
            self.build_data_run(self.idioms.data_runs[op_key])
            return
        if op_key in self.idioms.folded:
            return
        if isinstance(op, ir.Store) and op_key in self.idioms.appends:
            self.append_string(op)
            return
        match op:
            case ir.Line(number):
                self.lines.append(f'#line {number} {self.cart.c_string(self.cart.source_name.encode())}')
            case ir.Constant(result, value):
                self.constant(result, value)
            case ir.Load(result, binding):
                self.load(result, binding)
            case ir.Store(binding, value, fresh):
                self.store(binding, value, fresh)
            case ir.Variadic():
                pass
            case ir.FoldedAllocate():
                self.folded_table(op)
            case ir.Allocate(result, _, fields, _, keys, array, hash, grown):
                if keys or op.positional:
                    # built where its last store is
                    pass
                elif grown:
                    # only slots that start nil: nothing to wait for
                    self.build(op, ())
                else:
                    self.new_table(op)
            case ir.LoadIndex(result, owner, key, mode):
                self.load_index(result, owner, key, mode)
            case ir.StoreIndex(owner, key, value, mode):
                if op_key in self.idioms.constructors:
                    target = self.idioms.constructors[op_key].owner
                    if self.idioms.constructor_ends[target] == self.position:
                        self.build(self.definitions.allocation(target), self.idioms.constructor_values[target])
                elif mode == ir.IndexMode.RAW and isinstance(self.definitions.operation(owner), ir.Allocate):
                    self.emit(f"rt_rawset({self.value_c(owner)}, {self.value_c(key)}, {self.value_c(value)});")
                elif mode == ir.IndexMode.RAW:
                    # rawset itself: it checks its arguments like the builtin, and hands back the table
                    self.emit(f"rt_decref(rt_std_rawset({self.value_c(owner)}, {self.value_c(key)}, {self.value_c(value)}));")
                else:
                    self.set_index(owner, key, value, Reach.WITHIN if id(op) in self.flow.kept_elements else Reach.TESTED)
            case ir.Compute():
                self.compute(op)
            case ir.ReadMemory(result, address, width):
                out = self.result_slot(result)
                self.emit(f"rt_peek_op(&{out}, {width.value}, {self.value_c(address)});")
            case ir.Phi():
                pass
            case ir.Alias(result, value):
                self.define(result, CReference(self.values[value].c))
            case ir.Append():
                self.append(op)
            case ir.AppendResults(owner, start, bundle):
                self.append_results(owner, start, bundle)
            case ir.Random(result, owner):
                self.random(result, owner)
            case ir.SetMetatable(result, owner, metatable):
                self.set_metatable(op)
            case ir.Pick(result, bundle, index):
                self.pick(result, bundle, index)
            case ir.Closure(result, captures, function):
                self.closure(result, captures, function)
            case ir.Retain():
                pass
            case ir.Call():
                self.call(op)
            case ir.IteratorState():
                self.iterator_state(op)
            case ir.IteratorControl(result, _, state) if state in self.walks:
                self.values[result] = Emitted(Repr.SCALAR, "RT_NIL_V")
            case ir.IteratorControl(result, _, state):
                # the triple's slots hold their references until the loop ends
                self.values[result] = Emitted(Repr.VALUE, self.slot_ref(self.called_loop(state).triple + 2))
            case ir.IteratorNext():
                self.iterator_next(op)
            case ir.NumericState(state, start, stop, step):
                self.numeric_state(state, start, stop, step)
            case ir.CallsSelf(result, function):
                self.calls_self(result, function)
            case ir.NumericNext(state, value, valid):
                counter, limit, stride = self.numeric_loops[state]
                self.emit(f"{counter} += {stride};")
                self.define_boolean(valid, f"{stride} > 0 ? {counter} <= {limit} : {counter} >= {limit}")
                self.values[value] = Emitted(Repr.NUMBER, f"((int32_t){counter})")
            case _:
                raise AssertionError(f"unhandled operation {op!r}")

    def constant(self, result: ir.Value, value: ir.ConstantValue) -> None:
        self.values[result] = constant_emitted(value, self.cart.const_str)
        if isinstance(value, bytes):
            self.const_strs[result] = self.cart.const_str(value)

    def load(self, result: ir.Value, binding: Binding | ir.Cell) -> None:
        from .codegen import CodegenError
        from .lexer import GLYPH_GLOBALS
        if self.is_local_binding(binding):
            kind, name = self.binding_c(binding)
            if kind == BindingKind.ELEMENT:
                e = self.values[self.element_values[binding]]
                self.values[result] = Emitted(e.repr, e.c)
            elif kind == BindingKind.BOX:
                self.define(result, CReference(f"{name}->v"))
            elif kind == BindingKind.BUILDER:
                self.emit(f"rt_builder_string(&{name});")
                self.define(result, CReference(f"{name}.str"))
            else:
                self.define(result, CReference(name))
            return
        match binding:
            case UpvalueRef(var, index):
                if var.boxed:
                    self.define(result, CReference(f"self->up[{index}].box->v"))
                else:
                    self.define(result, CReference(f"self->up[{index}].v"))
            case GlobalRef("_ENV"):
                self.define(result, CReference("ENV"))
            case GlobalRef(name) if name in self.cart.type_summaries.globals:
                self.define(result, CReference(f"G[{self.cart.global_index(name)}]"))
            case GlobalRef(name) if self.cart.is_builtin(name):
                self.builtin_value(result, name)
            case HeaderRef(name):
                self.builtin_value(result, name)
            case GlobalRef(name):
                self.define(result, CReference(f"G[{self.cart.global_index(name)}]"))
            case _:
                raise AssertionError(f"unhandled binding {binding!r}")

    def builtin_value(self, result: ir.Value, name: str) -> None:
        slot = self.slots.values[result]
        wrapper = self.cart.builtin_wrapper(name)
        self.emit(f"rt_closure_static(&{self.slot_ref(slot)}, {wrapper}, {self.cart.closure_handle(wrapper)});")
        self.values[result] = Emitted(Repr.VALUE, self.slot_ref(slot), owned=slot)

    def closure(self, result: ir.Value, captures: tuple[ir.CaptureValue | ir.CaptureCell, ...], function: int) -> None:
        from .codegen import CodegenError
        info = self.res_function(function)
        c_name = self.cart.function_name(info)
        slot = self.slots.values[result]
        target = self.slot_ref(slot)
        self.values[result] = Emitted(Repr.VALUE, target, owned=slot)
        if function in self.cart.unreached:
            from .codegen import UNREACHABLE
            # each evaluation of a closure that captures makes a new function, which equality tells apart
            if info.upvalues:
                self.fill(target, f"rt_closure_new({UNREACHABLE}, 0, NULL)")
            else:
                self.emit(f"rt_closure_static(&{target}, {UNREACHABLE}, {self.cart.closure_handle(c_name)});")
            return
        if not info.upvalues:
            self.emit(f"rt_closure_static(&{target}, {c_name}, {self.cart.closure_handle(c_name)});")
            return
        self.fill(target, f"rt_closure_new({c_name}, {len(info.upvalues)}, {c_name}_boxed)")
        c = self.new_label("cl")
        self.declare(CType.CLOSURE, c, f"rt_closure_get({target})")
        captured = Counter(capture.value for capture in captures if isinstance(capture, ir.CaptureValue))
        given: list[Taken] = []
        for i, capture in enumerate(captures):
            if isinstance(capture, ir.CaptureValue):
                # a value nothing reads after gives the closure its reference, once every capture has read it
                taken = self.take(capture.value) if captured[capture.value] == 1 else None
                if taken is not None:
                    self.emit(f"{c}->up[{i}].v = {taken.c};")
                    given.append(taken)
                    continue
                value = self.value_c(capture.value)
                self.emit(f"{c}->up[{i}].v = {value};")
                ownership = self.owners.values[capture.value]
                if ownership not in (Ownership.SCALAR, Ownership.IMMORTAL_REFERENCE):
                    helper = "rt_incref_obj" if ownership == Ownership.COUNTED_REFERENCE else "rt_incref"
                    self.emit(f"{helper}({c}->up[{i}].v);")
            elif isinstance(capture.binding, LocalRef):
                box = self.binding_c(capture.binding)[1]
                self.emit(f"rt_box_incref({box}); {c}->up[{i}].box = {box};")
            else:
                assert isinstance(capture.binding, UpvalueRef), "a closure shares a local's box or an upvalue's"
                j = capture.binding.index
                self.emit(f"rt_box_incref(self->up[{j}].box); {c}->up[{i}].box = self->up[{j}].box;")
        for taken in given:
            self.give_up(taken)

    def calls_self(self, result: ir.Value, function: ir.Value) -> None:
        # a function that captures nothing can be called without its closure, as a direct call does, but has only
        # the one closure, pinned at its handle
        value = self.value_c(function)
        if self.info.upvalues:
            same = f"{value}.tag == RT_FUN_COUNTED && {value}.idx == self->idx"
        else:
            same = f"{value}.tag == RT_FUN_PINNED && {value}.idx == {self.cart.closure_handle(self.cart.function_name(self.info))}"
        self.define_boolean(result, same)
