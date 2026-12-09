"""The function's frame: its parameters, phis, and the C function assembled around the body, with what it owns
released on every exit."""
from typing import TYPE_CHECKING, Optional

from . import ast, ir
from .c import Declaration as CDeclaration, KindChecks, Type as CType, argument_or_nil, arguments_from, \
    closure_signature, kinds, render_scratch
from .lattice import ANY, NONE, NUM
from .bindings import BindingKind
from .representation import Repr
from .render_base import Renderer, storage_bytes, Emitted

if TYPE_CHECKING:
    from .codegen import ReturnKind


class Frame(Renderer):
    def parameters(self) -> None:
        from .codegen import ArgumentLayout
        positional = self.native_entry if self.positional_entry else None
        for i, binding in enumerate(self.function.params):
            var = binding.var
            kind = self.locals.kind(binding) or (BindingKind.PARAM if not var.reassigned else BindingKind.SLOT)
            arg = argument_or_nil(i)
            if positional is not None:
                arg = f"RT_NUM_BITS(a{i})" if positional.params[i] == NUM else f"a{i}"
            if i in self.checked.params:
                self.emit(f"rt_check_kind({arg}, {kinds(self.checked.params[i])}, {self.where()});")
            if kind == BindingKind.NUM:
                name = self.c_locals.reference(self.locals.colors.get(var, f"n_{var.name}_{i}" if var.name.isidentifier() else f"n{i}"))
                self.declare(CType.NUMBER, name, f"a{i}" if positional is not None and positional.params[i] == NUM
                             else f"{arg}.num.bits" if positional is not None else f"args[{i}].num.bits")
            elif kind == BindingKind.PARAM:
                name = self.c_locals.reference(f"p{i}")
                self.declare(CType.VALUE, name, arg)
            elif kind == BindingKind.SCALAR:
                name = self.c_locals.reference(self.locals.colors.get(var, f"s{i}"))
                self.declare(CType.VALUE, name, arg)
            elif kind == BindingKind.BOX:
                name = self.new_box()
                self.emit(f"{name} = rt_box_new({arg});")
            else:
                slot = self.slot()
                self.permanent.add(slot)
                name = self.slot_ref(slot)
                self.emit(f"rt_store(&{name}, {arg});")
            self.bindings[binding] = (kind, name)
            self.parameter_names.add(name)
        if self.kept_varargs is not None:
            values, count = arguments_from(len(self.function.params))
            kept, kept_count = self.kept_varargs
            self.declare(CType.COUNT, kept_count, count)
            self.declare(CType.VALUES, kept, f"rt_values_keep({values}, {kept_count})")

    def declare_phis(self) -> None:
        for block in self.function.blocks:
            for op in block.operations:
                if not isinstance(op, ir.Phi):
                    continue
                repr = self.reprs.values[op.result].repr
                if repr == Repr.NUMBER:
                    name = self.new_label("phi", persistent=True)
                    self.declare(CType.NUMBER, name, "0")
                    self.values[op.result] = Emitted(Repr.NUMBER, name)
                elif repr == Repr.SCALAR:
                    name = self.new_label("phi", persistent=True)
                    self.declare(CType.VALUE, name, "RT_NIL_V")
                    self.values[op.result] = Emitted(Repr.SCALAR, name)
                else:
                    slot = self.slot()
                    self.permanent.add(slot)
                    self.values[op.result] = Emitted(Repr.VALUE, self.slot_ref(slot), owned=slot)

    def assign_phi(self, phi: ir.Value, incoming: ir.Value) -> None:
        e = self.values[phi]
        if e.repr == Repr.NUMBER:
            self.emit(f"{e.c} = {self.number_c(incoming)};")
        elif e.repr == Repr.SCALAR:
            self.emit(f"{e.c} = {self.value_c(incoming)};")
        else:
            self.emit(f"rt_store(&{e.c}, {self.value_c(incoming)});")

    # ---- assembling ----

    def assemble(self, node: Optional[ast.Function]) -> list[str]:
        from .codegen import ArgumentLayout, ReturnKind
        lines = self.lines
        self.lines = []
        self.emit("exit:;")
        if self.resumable:
            self.emit(f"for (uint16_t i = 0; i < {max(self.nslots, 1)}; i++) rt_release(&{self.owned}[i]);")
            if self.kept_varargs is not None:
                self.emit(f"rt_values_drop({self.kept_varargs[0]}, {self.kept_varargs[1]});")
        else:
            for slot in sorted(self.exit_slots):
                self.emit(f"rt_release(&{slot});")
            if self.cart.kind_checks == KindChecks.CHECKED:
                self.emit(f"for (uint16_t i = 0; i < {max(self.nslots, 1)}; i++) rt_check_empty({self.owned}[i], {self.where()});")
        for box in self.boxes:
            self.emit(f"if ({box}) rt_box_decref({box});")
        for builder in self.builders:
            self.emit(f"rt_builder_free(&{builder});")
        assert set(self.local_tables) == set(self.function.frame_storage)
        assert not (self.resumable and (self.local_tables or self.takes_arena)), "a frame that can suspend keeps no storage"
        # a frame whose tables die before anything it calls can take from the arena uses the room at its top
        # without taking it, so it has nothing to give back
        leaf = not self.takes_arena and self.info.index not in self.cart.calling_into_arena
        arena = self.new_label("arena") if self.takes_arena or self.local_tables and not leaf else None
        if arena is not None:
            self.emit(f"rt_frame_rewind(&ARENA, {arena});")
        keeps_record = self.unwinding and self.owns_anything()
        if keeps_record:
            self.emit("rt_unwind_pop(UNWIND, &H.base);")
        epilogue = self.lines
        body = lines + epilogue
        header = [closure_signature(self.c_name) + " {"]
        if self.native_entry:
            header[0] = self.native_entry.signature(self.c_name) + " {"
        if node is not None and node.name:
            header[0] = f"// {node.name} (line {node.line})\n" + header[0]
        if self.resumable:
            return self.resumable_function(header, body)
        record: list[str] = []
        if self.unwinding:
            record, held = self.unwind_record(keeps_record)
            prologue = [f"    {held} H = {{0}};"]
            if keeps_record:
                prologue.append(f"    rt_unwind_push(UNWIND, &H.base, {held}_release);")
        else:
            prologue = [f"    rt_value {self.owned}[{max(self.nslots, 1)}] = {{0}};"]
            prologue += [f"    rt_box* {box} = NULL;" for box in self.boxes]
            prologue += [f"    rt_builder {builder} = {{0}};" for builder in self.builders]
            if self.cart.kind_checks == KindChecks.CHECKED and self.owns_anything():
                prologue.append(f"    rt_check_outside_coroutines({self.where()});")
        prologue += ["    " + line for line in self.hoisted]
        if self.local_tables:
            size = storage_bytes(self.function.frame_storage)
            taken = f"rt_frame_take(&ARENA, &{arena}, {size})" if arena is not None else f"rt_arena_room(&ARENA, {size})"
            if arena is not None:
                prologue.append(f"    rt_arena {arena};")
            prologue.append(f"    uint8_t* {self.frame_base} = {taken};")
        elif arena is not None:
            prologue.append(f"    rt_arena {arena} = ARENA;")
        if self.native_entry:
            entry = self.native_entry
            if entry.result == ReturnKind.NUMBER:
                prologue.append("    int32_t result;")
            elif entry.result in (ReturnKind.VALUE, ReturnKind.SCALAR):
                prologue.append("    rt_value result = RT_NIL_V;")
            prologue.append("    (void)self;" if entry.captures else "")
            ending = "    return;" if entry.result == ReturnKind.NONE else "    return result;"
            if self.specialized:
                return record + header + prologue + body + [ending, "}", ""]
            # a call through a value has nowhere of its own to put the result
            wrapped = ["NULL"] if entry.storage else []
            wrapped += ["self"] if entry.captures else []
            if entry.layout == ArgumentLayout.PACKED:
                wrapped += ["args", "nargs"]
            else:
                wrapped += [f"args[{i}].num.bits" if t == NUM else argument_or_nil(i)
                            for i, t in enumerate(entry.params)]
                if entry.vararg:
                    base = len(entry.params)
                    wrapped += list(arguments_from(base))
            call = f"{self.c_name}_{entry.result.value[1]}({', '.join(wrapped)})"
            wrapper = [
                closure_signature(self.c_name) + " {",
                "    (void)self; (void)args; (void)nargs;",
            ]
            # the native entry trusts its parameters' kinds, which calls through this one must then have
            if self.cart.kind_checks == KindChecks.CHECKED and entry.layout != ArgumentLayout.PACKED:
                wrapper += [f"    rt_check_kind({argument_or_nil(i)}, {kinds(t)}, {self.where()});"
                            for i, t in enumerate(entry.params) if t not in (NONE, ANY)]
            if entry.result == ReturnKind.NONE:
                wrapper += [f"    {call};", "    rt_return(out, nout, NULL, 0);"]
            else:
                wrapper += [f"    rt_value result = {'RT_NUM_BITS(' + call + ')' if entry.result == ReturnKind.NUMBER else call};",
                            "    rt_return(out, nout, &result, 1);"]
                if entry.result == ReturnKind.VALUE:
                    wrapper.append("    rt_decref(result);")
            wrapper.append("}")
            return record + header + prologue + body + [ending, "}", ""] + wrapper
        prologue += ["    (void)self; (void)out; (void)nout; (void)args; (void)nargs;"]
        return record + header + prologue + body + ["    return;", "}"]

    def owns_anything(self) -> bool:
        return self.nslots > 0 or bool(self.boxes or self.builders or self.expansions)

    def released_fields(self, frame: str) -> list[str]:
        """Releasing what a frame owns past its slots, read through frame: its boxes, builders and expansions."""
        lines = [f"if ({frame}{name}) rt_box_decref({frame}{name});" for name in map(self.field_name, self.boxes)]
        lines += [f"rt_builder_free(&{frame}{self.field_name(builder)});" for builder in self.builders]
        lines += [f"if ({frame}{self.field_name(array)}) rt_expand_drop({frame}{self.field_name(array)}, {fixed}, "
                  f"{frame}{self.field_name(count)});" for array, count, fixed in self.expansions]
        return lines

    def field_name(self, reference: str) -> str:
        return reference.removeprefix("H.") if self.unwinding else self.c_locals.raw(reference)

    def unwind_record(self, keeps_record: bool) -> tuple[list[str], str]:
        """The record a frame keeps on the unwind chain, and its release, for a frame that may run in a coroutine."""
        held = f"{self.c_name}_{self.native_entry.result.value[1]}_held" if self.native_entry else f"{self.c_name}_held"
        fields = [CDeclaration(CType.VALUE, "r", str(max(self.nslots, 1)))]
        fields += [CDeclaration(CType.BOX, self.field_name(box)) for box in self.boxes]
        fields += [CDeclaration(CType.BUILDER, self.field_name(builder)) for builder in self.builders]
        for array, count, _ in self.expansions:
            fields += [CDeclaration(CType.VALUES, self.field_name(array)), CDeclaration(CType.COUNT, self.field_name(count))]
        out = ["typedef struct {", "    rt_unwind base;"] + [f"    {item.render()};" for item in fields] + [f"}} {held};", ""]
        if keeps_record:
            out += [f"static void {held}_release(rt_unwind* unwind) {{",
                    f"    {held}* H = ({held}*)unwind;",
                    f"    for (uint16_t i = 0; i < {max(self.nslots, 1)}; i++) rt_release(&H->r[i]);"]
            out += ["    " + line for line in self.released_fields("H->")]
            out += ["}", ""]
        return out, held

    def resumable_function(self, header: list[str], body: list[str]) -> list[str]:
        """The function with every C local moved into a heap frame, so it can return at a suspension point and
        later re-enter there with all its state; its slots and boxes are what the frame owns."""
        frame = f"{self.c_name}_frame"
        fields = [CDeclaration(CType.VALUE, "r", str(max(self.nslots, 1)))]
        fields += [CDeclaration(CType.BOX, self.c_locals.raw(box)) for box in self.boxes]
        fields += [CDeclaration(CType.BUILDER, self.c_locals.raw(builder)) for builder in self.builders]
        fields += self.c_locals.fields
        out = ["typedef struct {", "    rt_frame base;"] + [f"    {item.render()};" for item in fields] \
            + ["    " + line for line in render_scratch(self.c_locals.scratch)] + [f"}} {frame};", ""]
        out += [f"static void {self.c_name}_release(rt_frame* frame) {{",
                f"    {frame}* F = ({frame}*)frame;",
                f"    for (uint16_t i = 0; i < {max(self.nslots, 1)}; i++) rt_release(&F->r[i]);"]
        out += ["    " + line for line in self.released_fields("F->")]
        if self.kept_varargs is not None:
            out.append(f"    rt_values_drop({self.kept_varargs[0]}, {self.kept_varargs[1]});")
        out += ["}", ""]
        prologue = [f"    {frame}* F = rt_frame_enter(sizeof({frame}), {self.c_name}, self, {self.c_name}_release);",
                    "    (void)self; (void)out; (void)nout; (void)args; (void)nargs;",
                    "    if (F->base.resumed) {",
                    "        F->base.resumed = false;",
                    "        switch (F->base.resume_at) {"]
        prologue += [f"            case {k}: goto resume_{k};" for k in range(1, self.resume_points + 1)]
        prologue += ["        }", "    }"]
        return out + header + prologue + body + ["    rt_frame_leave(F);", "    return;", "}"]
