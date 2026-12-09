"""Arguments passed as arrays, and the expansions of every result of a call or of the varargs into one."""
from typing import Callable, Optional

from . import ir
from .c import Type as CType
from .uses import Node
from .render_base import Renderer


class Arguments(Renderer):
    def arguments_array(self, arguments: ir.Arguments) -> str:
        prefix = [self.value_c(v) for v in arguments.prefix]
        tail = arguments.tail
        if tail is not None and self.reprs.is_expanded(tail):
            array, count, fixed = self.expanded[tail]
            for i, value in enumerate(prefix):
                self.emit(f"{array}[{i}] = {value};")
            return array
        values = prefix + ([self.value_of(item) for item in self.items(tail)] if tail is not None else [])
        if not values:
            return "NULL"
        array = self.new_label("a")
        self.array(array, str(len(values)), tuple(values))
        return array

    def arguments_count(self, arguments: ir.Arguments) -> str:
        if arguments.tail is not None and self.reprs.is_expanded(arguments.tail):
            return self.expanded[arguments.tail][1]
        return str(len(arguments.prefix) + (len(self.items(arguments.tail)) if arguments.tail is not None else 0))

    def expansion(self, fixed: int, extent: str) -> tuple[str, str, str]:
        """An expansion's array, count and inline buffer. Where an error can leave the frame while the expansion
        owns its values, the array and count outlive their statement as what releasing the frame reads."""
        if self.unwinding:
            self.label_ids += 1
            array, count = self.owned_name(f"L{self.label_ids}_x"), self.owned_name(f"L{self.label_ids}_n")
            inline = self.new_label("in")
        elif self.resumable:
            array, count = self.new_label("x", persistent=True), self.new_label("n", persistent=True)
            inline = self.new_label("in")
        else:
            array, count = self.new_label("x"), self.new_label("n")
            inline = self.c_locals.derived(array, "_in")
        if self.unwinding or self.resumable:
            self.expansions.append((array, count, fixed))
        self.array(inline, extent)
        self.expansion_buffers[array] = inline
        return array, count, inline

    def declare_expansion(self, type: CType, name: str, value: Optional[str] = None) -> None:
        if not self.unwinding:
            self.declare(type, name, value)
            return
        if value is not None:
            self.emit(f"{name} = {value};")

    def expand(self, bundle: ir.Value, call_emit: Optional[Callable[[str, str], None]]) -> None:
        """Every result of a call or the varargs, into an array that also has room for the consumer's prefix."""
        assert bundle not in self.expanded, "a bundle is expanded once, by what takes all of it"
        fixed = self.bundles[bundle].fixed
        array, count, inline = self.expansion(fixed, f"{fixed} + RT_EXPAND_INLINE")
        self.declare_expansion(CType.COUNT, count)
        source = self.definitions.operation(bundle)
        if isinstance(source, ir.Variadic):
            values, size = self.varargs()
            self.declare_expansion(CType.VALUES, array, f"rt_expand_values({inline}, {fixed}, {values}, {size}, &{count})")
        else:
            assert call_emit is not None, "a call's results are expanded as it is made"
            call_emit("NULL", "RT_MULTRET")
            # take the results out of the shared buffer before anything else can overwrite it
            self.declare_expansion(CType.VALUES, array, f"rt_expand_results({inline}, {fixed}, &{count})")
        self.expanded[bundle] = (array, count, fixed)

    def end_expansion(self, bundle: ir.Value) -> None:
        array, count, fixed = self.expanded[bundle]
        self.emit(f"rt_expand_end({array}, {self.expansion_buffers[array]}, {fixed}, {count});")
        if self.unwinding or self.resumable:
            self.emit(f"{array} = NULL;")

    def prepare_tail(self, arguments: ir.Arguments) -> None:
        tail = arguments.tail
        if tail is not None and tail in self.reprs.expanded_varargs:
            self.expand(tail, None)

    def finish_tail(self, op: Node, arguments: ir.Arguments) -> None:
        tail = arguments.tail
        if tail is not None and self.reprs.is_expanded(tail) and self.bundles[tail].consumer is op:
            self.end_expansion(tail)
