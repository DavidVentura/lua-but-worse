"""Calls and the operators that call metamethods: through native entries, numeric code, dispatch to the targets
the flow found, or the generic call, and returning."""
from typing import TYPE_CHECKING, Optional

from . import ir
from .c import KindChecks, Type as CType
from .lattice import NUM, only
from .flow_facts import operation_key
from .calls import known_passed
from .callplan import Dispatched, Expanded, Fixed, JoinedNumber, NativeFirst, NativeRoute, NumericRoute, \
    OptionalValue, ResumableTail, TailCall
from .representation import Repr
from .fieldcode import Form
from .render_arguments import Arguments
from .render_base import CReference, CExpression, Emitted, ARITH_C, BITWISE_FIX32, DIVISION_FIX32, COMPARE

if TYPE_CHECKING:
    from .codegen import Dispatch, NativeEntry, ReturnKind


class Calls(Arguments):
    def compute(self, op: ir.Compute[ir.Lowered]) -> None:
        operator, inputs, result = op.operator.value, op.inputs, op.result
        dispatch = self.cart.dispatches[self.info.index].get(result)
        # storage was planned only for an operator surely calling its metamethod straight, which the same decision
        # makes here
        assert op.result_storage == ir.HEAP_STORAGE or dispatch is not None and not dispatch.tested
        if dispatch is not None:
            self.dispatched_operator(op, dispatch)
            return
        if operator == "not":
            self.define_boolean(result, f"!({self.condition_c(inputs[0])})")
            return
        if operator in COMPARE:
            a, b = inputs
            if self.is_num(a) and self.is_num(b):
                self.define_boolean(result, f"({self.number_c(a)} {operator} {self.number_c(b)})")
                return
            compared = self.compared_c(op)
            self.define_boolean(result, f"!{compared}" if op.operator == ir.Operator.NOT_EQUAL else compared)
            return
        if not self.reprs.is_number(result):
            self.operator_into(op, self.result_slot(result))
            return
        if operator in BITWISE_FIX32:
            x, y = self.number_c(inputs[0]), self.number_c(inputs[1])
            self.define_number(result, f"fix32_{BITWISE_FIX32[operator]}(fix32_from_bits({x}), fix32_from_bits({y})).bits")
            return
        if operator == "~":
            self.define_number(result, f"rt_std_bnot({self.value_c(inputs[0])})")
            return
        if operator == "-" and len(inputs) == 1:
            self.define_number(result, f"rt_nneg({self.number_c(inputs[0])})")
            return
        if operator in DIVISION_FIX32 and type(divisor := self.flow.constants.get(inputs[1])) is int:
            # written out, a division by a constant reduces to shifts and masks; by anything else it is rt_ndiv's
            # (and the others') one copy, as dividing 48 bits and pico-8's clamping are too much to repeat
            x, y = self.number_c(inputs[0]), f"((int32_t)0x{divisor & 0xFFFFFFFF:08x})"
            self.define_number(result, f"fix32_{DIVISION_FIX32[operator]}(fix32_from_bits({x}), fix32_from_bits({y})).bits")
            return
        x, y = self.number_c(inputs[0]), self.number_c(inputs[1])
        self.define_number(result, f"rt_n{ARITH_C[operator]}({x}, {y})")

    def compared_c(self, op: ir.Compute[ir.Lowered]) -> str:
        """The runtime's comparison of a comparing operator's operands, which asks their metamethod where it needs
        one: whether they are equal for == and !=, or ordered as the operator asks."""
        operator, (a, b) = op.operator.value, op.inputs
        x, y = self.value_c(a), self.value_c(b)
        if operator in ("==", "!="):
            return f"rt_eq_fast({x}, {y})"
        if operator in ("<", "<="):
            return f"rt_{'lt' if operator == '<' else 'le'}_fast({x}, {y})"
        return f"rt_{'lt' if operator == '>' else 'le'}_fast({y}, {x})"

    def operator_into(self, op: ir.Compute[ir.Lowered], out: str) -> None:
        """The runtime's operator other than a comparison, into the slot out, which asks a metamethod where the
        operands need one."""
        operator, inputs = op.operator.value, op.inputs
        if operator == "-" and len(inputs) == 1:
            self.emit(f"rt_unm(&{out}, {self.value_c(inputs[0])});")
            return
        if operator == "#":
            self.emit(f"rt_len(&{out}, {self.value_c(inputs[0])});")
            return
        if operator == "..":
            array = self.new_label("cat")
            self.array(array, str(len(inputs)), tuple(self.value_c(v) for v in inputs))
            self.emit(f"rt_concat(&{out}, {array}, {len(inputs)});")
            return
        x, y = self.value_c(inputs[0]), self.value_c(inputs[1])
        if operator == "+":
            self.emit(f"rt_add(&{out}, {x}, {y});")
        elif operator == "-":
            self.emit(f"rt_sub(&{out}, {x}, {y});")
        else:
            code = "\\\\" if operator == "\\" else operator
            self.emit(f"rt_arith(&{out}, '{code}', {x}, {y});")

    def dispatched_operator(self, op: ir.Compute[ir.Lowered], dispatch: "Dispatch") -> None:
        """An operator calling its metamethod straight through its native entry, as codegen's Dispatch decided: a
        comparison's result is whether what the metamethod gave is true."""
        item, = self.dispatched_call(op, dispatch, 1)
        if op.operator.value not in COMPARE:
            self.values[op.result] = item
            return
        truth = self.truth_of(item)
        self.define_boolean(op.result, f"!{truth}" if op.operator == ir.Operator.NOT_EQUAL else truth)

    def truth_of(self, item: Emitted) -> str:
        """Whether what a call gave is true, which then no longer holds a reference."""
        if item.repr == Repr.BOOLEAN:
            return item.c
        if item.repr == Repr.NUMBER:
            return "true"
        truth = self.new_label("c")
        self.declare(CType.BOOLEAN, truth, f"rt_truthy({item.c})")
        if item.owned is not None:
            self.emit(f"rt_release(&{item.c});")
            item.owned = None
        return truth

    def pick(self, result: ir.Value, bundle: ir.Value, index: int) -> None:
        source = self.definitions.operation(bundle)
        if bundle not in self.bundles:
            e = self.values[bundle]
            if index == 0:
                self.define(result, CReference(e.c))
            else:
                self.values[result] = Emitted(Repr.SCALAR, "RT_NIL_V")
            return
        if bundle in self.reprs.expanded:
            array, count, fixed = self.expanded[bundle]
            # the expansion is freed once its consumer has run
            self.define(result, CExpression(f"rt_arg({array}, {count}, {fixed + index})"))
            return
        if isinstance(source, ir.Variadic):
            self.values[result] = self.vararg(index)
            return
        items = self.items(bundle)
        if index >= len(items):
            self.values[result] = Emitted(Repr.SCALAR, "RT_NIL_V")
            return
        item = items[index]
        # the only pick of a result, next to the call, takes its reference (representation.py); any other reads it
        # from the call
        if not self.reprs.values[result].owned:
            self.define(result, CReference(item.c))
            return
        assert item.owned is not None, "a pick takes the reference its item holds"
        self.values[result] = Emitted(self.reprs.values[result].repr, item.c, owned=item.owned)
        item.owned = None

    # ---- calls ----

    def call(self, op: ir.Call[ir.Lowered]) -> None:
        plan = self.call_plans[op.result]
        match plan:
            case ResumableTail():
                self.resumable_tail_call(op)
                self.tail_calls.add(op.result)
            case JoinedNumber(wanted, as_value):
                self.joined_number(op, wanted, as_value)
            case TailCall():
                self.tail_call(op)
            case OptionalValue(as_value):
                self.pass_optional(op.result, self.native_call(op, self.reprs.routes[op.result],
                                                               self.slots.results[op.result][0]), as_value)
            case Expanded():
                self.expand(op.result, lambda out, nout: self.call_into(op, out, nout))
            case Dispatched(dispatch, wanted):
                self.bundle_items[op.result] = self.dispatched_call(op, dispatch, wanted)
            case NativeFirst(wanted, otherwise):
                route = self.reprs.routes.get(op.result)
                if route is None:
                    self.unplanned_call(op, otherwise)
                    return
                native = self.native_call(op, route, self.slots.results[op.result][0])
                self.bundle_items[op.result] = [native] if wanted >= 1 or native.owned is not None else []
            case TailCall() | Expanded() | Fixed():
                self.unplanned_call(op, plan)

    def unplanned_call(self, op: ir.Call[ir.Lowered], plan: TailCall | Expanded | Fixed) -> None:
        """A call made through none of the entries that plans one: into the caller's results, expanded, or into
        slots of its own."""
        match plan:
            case TailCall():
                self.tail_call(op)
            case Expanded():
                self.expand(op.result, lambda out, nout: self.call_into(op, out, nout))
            case Fixed(0):
                self.call_into(op, "NULL", "0")
            case Fixed(1):
                target = self.result_slot_item(self.slots.item(op.result, 0))
                self.call_into(op, f"&{target.c}", "1")
                self.bundle_items[op.result] = [target]
            case Fixed(wanted):
                base = self.slots.item(op.result, 0)
                self.call_into(op, f"&{self.slot_ref(base)}", str(wanted))
                self.bundle_items[op.result] = [Emitted(Repr.VALUE, self.slot_ref(base + i), owned=base + i)
                                                for i in range(wanted)]

    def tail_call(self, op: ir.Call[ir.Lowered]) -> None:
        # a tail call writes straight into our caller's result slots
        self.call_into(op, "out", "nout")
        self.tail_calls.add(op.result)

    def dispatched_call(self, op: ir.Call[ir.Lowered] | ir.Compute[ir.Lowered], dispatch: "Dispatch",
                        wanted: int) -> list[Emitted]:
        """A call through a value, or an operator calling its metamethod, made straight to what it can reach
        (codegen's Dispatch): to its one target, or to the one of several whose closure the value is, or to an
        operator's when its operand is a table, and through the dynamic call or the runtime's operator otherwise.
        What it gives: its one item, or none when nothing wants it."""
        callee = self.dispatched_callee(op, dispatch)
        captures = any(isinstance(target, int) and self.res_function(target).upvalues for target in dispatch.targets)
        held = None
        if captures and op.result in self.borrows.disturbed_methods:
            # the method may replace itself in its receiver while it runs, and its captures are its closure's
            held = self.new_label("m")
            self.declare(CType.VALUE, held, callee)
            self.emit(f"rt_incref({held});")
            callee = held
        routes = self.reprs.targets[op.result]
        if not dispatch.tested:
            closure = f"rt_closure_get({callee})" if callee is not None else None
            item = self.dispatch_target(op, dispatch.targets[0], routes[0], closure, wanted,
                                        self.slots.results[op.result][0])
            if held is not None:
                self.emit(f"rt_decref({held});")
            return [item] if wanted >= 1 or item.owned is not None else []
        assert known_passed(op).tail is None, "a call telling its targets apart has no trailing values"
        out = self.dispatch_out(op, wanted)
        value = closure = None
        if callee is not None:
            value = self.new_label("f")
            self.declare(CType.VALUE, value, callee)
        if captures:
            closure = self.new_label("cl")
            self.declare(CType.CLOSURE, closure, f"{value}.tag == RT_FUN_COUNTED ? rt_closure_get({value}) : NULL")
        for i, (target, route) in enumerate(zip(dispatch.targets, routes, strict=True)):
            last = i == len(dispatch.targets) - 1 and not dispatch.guarded
            lead = "" if i == 0 else "else "
            if isinstance(op, ir.Compute):
                test = self.handler_test(op, dispatch)
            else:
                assert value is not None, "a call telling its targets apart has the closure it tests"
                test = self.identity_test(target, value, closure)
            self.emit(f"{lead}{{" if last else f"{lead}if ({test}) {{")
            item = self.dispatch_target(op, target, route, closure, wanted, self.slots.results[op.result][i])
            if out is not None:
                self.take_item(out, item)
            elif item.owned is not None:
                # a result nothing wants, which the branches can't each hand on
                self.emit(f"rt_release(&{item.c});")
            self.emit("}")
        if isinstance(op, ir.Compute):
            assert out is not None, "an operator gives its value"
            self.emit("else {")
            if out.repr == Repr.BOOLEAN:
                self.emit(f"{out.c} = {self.compared_c(op)};")
            else:
                self.operator_into(op, out.c)
            self.emit("}")
        elif dispatch.nil_otherwise:
            # calling nil errors before the arguments are looked at, with the message the dynamic call gives
            if isinstance(op.target, ir.Method):
                call = f"rt_call_method(NULL, 0, {value}, {self.cart.const_str(op.target.name)}, NULL, 0);"
            else:
                call = f"rt_call(NULL, 0, {value}, NULL, 0);"
            if self.cart.kind_checks == KindChecks.CHECKED:
                # anything but nil here is a callee the flow missed, which the call would run and drop its results
                self.emit(f"else {{ rt_check_kind({value}, RT_KIND_NIL, {self.where()}); {call} }}")
            else:
                self.emit(f"else {call}")
        elif dispatch.guarded:
            self.emit("else {")
            self.call_into(op, f"&{out.c}" if out is not None else "NULL", "1" if out is not None else "0")
            self.emit("}")
        if held is not None:
            self.emit(f"rt_decref({held});")
        return [out] if out is not None else []

    def dispatch_out(self, op: ir.Call[ir.Lowered] | ir.Compute[ir.Lowered], wanted: int) -> Optional[Emitted]:
        """Where every branch of a dispatch that tells its targets apart gives its result: a comparison's truth, an
        operator's value, a call's one result."""
        if isinstance(op, ir.Call):
            return self.result_slot_item(self.slots.item(op.result, 0)) if wanted >= 1 else None
        if op.operator.value in COMPARE:
            truth = self.new_label("c")
            self.declare(CType.BOOLEAN, truth, "false")
            return Emitted(Repr.BOOLEAN, truth)
        self.result_slot(op.result)
        return self.values[op.result]

    def handler_test(self, op: ir.Compute[ir.Lowered], dispatch: "Dispatch") -> str:
        """Whether an operator calls the metamethod its dispatch targets: when the operand that holds it is a table,
        and for equality only between two tables that aren't one."""
        assert dispatch.handler_of is not None, "an operator's dispatch names the operand holding its handler"
        operand = self.value_c(dispatch.handler_of)
        if op.operator not in (ir.Operator.EQUAL, ir.Operator.NOT_EQUAL):
            return f"rt_is_table({operand})"
        a, b = (self.value_c(value) for value in op.inputs)
        return f"rt_is_table({a}) && rt_is_table({b}) && !rt_std_rawequal({a}, {b}).b"

    def dispatched_callee(self, op: ir.Call[ir.Lowered] | ir.Compute[ir.Lowered], dispatch: "Dispatch") -> Optional[str]:
        """The C of the closure a dispatched call is through, when it tests it or passes a target its captures; a
        method's is what the planned read of it gives. An operator tests its operand instead."""
        if isinstance(op, ir.Compute):
            return None
        if not dispatch.tested and not any(isinstance(target, int) and self.res_function(target).upvalues
                                           for target in dispatch.targets):
            return None
        match op.target:
            case ir.Indirect(value):
                return self.value_c(value)
            case ir.Method():
                method = self.named_read(op.result, op.arguments.prefix[0])
                assert method is not None and method.form == Form.VALUE, "a dispatched method has a planned read"
                return method.code
        raise AssertionError(op.target)

    def identity_test(self, target: int | str, value: str, closure: Optional[str]) -> str:
        """Whether value is the closure of target: the one pinned closure a function without captures or a builtin
        has, at its handle, or one of a capturing function's, whose entry is the function's."""
        if isinstance(target, str):
            handle = self.cart.closure_handle(self.cart.builtin_wrapper(target))
            return f"{value}.tag == RT_FUN_PINNED && {value}.idx == {handle}"
        info = self.res_function(target)
        name = self.cart.function_name(info)
        if info.upvalues:
            return f"{closure} != NULL && {closure}->fn == {name}"
        return f"{value}.tag == RT_FUN_PINNED && {value}.idx == {self.cart.closure_handle(name)}"

    def dispatch_target(self, op: ir.Call[ir.Lowered] | ir.Compute[ir.Lowered], target: int | str,
                        route: Optional[NativeRoute], closure: Optional[str], wanted: int,
                        slot: Optional[int]) -> Emitted:
        """One target of a dispatched call called with its arguments: a cart function through its native entry,
        a builtin through the entry a call naming it would take."""
        if route is not None:
            return self.native_call(op, route, slot, closure)
        assert isinstance(target, str), "a dispatched function's native entry fits the call"
        arguments = known_passed(op)
        self.prepare_tail(arguments)
        args, n = self.arguments_array(arguments), self.arguments_count(arguments)
        symbol = self.cart.builtin_symbol(target)
        if wanted == 0:
            self.emit(f"{symbol}(NULL, 0, {args}, {n});")
            item = Emitted(Repr.SCALAR, "RT_NIL_V")
        else:
            assert slot is not None, "a builtin's wanted result has a slot"
            item = self.result_slot_item(slot)
            self.emit(f"{symbol}(&{item.c}, 1, {args}, {n});")
        self.finish_tail(op, arguments)
        return item

    def take_item(self, out: Emitted, item: Emitted) -> None:
        """Moves what a branch's call gave into where every branch gives its result."""
        if out.repr == Repr.BOOLEAN:
            self.emit(f"{out.c} = {self.truth_of(item)};")
            return
        if item.owned is not None:
            self.emit(f"{out.c} = {item.c}; {item.c} = RT_NIL_V;")
            item.owned = None
            return
        self.emit(f"{out.c} = {self.value_of(item)};")

    def joined_number(self, op: ir.Call[ir.Lowered], wanted: Optional[int], as_value: bool) -> None:
        from .codegen import ReturnKind
        parts = self.idioms.joined_numbers[operation_key(op)]
        array = self.new_label("cat")
        self.array(array, str(len(parts)), tuple(self.value_c(v) for v in parts))
        item = self.native_result(ReturnKind.SCALAR, f"rt_tonum_joined({array}, {len(parts)})", op.result, None)
        if wanted is None:
            self.pass_optional(op.result, item, as_value)
            return
        self.bundle_items[op.result] = [item] if wanted >= 1 else []

    def pass_optional(self, bundle: ir.Value, item: Emitted, as_value: bool) -> None:
        """Hands on a call's one value or none, which its nil stands for: as the value to a positional entry, which
        reads a missing argument as nil, and expanded to anything else."""
        if as_value:
            assert item.owned is None, "a value handed on as the one argument is owned by what gave it"
            self.bundle_items[bundle] = [item]
            return
        self.expand_optional(bundle, item)

    def expand_optional(self, bundle: ir.Value, item: Emitted) -> None:
        """The results of a call that gives one value or none, which its nil stands for, expanded as expand does."""
        fixed = self.bundles[bundle].fixed
        array, count, inline = self.expansion(fixed, f"{fixed} + 1")
        self.emit(f"{inline}[{fixed}] = {self.value_of(item)};")
        # the expansion owns it now, and rt_expand_end releases it
        if item.owned is not None:
            self.emit(f"{self.slot_ref(item.owned)} = RT_NIL_V;")
            item.owned = None
        self.declare_expansion(CType.COUNT, count, f"{fixed} + ({inline}[{fixed}].tag != RT_NIL)")
        self.declare_expansion(CType.VALUES, array, inline)
        self.expanded[bundle] = (array, count, fixed)

    def result_slot_item(self, slot: int) -> Emitted:
        return Emitted(Repr.VALUE, self.slot_ref(slot), owned=slot)

    def call_into(self, op: ir.Call[ir.Lowered], out: str, nout: str) -> None:
        self.prepare_tail(op.arguments)
        match op.target:
            case ir.Method(name):
                key = f"RT_CONST_STR({self.cart.const_str(name)})"
                # the receiver goes first in the arguments, which are then the method's own
                if op.arguments.tail is not None and self.reprs.is_expanded(op.arguments.tail):
                    array, count, fixed = self.expanded[op.arguments.tail]
                    for i, value in enumerate(op.arguments.prefix):
                        self.emit(f"{array}[{i}] = {self.value_c(value)};")
                    args, n = array, count
                else:
                    args, n = self.arguments_array(op.arguments), self.arguments_count(op.arguments)
                # a resumed call finds its callee again, which only the runtime's lookup may do
                method = None if self.resumable else self.named_read(op.result, op.arguments.prefix[0])
                # calling a number errors, which the runtime's lookup and call report
                if method is not None and method.form == Form.VALUE:
                    self.emit(f"rt_call_method({out}, {nout}, {method.code}, {self.cart.const_str(name)}, {args}, {n});")
                elif self.resumable:
                    self.suspension_point(f"rt_rmethod_call({out}, {nout}, {key}, {args}, {n})")
                else:
                    self.emit(f"rt_method_call({out}, {nout}, {key}, {args}, {n});")
            case ir.Builtin("yield"):
                assert self.resumable
                args, n = self.arguments_array(op.arguments), self.arguments_count(op.arguments)
                self.suspension_point(f"rt_yield_point({out}, {nout}, {args}, {n})")
            case ir.Builtin(name):
                args, n = self.arguments_array(op.arguments), self.arguments_count(op.arguments)
                self.emit(f"{self.cart.builtin_symbol(name)}({out}, {nout}, {args}, {n});")
            case ir.Direct(function):
                info = self.res_function(function)
                args, n = self.arguments_array(op.arguments), self.arguments_count(op.arguments)
                name = self.cart.function_globals[function]
                self_arg = f"rt_closure_get(G[{self.cart.global_index(name)}])" if info.upvalues else "NULL"
                if function in self.cart.resumable:
                    assert self.resumable
                    self.suspension_point(f"rt_rcall_static({self.cart.function_name(info)}, {self_arg}, {out}, {nout}, {args}, {n})")
                else:
                    self.emit(f"{self.cart.function_name(info)}({self_arg}, {out}, {nout}, {args}, {n});")
            case ir.Indirect(function):
                args, n = self.arguments_array(op.arguments), self.arguments_count(op.arguments)
                if self.resumable:
                    self.suspension_point(f"rt_rcall({out}, {nout}, {self.value_c(function)}, {args}, {n})")
                else:
                    self.emit(f"rt_call({out}, {nout}, {self.value_c(function)}, {args}, {n});")
        self.finish_tail(op, op.arguments)

    def resumable_tail_call(self, op: ir.Call[ir.Lowered]) -> None:
        """`return f(...)` that can suspend, which leaves this function's frame before f starts as Lua's tail call
        would: f's frame takes its place in the coroutine, so a coroutine whose functions hand on to each other
        this way, as a game's modes do, keeps one frame for them rather than one more each time."""
        self.prepare_tail(op.arguments)
        arguments = op.arguments
        if arguments.tail is not None and self.reprs.is_expanded(arguments.tail):
            array, count, fixed = self.expanded[arguments.tail]
            for i, value in enumerate(arguments.prefix):
                self.emit(f"{array}[{i}] = {self.value_c(value)};")
            args, n = array, count
        else:
            args, n = self.arguments_array(arguments), self.arguments_count(arguments)
        match op.target:
            case ir.Method(name):
                held = f"rt_tail_method(RT_CONST_STR({self.cart.const_str(name)}), {args}, {n})"
            case ir.Indirect(function):
                held = f"rt_tail_value({self.value_c(function)}, {args}, {n})"
            case ir.Direct(function):
                info = self.res_function(function)
                global_name = self.cart.function_globals[function]
                self_arg = f"rt_closure_get(G[{self.cart.global_index(global_name)}])" if info.upvalues else "NULL"
                held = f"rt_tail_static({self.cart.function_name(info)}, {self_arg}, {args}, {n})"
            case _:
                raise AssertionError(op.target)
        # a C local rather than a place in the frame, which is gone by the time it's read
        self.label_ids += 1
        tail = f"L{self.label_ids}_tail"
        self.emit(f"rt_tail* {tail} = {held};")
        self.finish_tail(op, arguments)
        # the frame goes with everything it holds, so nothing of it is touched after
        self.emit(f"rt_tail_call(out, nout, F, {tail});")
        self.emit("return;")

    def suspension_point(self, call: str) -> None:
        """A call that may suspend this function: it then records where to resume and returns; resuming jumps
        back here and makes the call again, which re-enters the suspended callee instead of starting it."""
        self.resume_points += 1
        k = self.resume_points
        self.lines.append(f"resume_{k}:;")
        self.emit(f"if ({call}) {{ F->base.resume_at = {k}; return; }}")

    def native_call(self, op: ir.Call[ir.Lowered] | ir.Compute[ir.Lowered], route: NativeRoute,
                    slot: Optional[int], closure: Optional[str] = None) -> Emitted:
        """The call made through a native entry or as numeric code, as its route says: its single result (an empty
        item for calls that give none). A call through a value, or an operator calling its metamethod, passes the C
        of the closure whose captures its target takes."""
        from .codegen import ArgumentLayout
        if isinstance(route, NumericRoute):
            assert isinstance(op, ir.Call), "an operator is no numeric builtin"
            return self.numeric_call(op, route)
        arguments = known_passed(op)
        entry, count, expanded, forward_varargs = route.entry, route.count, route.expanded, route.forward_varargs
        storage = None
        if isinstance(route.callee, int):
            storage = self.storage_target(op.result_storage)
            symbol = self.cart.function_name(self.res_function(route.callee)) + "_" + entry.result.value[1]
        else:
            symbol = route.callee
        tail = arguments.tail
        known = len(arguments.prefix) + (count.value if count.value is not None else 0)
        assert expanded == (tail is not None and tail in self.reprs.expanded), "a route made for the expansion there is"
        args = [storage or "NULL"] if entry.storage else []
        if entry.captures:
            assert isinstance(route.callee, int), "only a cart function's entry takes captures"
            args.append(closure if closure is not None else
                        f"rt_closure_get(G[{self.cart.global_index(self.cart.function_globals[route.callee])}])")
        if route.packed:
            self.prepare_tail(arguments)
            array, size = self.arguments_array(arguments), self.arguments_count(arguments)
            if entry.layout == ArgumentLayout.PACKED:
                args += [array, size]
            else:
                for i, t in enumerate(entry.params):
                    value = f"rt_arg({array}, {size}, {i})" if count.value is None or i < known \
                        else self.missing_argument(entry, i)
                    arg = self.new_label("a")
                    self.declare(CType.NUMBER if t == NUM else CType.VALUE, arg, value + (".num.bits" if t == NUM else ""))
                    args.append(arg)
                if entry.counted:
                    args.append(size)
                if entry.vararg:
                    base = len(entry.params)
                    args += [f"({size} > {base} ? {array} + {base} : NULL)", f"({size} > {base} ? {size} - {base} : 0)"]
        else:
            values = [self.value_c(v) for v in arguments.prefix]
            if tail is not None and not forward_varargs:
                values += [self.value_of(item) for item in self.items(tail)]
            for i, t in enumerate(entry.params):
                value = values[i] if i < len(values) else self.missing_argument(entry, i)
                arg = self.new_label("a")
                if t == NUM and i < len(arguments.prefix) and self.values[arguments.prefix[i]].repr == Repr.NUMBER:
                    self.declare(CType.NUMBER, arg, self.values[arguments.prefix[i]].c)
                else:
                    self.declare(CType.NUMBER if t == NUM else CType.VALUE, arg, value + (".num.bits" if t == NUM else ""))
                args.append(arg)
            if entry.counted:
                assert count.value is not None, "a counted entry's count is known or read from the array"
                args.append(str(known))
            if forward_varargs:
                args += list(self.varargs())
            elif entry.vararg:
                rest = values[len(entry.params):]
                if rest:
                    array = self.new_label("va")
                    self.array(array, str(len(rest)), tuple(rest))
                    args += [array, str(len(rest))]
                else:
                    args += ["NULL", "0"]
            elif entry.words is not None:
                args += self.words(arguments, len(entry.params), entry.words)
        call = f"{symbol}({', '.join(args)})"
        result = self.native_result(entry.result, call, op.result, slot)
        self.finish_tail(op, arguments)
        return result

    def missing_argument(self, entry: "NativeEntry", index: int) -> str:
        """What a native entry is given for a parameter its call passes nothing for: its default, else nil."""
        if entry.params[index] == NUM and index >= len(entry.params) - len(entry.defaults):
            return self.cart_number(entry.defaults[index - len(entry.params) + len(entry.defaults)])
        return "RT_NIL_V"

    def words(self, arguments: ir.Arguments, first: int, default: int) -> list[str]:
        """The array and count of the arguments from `first` on as fix32 words, as rt_num_value reads each: a
        constant is read now, and when all of them are, the words are data rather than an array built here."""
        items = [self.number_c(value) if value not in self.flow.constants
                 else f"(int32_t)0x{self.cart.evaluator.number(self.flow.constants[value], default) & 0xFFFFFFFF:08x}"
                 for value in arguments.prefix[first:]]
        if arguments.tail is not None:
            items += [item.c if item.repr == Repr.NUMBER else f"{self.value_of(item)}.num.bits"
                      for item in self.items(arguments.tail)[max(first - len(arguments.prefix), 0):]]
        if not items:
            return ["NULL", "0"]
        if arguments.tail is None and all(value in self.flow.constants for value in arguments.prefix[first:]):
            return [self.cart.static_data("int32_t", tuple(items)), str(len(items))]
        # only the call reads it, so it needs no name and no place in a resumable frame
        return [f"(const int32_t[]){{{', '.join(items)}}}", str(len(items))]

    def native_result(self, kind: "ReturnKind", call: str, value: ir.Value, slot: Optional[int]) -> Emitted:
        from .codegen import ReturnKind
        if kind == ReturnKind.NONE:
            self.emit(call + ";")
            return Emitted(Repr.SCALAR, "RT_NIL_V")
        if kind == ReturnKind.NUMBER:
            name = self.new_label("n", value)
            self.declare(CType.NUMBER, name, call)
            return Emitted(Repr.NUMBER, name)
        if kind == ReturnKind.BOOLEAN:
            name = self.new_label("c", value)
            self.declare(CType.BOOLEAN, name, call)
            return Emitted(Repr.BOOLEAN, name)
        if kind == ReturnKind.SCALAR:
            name = self.new_label("v", value)
            self.declare(CType.VALUE, name, call)
            return Emitted(Repr.SCALAR, name)
        assert slot is not None, "an owned result has a slot"
        self.fill(self.slot_ref(slot), call)
        return Emitted(Repr.VALUE, self.slot_ref(slot), owned=slot)

    def numeric_call(self, op: ir.Call[ir.Lowered], route: NumericRoute) -> Emitted:
        symbol, fixed = route.symbol, route.fixed
        values = op.arguments.prefix
        args = []
        for value in values:
            n = self.new_label("n")
            self.declare(CType.NUMBER, n, self.number_c(value))
            args.append(f"((fix32_t){{.bits = {n}}})" if fixed else n)
        if symbol in ("min", "max"):
            a, b = args
            code = f"({a} {'<' if symbol == 'min' else '>'} {b} ? {a} : {b})"
        elif symbol == "mid":
            a, b, c = args
            code = f"({a} > {b} ? ({b} > {c} ? {b} : ({a} > {c} ? {c} : {a})) : ({a} > {c} ? {a} : ({b} > {c} ? {c} : {b})))"
        else:
            code = f"{symbol}({', '.join(args)})" + (".bits" if fixed else "")
        result = self.new_label("n", op.result)
        self.declare(CType.NUMBER, result, code)
        return Emitted(Repr.NUMBER, result)

    # ---- returning ----

    def return_values(self, values: ir.Arguments) -> set[str]:
        """Returns the values, and gives the slots it moved them out of, which then hold nothing."""
        from .codegen import ReturnKind
        if self.native_entry is not None:
            kind = self.native_entry.result
            if kind == ReturnKind.NONE:
                return set()
            first = self.first_value(values)
            if first is None:
                self.emit("__builtin_unreachable();")
                return set()
            if kind == ReturnKind.NUMBER:
                self.emit(f"result = {self.item_number(first)};")
            elif kind == ReturnKind.SCALAR:
                self.emit(f"result = {self.value_of(first)};")
            elif first.owned is not None:
                self.emit(f"result = {first.c}; {first.c} = RT_NIL_V;")
                return {first.c}
            elif values.prefix and (taken := self.take(values.prefix[0])) is not None:
                self.emit(f"result = {taken.c};")
                self.give_up(taken)
                return {taken.c}
            else:
                self.emit(f"rt_store(&result, {self.value_of(first)});")
            return set()
        tail = values.tail
        if tail is not None and tail in self.tail_calls:
            return set()
        self.prepare_tail(values)
        array, count = self.arguments_array(values), self.arguments_count(values)
        if array == "NULL":
            self.emit("rt_return(out, nout, NULL, 0);")
        else:
            self.emit(f"rt_return(out, nout, {array}, {count});")
        if tail is not None and self.reprs.is_expanded(tail):
            self.end_expansion(tail)
        return set()

    def first_value(self, values: ir.Arguments) -> Optional[Emitted]:
        if values.prefix:
            return self.values[values.prefix[0]]
        if values.tail is None:
            return None
        if self.reprs.is_expanded(values.tail):
            array, count, fixed = self.expanded[values.tail]
            return Emitted(Repr.VALUE, f"rt_arg({array}, {count}, 0)")
        if isinstance(self.definitions.operation(values.tail), ir.Variadic):
            return self.vararg(0)
        items = self.items(values.tail)
        return items[0] if items else Emitted(Repr.SCALAR, "RT_NIL_V")
