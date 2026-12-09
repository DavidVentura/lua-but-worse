"""The emitter's state and what every part of it writes with: lines, C locals and owned slots, reading and
defining values, and releasing them as the release plan says."""
from dataclasses import dataclass
from enum import Enum, auto
from typing import TYPE_CHECKING, Callable, Iterable, Optional, Sequence, TypeGuard

from . import ir, access
from .c import KindChecks, Locals as CLocals, Type as CType, argument_or_nil, arguments_from
from .lattice import BOOL, FALSE, FALSY, NIL, NONE, NUM, STR, TAB, TRUE, Body, constant_type, only
from .resolve import Binding, FunctionInfo, GlobalRef, LocalRef, UpvalueRef
from .ownership import Lifetimes, Ownership, ownerships
from .fix32 import reads_as_number
from .calls import passed
from .controlflow import specialised
from .construction import first_metatables
from .walks import AllWalk, WalkStep, iterator_plans, walk_steps
from .definitions import Position, definitions
from .idioms import idioms
from .bindings import BindingKind, Live, bindings, is_local
from .value_liveness import liveness
from .resumable import resumable_tail_calls
from .borrows import CartEffects, borrows
from .callplan import Routing, call_plans
from .representation import CartReads, Repr, constant_repr, representations
from .kindchecks import checked_kinds
from .releases import FunctionWrites, release_plan, reference_holders
from .writes import CartWrites
from .uses import Uses, result_bundles, value_uses
from .slots import Counting, Kept
from .fieldcode import CRead, Guard

if TYPE_CHECKING:
    from .codegen import CartGen, ReturnKind


def shape_handle(kept: Kept, value: str) -> str:
    """The C of a value as a handle slot or element kept so keeps it, which the runtime checks it may hold."""
    if kept.counting == Counting.MAYBE:
        return f"rt_shape_handle({value}, {kept.kind.c})"
    return f"rt_shape_kept_handle({value}, {kept.kind.c}, {kept.counting.c})"


def storage_bytes(storages: Iterable[ir.FrameStorage]) -> str:
    """The bytes the storage for these tables takes, a constant C works out as it knows the struct's size."""
    return " + ".join(f"RT_STORAGE_BYTES({storage.fields})" for storage in storages) or "0"


class Proof(Enum):
    """What the compiler knows of a value going into an unboxed slot or element."""
    PRESENT = auto()    # of the slot's kind and not nil, so its stored form is written directly
    ABSENT = auto()     # nil, which every kind keeps as zero
    UNPROVEN = auto()   # converted, and checked, by the runtime


@dataclass(frozen=True)
class AllLoop:
    """An all() loop: the slot of its own reference to the table, and its place in it."""
    table: int
    cursor: str
    plan: AllWalk
    # the slot of the reference the step keeps of the element it gave, to find its place again
    last: Optional[int]


@dataclass(frozen=True)
class WalkLoop:
    """A pairs or ipairs loop that walks its table itself (WalkStep)."""
    table: int
    cursor: str
    last: Optional[int]


@dataclass(frozen=True)
class CalledLoop:
    """A loop calling what pairs or ipairs gave: the first of the three slots of their results."""
    triple: int


IteratorSlots = AllLoop | WalkLoop | CalledLoop


# what starting a loop that walks its table itself checks of it, as the builtin it stands for would
WALK_CHECKS = {ir.IteratorKind.PAIRS: "rt_pairs_check", ir.IteratorKind.NEXT: "rt_next_check",
               ir.IteratorKind.IPAIRS: "rt_ipairs_check", ir.IteratorKind.INEXT: "rt_inext_check"}


# reading these has no effect, so a value can stay as the expression itself; anything else runs once, where defined
@dataclass(frozen=True)
class CReference:
    code: str


@dataclass(frozen=True)
class CExpression:
    code: str


@dataclass
class Emitted:
    repr: Repr
    c: str
    owned: Optional[int] = None          # the r[] slot holding its reference


@dataclass(frozen=True)
class FoldedPiece:
    """A constant a folded table is built with, which no value of the code is (ir.FoldedAllocate)."""
    value: ir.ConstantValue


# what a constructor's slot or element is given
Member = ir.Value | FoldedPiece


@dataclass(frozen=True)
class Taken:
    """A reference an operation takes over from where it was held."""
    c: str
    # what would have released it: the value owning the slot, or the local
    item: Live


def present_members(values: Sequence[Optional[Member]]) -> list[Member]:
    present = [value for value in values if value is not None]
    assert len(present) == len(values), "a constructor's value missing where it is built"
    return present


def constant_emitted(value: ir.ConstantValue, const_str: Callable[[bytes], int]) -> Emitted:
    if value is None:
        return Emitted(Repr.SCALAR, "RT_NIL_V")
    if isinstance(value, bool):
        return Emitted(Repr.SCALAR, "RT_TRUE_V" if value else "RT_FALSE_V")
    if isinstance(value, int):
        return Emitted(Repr.NUMBER, f"((int32_t)0x{value & 0xFFFFFFFF:08x})")
    return Emitted(Repr.VALUE, f"RT_CONST_STR({const_str(value)})")


ARITH_C = {"+": "add", "-": "sub", "*": "mul", "/": "div", "\\": "idiv", "%": "mod", "^": "pow"}


BITWISE_FIX32 = {"&": "band", "|": "bor", "^^": "bxor", "<<": "shl", ">>": "shr", ">>>": "lshr", "<<>": "rotl", ">><": "rotr"}


DIVISION_FIX32 = {"/": "div", "\\": "fdiv", "%": "mod"}


COMPARE = {"<", "<=", ">", ">=", "==", "!="}


# from this many constant values a constructor copies them from data: below it, storing each takes less code than
# the copy's call and the data together
CONSTANT_DATA_LEAST = 4


class Renderer:
    def __init__(self, cart: "CartGen", info: FunctionInfo, c_name: str, function: ir.Function[ir.Lowered], body: Body):
        from .codegen import ArgumentLayout, ReturnKind
        self.cart = cart
        self.info = info
        self.c_name = c_name
        self.function = specialised(function, cart.reach[info.index], cart.flow, cart.facts, body)
        self.first_metatables = first_metatables(self.function)
        self.res = cart.res
        self.resumable = info.index in cart.resumable
        # A frame that can't suspend but may run in a coroutine keeps what it owns in a record on the runtime's
        # unwind chain, which an error ending the coroutine releases; a resumable one's heap frame is the coroutine's.
        self.unwinding = not self.resumable and info.index in cart.in_coroutines
        self.c_locals = CLocals("F" if self.resumable else None)
        self.result_storage = "table_storage" if function.result_storage is not None else None
        self.body = body
        # a specialized function's generic body is its closure entry alone; its direct body is the native entry
        self.specialized = info.index in cart.specialized
        if self.specialized and body == Body.GENERIC:
            self.native_entry = None
        else:
            self.native_entry = cart.native_functions.get(info.index)
        assert (function.result_storage is not None) == (self.native_entry is not None and self.native_entry.storage)
        self.positional_entry = self.native_entry is not None and self.native_entry.layout == ArgumentLayout.POSITIONAL
        # a resumable function's caller can let go of the arguments once it suspends, so its frame keeps its own
        # references to the varargs
        self.kept_varargs = (self.c_locals.reference("va"), self.c_locals.reference("nva")) \
            if self.resumable and info.node is not None and info.node.is_vararg else None
        self.numeric_entry = self.native_entry is not None and self.native_entry.result == ReturnKind.NUMBER
        self.lines: list[str] = []
        self.hoisted: list[str] = []
        self.local_names: dict[str, bool] = {}
        self.parameter_names: set[str] = set()
        self.label_ids = 0
        self.nslots = 0
        self.free_slots: list[int] = []
        self.boxes: list[str] = []
        self.builders: list[str] = []
        # the array, count and fixed prefix of each expansion an error can leave live, which releasing the frame
        # reads: NULL whenever nothing is expanded there
        self.expansions: list[tuple[str, str, int]] = []
        self.expansion_buffers: dict[str, str] = {}
        self.local_tables: set[ir.FrameStorage] = set()
        # where the frame's storage starts, from which each of its tables in frame storage is at a fixed offset
        self.frame_base: Optional[str] = None
        # whether anything takes storage from the arena as it's built, which the frame gives back when it returns
        self.takes_arena = False
        self.resume_points = 0
        self.values: dict[ir.Value, Emitted] = {}
        self.bindings: dict[Live, tuple[BindingKind, str]] = {}     # binding -> (kind, C name)
        self.binding_slot: dict[Live, int] = {}
        self.permanent: set[int] = set()
        self.expanded: dict[ir.Value, tuple[str, str, int]] = {}
        # calls that give one value or none, passed on as the one value or nil to an entry that reads nil as missing
        self.iterators: dict[ir.Value, IteratorSlots] = {}
        self.numeric_loops: dict[ir.Value, tuple[str, str, str]] = {}
        self.pending_constructors: dict[ir.Value, list[Optional[ir.Value]]] = {}
        # how many of a pending constructor's values are still to come: a cart's data can be a constructor of
        # thousands, which looking through on every store would make quadratic
        self.unfilled: dict[ir.Value, int] = {}
        self.element_values: dict[object, ir.Value] = {}
        self.const_strs: dict[ir.Value, int] = {}
        # the operation at hand, and the values whose references it asked the release plan to take over
        self.position = Position(0, 0)
        self.asked: set[ir.Value] = set()
        # what a return reads is all a slot can hold by then: everything else was released where it died
        self.exit_slots: set[str] = set()
        self.bundle_items: dict[ir.Value, list[Emitted]] = {}
        self.tail_calls: set[ir.Value] = set()
        self.line = info.node.line if info.node is not None else 0

    # ---- output ----

    def emit(self, line: str) -> None:
        self.lines.append("    " + line)

    def label(self, name: str) -> None:
        self.lines.append(f"{name}:;")

    def new_label(self, hint: str, value: Optional[ir.Value] = None, persistent: bool = False) -> str:
        # declared where set when only its own statement uses it (sharing scratch storage in a coroutine frame),
        # else at the top, since blocks aren't laid out in dominance order
        self.label_ids += 1
        name = f"L{self.label_ids}_{hint}"
        local = not persistent and (value is None or self.value_local(value))
        reference = self.c_locals.temporary(name) if self.resumable and local else self.c_locals.reference(name)
        self.local_names[reference] = local
        return reference

    def block_local(self, value: ir.Value) -> bool:
        if value not in self.definitions:
            return False
        block = self.definitions[value].position.block
        return all(b == block for b, _ in self.uses.storage.get(value, []))

    def value_local(self, value: ir.Value) -> bool:
        if value not in self.definitions:
            return False
        block, position = self.definitions[value].position
        uses = self.uses.storage.get(value, ())
        if any(b != block for b, _ in uses):
            return False
        segment = self.segments[block]
        return not self.resumable or all(segment[p] == segment[position] for _, p in uses)

    @property
    def owned(self) -> str:
        return self.owned_name("r")

    def owned_name(self, name: str) -> str:
        """What the frame owns by this name: a field of its unwind record when it keeps one."""
        return f"H.{name}" if self.unwinding else self.c_locals.reference(name)

    def declare(self, type: CType, name: str, value: Optional[str] = None) -> None:
        if self.resumable:
            for line in self.c_locals.declare(type, name, value):
                self.emit(line)
            return
        if self.local_names.get(name, False):
            self.emit(f"{type.value} {name}" + (f" = {value};" if value is not None else ";"))
            return
        self.hoisted.append(f"{type.value} {name};")
        if value is not None:
            self.emit(f"{name} = {value};")

    def array(self, name: str, extent: str, values: Optional[tuple[str, ...]] = None) -> None:
        if self.resumable:
            for line in self.c_locals.array(name, extent, values):
                self.emit(line)
            return
        if self.local_names.get(name, False):
            self.emit(f"rt_value {name}[{extent}]" + (" = {" + ", ".join(values) + "};" if values is not None else ";"))
            return
        self.hoisted.append(f"rt_value {name}[{extent}];")
        for i, value in enumerate(values or ()):
            self.emit(f"{name}[{i}] = {value};")

    def slot(self) -> int:
        if self.free_slots:
            return self.free_slots.pop()
        self.nslots += 1
        return self.nslots - 1

    def slot_ref(self, slot: int) -> str:
        return f"{self.owned}[{slot}]"

    @staticmethod
    def cart_number(bits: int) -> str:
        if bits & 0xFFFF == 0 and -32768 <= bits >> 16 < 32768:
            return f"RT_INT({bits >> 16})"
        return f"RT_NUM_BITS(0x{bits & 0xFFFFFFFF:08x})"

    # ---- analysis ----

    def analyze(self) -> None:
        self.flow = self.cart.analyses.body(self.info.index, self.body)
        self.blocks = {block.index: block for block in self.function.blocks}
        self.walks = walk_steps(self.function, self.flow, self.cart.borrowed_loops)
        self.definitions = definitions(self.function)
        # the statement each operation belongs to, counted from its block's start; its end shares the last one
        self.segments: dict[int, list[int]] = {}
        for block in self.function.blocks:
            segment, marks = 0, []
            for op in block.operations:
                if isinstance(op, ir.Line):
                    segment += 1
                marks.append(segment)
            self.segments[block.index] = marks + [segment]
        self.idioms = idioms(self.function, self.flow, self.info, self.definitions, self.walks.keys(),
                             self.cart.unread_globals)
        self.uses: Uses = value_uses(self.function, self.idioms, self.walks.keys())
        self.bundles = result_bundles(self.function, self.uses)
        self.locals = bindings(self.function, self.flow, self.info, self.definitions, self.idioms, self.walks.keys(),
                               self.info.index in self.cart.coroutine_bodies, self.resumable)
        self.owners = ownerships(self.function, self.flow, self.cart.flow, self.definitions, self.locals.kinds.keys(),
                                 Lifetimes(self.cart.captured_functions, self.cart.framed, self.cart.pinned))
        self.resumable_tails = resumable_tail_calls(self.function, self.uses, self.flow, self.cart.resumable) \
            if self.resumable else frozenset()
        self.call_plans = call_plans(self.function, self.flow, self.bundles, self.idioms, self.resumable_tails,
                                     self.cart.dispatches[self.info.index], self.cart.direct.keys(),
                                     self.native_entry is not None)
        self.borrows = borrows(self.function, self.info, self.flow, self.definitions, self.uses, self.bundles,
                               self.locals, self.idioms, self.call_plans,
                               CartEffects(self.cart.operation_effects[self.function.index],
                                           self.cart.effects.scans[self.function.index].callees.keys(),
                                           self.cart.table_writes, self.cart.read_sites,
                                           self.cart.dispatches[self.info.index],
                                           self.cart.type_summaries.globals.keys(), self.cart.is_builtin))
        self.iterator_plans = iterator_plans(self.function, self.flow, self.walks, self.cart.borrowed_loops, self.locals,
                                             self.definitions, self.cart.elements_of)
        self.reprs = representations(self.function, self.info, self.flow, self.definitions, self.uses, self.bundles,
                                     self.locals, self.owners, self.borrows, self.idioms, self.walks,
                                     self.iterator_plans, self.call_plans,
                                     CartReads(self.cart.fields, self.cart.tables, self.cart.elements_of,
                                               self.cart.type_summaries.globals.keys(), self.cart.is_builtin,
                                               self.cart.dispatches[self.info.index],
                                               Routing(self.flow, self.definitions, self.cart.direct.keys(),
                                                       self.cart.native_functions)))
        self.checked = checked_kinds(self.function, self.flow, self.reprs, self.cart.kind_checks)
        self.holders = reference_holders(self.function, self.info, self.definitions, self.bundles, self.locals,
                                         self.borrows, self.reprs)
        self.live = liveness(self.function, self.info, self.uses, self.locals, self.idioms)
        self.writes = CartWrites(self.cart.fields, self.cart.tables, self.cart.array_kind,
                                 self.cart.type_summaries.globals, self.cart.lendable)
        self.releases = release_plan(self.function, self.info, self.flow, self.definitions, self.uses, self.locals,
                                     self.owners, self.reprs, self.holders, self.idioms, self.live, self.writes,
                                     FunctionWrites(self.native_entry.result if self.native_entry is not None else None,
                                                    self.closes_over))

    def closes_over(self, function: int) -> bool:
        """Whether a closure of the function is made with what it captures: one that runs and has upvalues."""
        return function not in self.cart.unreached and bool(self.res_function(function).upvalues)

    def is_local_binding(self, binding: Binding | ir.Cell) -> TypeGuard[LocalRef | ir.Cell]:
        return is_local(binding, self.info)

    # ---- reading values ----

    def value_c(self, value: Member) -> str:
        return self.value_of(self.emitted(value))

    def emitted(self, value: Member) -> Emitted:
        if isinstance(value, ir.Value):
            return self.values[value]
        return constant_emitted(value.value, self.cart.const_str)

    def type_of(self, value: Member) -> int:
        return self.flow.get(value) if isinstance(value, ir.Value) else constant_type(value.value)

    def constant_of(self, value: Member) -> Optional[ir.ConstantValue]:
        return self.flow.constants.get(value) if isinstance(value, ir.Value) else value.value

    def is_constant(self, value: Member) -> bool:
        return not isinstance(value, ir.Value) or value in self.flow.constants

    def repr_of(self, value: Member) -> Repr:
        """How a value is held, as representation.py planned it."""
        if isinstance(value, ir.Value):
            return self.reprs.values[value].repr
        return constant_repr(value.value)

    def number_c(self, value: Member) -> str:
        e = self.emitted(value)
        if self.repr_of(value) == Repr.NUMBER:
            return e.c
        constant = self.constant_of(value)
        # text spelling a number, read once here rather than each time the code runs
        if type(constant) is bytes and reads_as_number(constant):
            return f"((int32_t)0x{self.cart.evaluator.number(constant, 0) & 0xFFFFFFFF:08x})"
        t = self.type_of(value)
        if only(t, NUM):
            return f"{e.c}.num.bits"
        if t != NONE and not t & STR:
            return f"rt_arith_num({self.value_c(value)}).bits"
        return f"rt_tonumber_arith({self.value_c(value)}).bits"

    def condition_c(self, value: ir.Value) -> str:
        e, repr = self.values[value], self.reprs.values[value].repr
        if repr == Repr.BOOLEAN:
            return e.c
        t = self.flow.get(value)
        if repr == Repr.NUMBER or t != NONE and not t & FALSY:
            return "true"
        if t != NONE and not t & ~FALSY:
            return "false"
        v = self.value_c(value)
        if t == NONE:
            return f"rt_truthy({v})"
        if only(t, NIL | BOOL):
            # nil's payload is zero wherever it's made, so the boolean's bit alone tells
            return f"({v}.b != 0)"
        if not t & FALSE:
            return f"({v}.tag != RT_NIL)"
        if not t & NIL:
            return f"({v}.tag != RT_BOOL)" if not t & TRUE else f"({v}.tag != RT_BOOL || {v}.b)"
        return f"rt_truthy({v})"

    def is_num(self, value: Member) -> bool:
        if isinstance(value, ir.Value):
            return self.reprs.is_numeric(value)
        return only(constant_type(value.value), NUM)

    # ---- defining values ----

    def define(self, value: ir.Value, operand: CReference | CExpression) -> None:
        c = operand.code
        repr = self.reprs.values[value].repr
        if self.reprs.values[value].owned:
            slot = self.slot()
            self.fill_copy(self.slot_ref(slot), c, self.owners.values[value])
            self.values[value] = Emitted(repr, self.slot_ref(slot), owned=slot)
            return
        snapshot = value in self.borrows.snapshots
        if snapshot or isinstance(operand, CExpression):
            type = {Repr.NUMBER: CType.NUMBER, Repr.BOOLEAN: CType.BOOLEAN,
                    Repr.SCALAR: CType.VALUE, Repr.VALUE: CType.VALUE}[repr]
            name = self.new_label("h" if snapshot else "v", value)
            self.declare(type, name, c)
            c = name
        self.values[value] = Emitted(repr, c)

    def expect_empty(self, target: str) -> None:
        if self.cart.kind_checks == KindChecks.CHECKED:
            self.emit(f"rt_check_empty({target}, {self.where()});")

    def fill(self, target: str, owned: str) -> None:
        """Moves an owned reference into a slot that holds nothing: each slot is released where what it held dies,
        so a fresh one, or a local's that nothing live is in, has no old value to release."""
        self.expect_empty(target)
        self.emit(f"{target} = {owned};")

    def fill_copy(self, target: str, borrowed: str, ownership: Ownership) -> None:
        self.expect_empty(target)
        if ownership in (Ownership.SCALAR, Ownership.IMMORTAL_REFERENCE):
            self.emit(f"{target} = {borrowed};")
            return
        helper = "rt_init_ref" if ownership == Ownership.COUNTED_REFERENCE else "rt_init"
        self.emit(f"{helper}(&{target}, {borrowed});")

    def define_owned(self, value: ir.Value, call: str) -> None:
        if self.reprs.values[value].repr == Repr.SCALAR:
            name = self.new_label("v", value)
            self.declare(CType.VALUE, name, call)
            self.values[value] = Emitted(Repr.SCALAR, name)
            return
        slot = self.slot()
        self.fill(self.slot_ref(slot), call)
        self.values[value] = Emitted(Repr.VALUE, self.slot_ref(slot), owned=slot)

    def result_slot(self, value: ir.Value) -> str:
        if self.reprs.values[value].repr == Repr.SCALAR:
            name = self.new_label("v", value)
            self.declare(CType.VALUE, name, "RT_NIL_V")
            self.values[value] = Emitted(Repr.SCALAR, name)
            return name
        slot = self.slot()
        self.values[value] = Emitted(Repr.VALUE, self.slot_ref(slot), owned=slot)
        return self.slot_ref(slot)

    def define_number(self, value: ir.Value, c: str) -> None:
        name = self.new_label("n", value)
        self.declare(CType.NUMBER, name, c)
        self.values[value] = Emitted(Repr.NUMBER, name)

    def define_boolean(self, value: ir.Value, c: str) -> None:
        name = self.new_label("c", value)
        self.declare(CType.BOOLEAN, name, c)
        self.values[value] = Emitted(Repr.BOOLEAN, name)

    # ---- releasing ----

    def iterator_slots(self, value: ir.Value) -> list[int]:
        state = self.iterators.get(value)
        if state is None:
            return []
        if isinstance(state, CalledLoop):
            return [state.triple, state.triple + 1, state.triple + 2]
        return [state.table] + ([state.last] if state.last is not None else [])

    def release_value(self, value: ir.Value) -> None:
        if value in self.bundle_items:
            self.release_bundle(value)
            return
        for slot in self.iterator_slots(value):
            self.emit(f"rt_release(&{self.slot_ref(slot)});")
        e = self.values.get(value)
        if e is None or e.owned is None:
            return
        self.emit(self.release_c(self.slot_ref(e.owned), self.owners.values[value]))
        # a slot another pass through a loop writes again stays this value's, and one still live on another path
        # through the function can't be handed out again here
        if e.owned not in self.permanent and self.block_local(value):
            self.free_slots.append(e.owned)
            e.owned = None

    def take(self, value: ir.Value) -> Optional["Taken"]:
        """The reference the operation at hand can take over rather than copy, as nothing reads where it is held
        after it: an owned slot the value is in, or the slot of the local it was read from."""
        takes = self.releases.taken(self.position)
        assert value in takes, "a reference taken over where the release plan has the operation take it"
        self.asked.add(value)
        holder = takes[value]
        if holder is None:
            return None
        return Taken(self.holder_c(holder), holder)

    def holder_c(self, holder: Live) -> str:
        if not isinstance(holder, ir.Value):
            return self.bindings[holder][1]
        e = self.values[holder]
        assert e.owned is not None, "a value whose reference is held in its slot until it dies"
        return e.c

    def give_up(self, taken: "Taken") -> None:
        """Empties where a reference the operation took over was held, which then has nothing to release."""
        self.emit(f"{taken.c} = RT_NIL_V;")
        if not isinstance(taken.item, ir.Value):
            return
        e = self.values[taken.item]
        assert e.owned is not None, "a value's reference is taken from the slot it owns"
        # a slot another pass through a loop writes again stays this value's, and one still live on another path
        # through the function can't be handed out again here
        if e.owned not in self.permanent and self.block_local(taken.item):
            self.free_slots.append(e.owned)
            e.owned = None

    def release_c(self, target: str, ownership: Ownership) -> str:
        if ownership in (Ownership.SCALAR, Ownership.IMMORTAL_REFERENCE):
            return f"{target} = RT_NIL_V;"
        if ownership == Ownership.COUNTED_REFERENCE:
            return f"rt_release_ref(&{target});"
        return f"rt_release(&{target});"

    def release_binding(self, binding: Live) -> None:
        bound = self.bindings.get(binding)
        if bound is None:
            return
        kind, name = bound
        if kind == BindingKind.SLOT:
            self.emit(self.release_c(name, self.owners.of_binding(binding)))
        elif kind == BindingKind.BOX:
            self.emit(f"if ({name}) {{ rt_box_decref({name}); {name} = NULL; }}")
        elif kind == BindingKind.BUILDER:
            self.emit(f"rt_builder_clear(&{name});")

    def release_value_on_edge(self, value: ir.Value) -> None:
        for slot in self.iterator_slots(value):
            self.emit(f"rt_release(&{self.slot_ref(slot)});")
        for item in self.bundle_items.get(value, []):
            if item.owned is not None:
                self.emit(f"rt_release(&{self.slot_ref(item.owned)});")
        e = self.values.get(value)
        if e is not None and e.owned is not None:
            self.emit(self.release_c(self.slot_ref(e.owned), self.owners.values[value]))

    def where(self) -> str:
        return self.cart.c_string(f"{self.cart.source_name}:{self.line} in {self.c_name}".encode())

    def new_box(self) -> str:
        box = self.owned_name(f"b{len(self.boxes)}")
        self.boxes.append(box)
        return box

    def binding_c(self, binding: Binding | ir.Cell) -> tuple[BindingKind, str]:
        if binding in self.bindings:
            return self.bindings[binding]
        kind = self.locals.kind(binding) or BindingKind.SLOT
        color = self.locals.colors.get(binding.var) if isinstance(binding, LocalRef) else None
        if color and self.c_locals.reference(color) in self.parameter_names:
            # sharing a parameter's field: the parameter's value is already there, and the local is stored before
            # it is ever read
            self.bindings[binding] = (kind, self.c_locals.reference(color))
            return self.bindings[binding]
        if kind == BindingKind.NUM:
            name = self.c_locals.reference(color) if color else self.new_label("n", persistent=True)
            self.declare(CType.NUMBER, name, "0")
        elif kind == BindingKind.SCALAR:
            name = self.c_locals.reference(color) if color else self.new_label("s", persistent=True)
            self.declare(CType.VALUE, name, "RT_NIL_V")
        elif kind == BindingKind.BOX:
            name = self.new_box()
        elif kind == BindingKind.BUILDER:
            name = self.owned_name(f"sb{len(self.builders)}")
            self.builders.append(name)
        elif kind == BindingKind.ELEMENT:
            name = ""
        else:
            slot = self.slot()
            self.permanent.add(slot)
            name = self.slot_ref(slot)
        self.bindings[binding] = (kind, name)
        return kind, name

    def held_slots(self, items: set[Live]) -> set[str]:
        """The slots what these items are can be in."""
        slots: set[str] = set()
        for item in items:
            if not isinstance(item, ir.Value):
                bound = self.bindings.get(item)
                if bound is not None and bound[0] == BindingKind.SLOT:
                    slots.add(bound[1])
                continue
            slots |= {self.slot_ref(slot) for slot in self.iterator_slots(item)}
            slots |= {self.slot_ref(e.owned) for e in self.bundle_items.get(item, []) if e.owned is not None}
            e = self.values.get(item)
            if e is not None and e.owned is not None:
                slots.add(self.slot_ref(e.owned))
        return slots

    def release_set(self, items: Iterable[Live]) -> None:
        for item in items:
            if isinstance(item, ir.Value):
                self.release_value(item)
            else:
                self.release_binding(item)

    def guard(self, owner: ir.Value) -> Guard:
        types = self.flow.get(owner)
        return Guard.NONE if only(types, TAB) else Guard.ERROR if only(types, TAB | NIL) else Guard.LOOKUP

    def named_read(self, owner: ir.Value, name: ir.ConstantValue) -> Optional[CRead]:
        """The C of a read by a constant string key, when its tables are all known and have layouts."""
        shapes = self.flow.shape(owner)
        if not isinstance(name, bytes) or shapes.unknown or not self.flow.get(owner) & TAB:
            return None
        planned = access.read(shapes.sites, name, self.cart.tables)
        if planned is None:
            return None
        return self.cart.fields.read(self.value_c(owner), planned, self.guard(owner))

    def res_function(self, function: int) -> FunctionInfo:
        return self.cart.function_infos[function]

    def storage_target(self, target: ir.StorageTarget) -> Optional[str]:
        match target:
            case ir.HeapStorage():
                return None
            case ir.CallerStorage():
                assert target == self.function.result_storage
                return self.result_storage
            case ir.FrameStorage():
                assert target in self.function.frame_storage
                if self.frame_base is None:
                    self.frame_base = self.new_label("frame")
                below = self.function.frame_storage[:self.function.frame_storage.index(target)]
                self.local_tables.add(target)
                return f"(rt_table_storage*)({self.frame_base} + {storage_bytes(below)})"
            case ir.ArenaStorage(fields):
                self.takes_arena = True
                return f"(rt_table_storage*)rt_arena_take(&ARENA, RT_STORAGE_BYTES({fields}))"
        raise AssertionError(target)

    def held_by(self, binding: Binding | ir.Cell) -> str:
        """What a variable holding a table holds, read where no load of it is."""
        if self.is_local_binding(binding):
            kind, name = self.binding_c(binding)
            match kind:
                case BindingKind.SLOT | BindingKind.PARAM:
                    return name
                case BindingKind.BOX:
                    return f"{name}->v"
                case BindingKind.ELEMENT:
                    return self.value_of(self.values[self.element_values[binding]])
            raise AssertionError(f"a table held by a {kind} local")
        match binding:
            case UpvalueRef(var, index):
                return f"self->up[{index}].box->v" if var.boxed else f"self->up[{index}].v"
            case GlobalRef(name):
                return f"G[{self.cart.global_index(name)}]"
        raise AssertionError(f"unhandled binding {binding!r}")

    # ---- results of calls and varargs ----

    def items(self, bundle: ir.Value) -> list[Emitted]:
        if bundle not in self.bundles:
            # a builtin lowered to its own operation gives exactly its one value
            return [self.values[bundle]]
        if isinstance(self.definitions.operation(bundle), ir.Variadic):
            count = self.flow.count(bundle).value
            assert count is not None, "varargs of unknown count are read through their expansion"
            return [self.vararg(index) for index in range(count)]
        return self.bundle_items.setdefault(bundle, [])

    def varargs(self) -> tuple[str, str]:
        """The varargs as an array and its length."""
        if self.positional_entry:
            return "varargs", "nvarargs"
        if self.kept_varargs is not None:
            return self.kept_varargs
        return arguments_from(len(self.info.params))

    def vararg(self, index: int) -> Emitted:
        if self.positional_entry or self.kept_varargs is not None:
            values, count = self.varargs()
            return Emitted(Repr.VALUE, f"({count} > {index} ? {values}[{index}] : RT_NIL_V)")
        return Emitted(Repr.VALUE, argument_or_nil(len(self.info.params) + index))

    def release_bundle(self, bundle: ir.Value) -> None:
        local = self.block_local(bundle)
        for item in self.bundle_items.get(bundle, []):
            if item.owned is not None:
                self.emit(f"rt_release(&{self.slot_ref(item.owned)});")
                if local:
                    self.free_slots.append(item.owned)
                    item.owned = None

    def value_of(self, item: Emitted) -> str:
        if item.repr == Repr.NUMBER:
            return f"RT_NUM_BITS({item.c})"
        if item.repr == Repr.BOOLEAN:
            return f"RT_BOOL_V({item.c})"
        return item.c

    def item_number(self, item: Emitted) -> str:
        return item.c if item.repr == Repr.NUMBER else f"{self.value_of(item)}.num.bits"
