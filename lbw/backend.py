# Values are borrowed where they were read and only held in owned slots when something before a later use could
# free them; slots and locals are released as soon as liveness says nothing reads them again, and the epilogue
# releases whatever is still held, so an error or any other exit leaks nothing.
from collections import Counter
from dataclasses import dataclass
from enum import Enum, auto
from typing import TYPE_CHECKING, Callable, Iterable, Iterator, Mapping, Optional, Sequence, TypeGuard

from . import ast, ir
from .c import Declaration as CDeclaration, KindChecks, Locals as CLocals, Type as CType, argument_or_nil, arguments_from, \
    closure_signature, kinds, render_scratch
from .lattice import ANY, BOOL, FALSE, FALSY, FUN, NIL, NONE, NUM, SCALAR, STR, TAB, TRUE, Body, constant_type, only, \
    operator_metamethods
from .liveness import color_locals, solve
from .resolve import Binding, BindingKey, FunctionInfo, GlobalRef, LocalRef, UpvalueRef, Var, binding_order
from .builtin_facts import NUMERIC, rnd_picks
from .results import ResultCount
from .frame_tables import whole_call
from .ownership import Lifetime, Ownership, classify, lifetime_of
from .fix32 import reads_as_number
from .flow_facts import operation_key
from .presize import Growth
from .table_writes import METATABLE_KEYS, Keys, OperationEffect
from .calls import Invocation, known_passed, passed
from .controlflow import specialised
from .construction import first_metatables
from .valueflow import kind as value_kind
from .slots import Bound, Counting, Handle, Holds, Kept, Layout, Placement, Repr as SlotRepr, SlotKind, joined, written_as
from . import access
from .fieldcode import CRead, ElementKey, Form, Guard, Reach
from .tabledata import Dictionary, Item, Positional, Run, Shaped, StringConstant, TableData, TableRef, encode

if TYPE_CHECKING:
    from .codegen import CartGen, Dispatch, NativeEntry, ReturnKind


class Repr(Enum):
    NUMBER = auto()     # int32_t fixed-point bits
    BOOLEAN = auto()    # a C bool truth value
    SCALAR = auto()     # an rt_value that never holds a reference
    VALUE = auto()      # an rt_value that may hold one



# how many of a table's references its release bits cover (rt.c)
RELEASE_SLOTS = 32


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


class WalkStep(Enum):
    """How a pairs or ipairs loop that walks its table itself, rather than what __pairs or __ipairs gave, steps."""
    # each key and value counted, a pairs loop's key also kept to find its place again if the body moved it
    COUNTED = auto()
    # lent from the table, which the body can't write
    LENT = auto()


class Walked(Enum):
    """What an all() loop can walk, which picks its step."""
    # tables or nil: a step finds its place again where the body removed the element it gave last, unless lent
    TABLES = auto()
    # strings or nil: a step gives the next character, which nothing the body does can move
    STRINGS = auto()
    # either: the generic step tells them apart
    EITHER = auto()


@dataclass(frozen=True)
class AllLoop:
    """An all() loop: the slot of its own reference to the table, and its place in it."""
    table: int
    cursor: str
    walked: Walked
    borrowed: bool
    elements: Optional[Kept]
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


class Validity(Enum):
    ALWAYS = auto()     # held by the caller, the closure or the constant pool for the whole call
    BINDING = auto()    # read from a local's slot: valid until the local is stored to
    MUTABLE = auto()    # valid until any code that could free it runs


@dataclass(frozen=True)
class FieldSource:
    """Where a MUTABLE value was read: keys of the tables owner can be, or of those along their __index chains, which
    `sites` are all of; None when a read can find what no table holds, an __index function's result."""
    owner: ir.Value
    keys: "Keys"
    sites: Optional[frozenset[int]]


@dataclass(frozen=True)
class GlobalSource:
    binding: GlobalRef


class Disturbance(Enum):
    """Why an operation can free a value borrowed across it, so the value takes a reference of its own."""
    # it calls what the flow can't name, a function or a metamethod
    DYNAMIC = "dynamic callee"
    # the analyses can't place what it writes, or the value lives on past its block
    UNKNOWN = "analysis imprecision"
    # it may write the key the value was read by to a table the value can have been read from
    WRITE = "write to the same key of the same sites"
    # it may assign the global the value, or the table it was read from, was read from
    GLOBAL = "global write"
    # it stores to the local the table the value was read from was in
    BINDING = "store to the owner's local"


# reading these has no effect, so a value can stay as the expression itself; anything else runs once, where defined
# what a borrowed value was read from, whose change can free it: a binding or a bundle, or where a read of a field
# or a global found it
ValueSource = Binding | ir.Cell | FieldSource | GlobalSource | ir.Value
# what liveness follows: values, and the bindings a frame holds references in
Live = ir.Value | Binding | ir.Cell
# what a block runs: its operations, then its end
Node = ir.Operation[ir.Lowered] | ir.Terminator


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
    validity: Validity = Validity.ALWAYS
    source: Optional[ValueSource] = None  # the binding a BINDING value was read from, where a MUTABLE one was
    pinned: bool = False                 # a cart constant: no reference to count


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


@dataclass(frozen=True)
class DataRun:
    """Folded tables built once (ir.Construction.DATA), one after another, built from the cart's data where the first
    of them is."""
    # each after the tables it holds
    tables: tuple[ir.FoldedAllocate[ir.Lowered], ...]
    # the tables they hold that the run doesn't make: tables built before it
    inputs: tuple[ir.Value, ...]


@dataclass
class Bundle:
    picks: int = 0                      # how many leading results are picked
    consumer: Optional[Node] = None     # the operation taking every result as its trailing arguments
    fixed: int = 0                      # how many values that consumer puts before them


def _present(values: Sequence[Optional[Member]]) -> list[Member]:
    present = [value for value in values if value is not None]
    assert len(present) == len(values), "a constructor's value missing where it is built"
    return present


def _built_from_data(op: ir.Operation[ir.Lowered]) -> TypeGuard[ir.FoldedAllocate[ir.Lowered]]:
    return isinstance(op, ir.FoldedAllocate) and op.construction == ir.Construction.DATA


def constant_emitted(value: ir.ConstantValue, const_str: Callable[[bytes], int]) -> Emitted:
    if value is None:
        return Emitted(Repr.SCALAR, "RT_NIL_V")
    if isinstance(value, bool):
        return Emitted(Repr.SCALAR, "RT_TRUE_V" if value else "RT_FALSE_V")
    if isinstance(value, int):
        return Emitted(Repr.NUMBER, f"((int32_t)0x{value & 0xFFFFFFFF:08x})")
    return Emitted(Repr.VALUE, f"RT_CONST_STR({const_str(value)})", pinned=True)


# operations that do nothing but give a value, so none is written for a value nothing uses
UNUSED_SKIPPED = (ir.Load, ir.Pick, ir.Alias, ir.Closure, ir.Constant)
ARITH_C = {"+": "add", "-": "sub", "*": "mul", "/": "div", "\\": "idiv", "%": "mod", "^": "pow"}
BITWISE_FIX32 = {"&": "band", "|": "bor", "^^": "bxor", "<<": "shl", ">>": "shr", ">>>": "lshr", "<<>": "rotl", ">><": "rotr"}
DIVISION_FIX32 = {"/": "div", "\\": "fdiv", "%": "mod"}
COMPARE = {"<", "<=", ">", ">=", "==", "!="}
# from this many constant values a constructor copies them from data: below it, storing each takes less code than
# the copy's call and the data together
CONSTANT_DATA_LEAST = 4


class FunctionEmitter:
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
        self.bindings: dict[Live, tuple[str, str]] = {}     # binding -> (kind, C name)
        self.binding_slot: dict[Live, int] = {}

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
        block = self.definitions[value][0]
        return all(b == block for b, _ in self.storage_uses.get(value, []))

    def value_local(self, value: ir.Value) -> bool:
        if value not in self.definitions:
            return False
        block, position, _ = self.definitions[value]
        uses = self.storage_uses.get(value, ())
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
        self.walks = self.find_walks()
        self.order = [block.index for block in self.function.blocks]
        self.definitions: dict[ir.Value, tuple[int, int, ir.Operation[ir.Lowered]]] = {}
        for block in self.function.blocks:
            for i, op in enumerate(block.operations):
                for value in ir.results(op):
                    self.definitions[value] = (block.index, i, op)
        self.ownership: dict[ir.Value, Ownership] = {}
        flow = self.cart.flow
        for value in self.definitions:
            types = self.flow.get(value)
            candidates = frozenset(v for v in flow.value(self.function.index, value) if value_kind(v) & types)
            lifetime = lifetime_of(candidates, self.cart.captured_functions, self.cart.framed, self.cart.pinned)
            self.ownership[value] = classify(types, lifetime)
        # the statement each operation belongs to, counted from its block's start; its end shares the last one
        self.segments: dict[int, list[int]] = {}
        for block in self.function.blocks:
            segment, marks = 0, []
            for op in block.operations:
                if isinstance(op, ir.Line):
                    segment += 1
                marks.append(segment)
            self.segments[block.index] = marks + [segment]
        self.constructors = self.find_constructors()
        # operations whose work another one does, which write no code of their own
        self.folded: set[int] = set()
        self.joined_numbers: dict[int, tuple[ir.Value, ...]] = {}
        for block in self.function.blocks:
            for op in block.operations:
                if isinstance(op, ir.Store) and isinstance(op.binding, GlobalRef) \
                        and op.binding.name in self.cart.unread_globals:
                    assert isinstance(self.definitions[op.value][2], ir.Closure), "an unread global is only defined"
                    # a definition nothing reads: its closure then has no use either, so neither is made
                    self.folded.add(id(op))
        self.find_data_runs()
        self.find_appends()
        self.find_joined_numbers()
        self.uses = self.find_uses()
        self.storage_uses: dict[ir.Value, set[tuple[int, int]]] = self.find_storage_uses()
        self.bundles = self.find_bundles()
        self.borrows = self.find_borrows()
        # generic for loops call their iterator at their own statement: those calls are loop steps too
        self.loop_steps = {op.source.expression for block in self.function.blocks for op in block.operations
                           if isinstance(op, ir.Call) and isinstance(op.target, (ir.Indirect, ir.Builtin))
                           and self.is_loop_step(op)}
        self.binding_kinds()
        self.colors: dict[Var, str] = {}
        if self.resumable:
            # in a coroutine frame, locals whose lives never overlap share a field
            for kind, prefix in (("num", "n"), ("scalar", "s")):
                variables = frozenset(b.var for b, k in self.kinds.items() if k == kind and isinstance(b, LocalRef))
                for var, color in color_locals(self.function, variables).items():
                    self.colors[var] = f"{prefix}{color}"
        self.uses_at = self.block_uses()
        self.liveness()

    def find_constructors(self) -> dict[int, tuple[ir.Value, int]]:
        found = {}
        self.constructor_ends: dict[ir.Value, tuple[int, int]] = {}
        # a field value with and/or adds blocks, so a constructor's stores can span them
        pending: dict[ir.Value, int] = {}
        for block in self.function.blocks:
            for i, op in enumerate(block.operations):
                if isinstance(op, ir.Allocate) and not isinstance(op, ir.FoldedAllocate) and (op.keys or op.positional):
                    pending[op.result] = len(op.keys) or op.fields
                elif isinstance(op, ir.StoreIndex) and op.slot is not None:
                    found[id(op)] = (op.owner, op.slot)
                    if op.slot == pending[op.owner] - 1:
                        del pending[op.owner]
                        self.constructor_ends[op.owner] = (block.index, i)
        assert not pending, "a constructor's stores never finish"
        return found

    def operation_inputs(self, op: ir.Operation[ir.Lowered]) -> list[ir.Value]:
        if id(op) in self.folded:
            return []
        if id(op) in self.data_runs:
            return list(self.data_runs[id(op)].inputs)
        match op:
            case ir.FoldedAllocate(held=held):
                return list(held)
            case ir.Load() | ir.Constant() | ir.Variadic() | ir.Line() | ir.Allocate():
                return []
            case ir.Store(_, value):
                if id(op) in self.appends:
                    return [self.chr_bytes.get(part, part) for part in self.appends[id(op)]]
                return [value]
            case ir.LoadIndex(_, owner, key, _):
                return [owner, key]
            case ir.StoreIndex(owner, key, value, _):
                if id(op) in self.constructors:
                    return [key, value]
                return [owner, key, value]
            case ir.Compute(_, _, operands):
                return list(operands)
            case ir.ReadMemory(_, address, _):
                return [address]
            case ir.Phi():
                return []
            case ir.Alias(_, value):
                return [value]
            case ir.Append(owner, value, position, arguments):
                inputs = [owner, value] + ([position] if position is not None else [])
                return inputs + [v for v in (arguments.values() if arguments is not None else ()) if v not in inputs]
            case ir.AppendResults(owner, _, bundle):
                return [owner, bundle]
            case ir.Random(_, owner):
                return [owner]
            case ir.SetMetatable(_, owner, metatable):
                return [owner, metatable]
            case ir.Pick(_, bundle, _):
                return [bundle]
            case ir.Closure(_, captures, _):
                return [c.value for c in captures if isinstance(c, ir.CaptureValue)]
            case ir.Retain(values):
                return list(values)
            case ir.Call(_, target, arguments, _):
                if id(op) in self.joined_numbers:
                    return list(self.joined_numbers[id(op)])
                inputs = list(arguments.values())
                if isinstance(target, ir.Indirect):
                    inputs.insert(0, target.value)
                return inputs
            case ir.IteratorState(_, _, table, called):
                return [table] if called is None else [called, table]
            case ir.IteratorControl(_, _, state):
                return [state]
            case ir.IteratorNext(_, kind, state, control, _, _):
                # a loop over the table itself keeps its own place in it rather than reading the control value
                return [state] if kind == ir.IteratorKind.ALL or state in self.walks else [state, control]
            case ir.NumericState(_, start, stop, step):
                return [start, stop, step]
            case ir.NumericNext(state, _, _):
                return [state]
            case ir.CallsSelf(_, function):
                return [function]
        raise AssertionError(op)

    def end_inputs(self, end: ir.Terminator) -> list[ir.Value]:
        match end:
            case ir.Branch(value, _, _, _):
                return [value]
            case ir.Return(values, _):
                return list(values.values())
        return []

    def find_borrows(self) -> dict[Live, tuple[Live, ...]]:
        borrows: dict[Live, tuple[Live, ...]] = {}
        for block in self.function.blocks:
            for op in block.operations:
                match op:
                    case ir.Load(result, binding) if self.is_local_binding(binding):
                        borrows[result] = (binding,)
                    case ir.LoadIndex(result, owner, _, ir.IndexMode.LUA):
                        borrows[result] = (owner,)
                    case ir.Alias(result, value):
                        borrows[result] = (value,)
                    case ir.Pick(result, bundle, _):
                        borrows[result] = (bundle,)
                    case ir.IteratorNext(result, ir.IteratorKind.ALL, state, _, _, _):
                        borrows[result] = (state,)
                    case ir.IteratorNext(result, _, state, _, _, _) if state in self.walks:
                        borrows[result] = (state,)
        return borrows

    def find_walks(self) -> dict[ir.Value, WalkStep]:
        """The pairs and ipairs loops that walk their table themselves, by state: every one no __pairs or __ipairs
        can take over."""
        states = {op.result for block in self.function.blocks for op in block.operations
                  if isinstance(op, ir.IteratorState) and op.kind.visit in (ir.Visit.ENTRIES, ir.Visit.SEQUENCE)
                  and not self.flow.operation_facts[operation_key(op)].custom_iteration}
        return {op.state: WalkStep.LENT if op.loop in self.cart.borrowed_loops else WalkStep.COUNTED
                for block in self.function.blocks for op in block.operations
                if isinstance(op, ir.IteratorNext) and op.state in states}

    def binding_kinds(self) -> None:
        self.kinds: dict[Live, str] = {}
        stored: dict[LocalRef | ir.Cell, list[ir.Store[ir.Lowered]]] = {}
        for block in self.function.blocks + self.function.unreachable:
            for op in block.operations:
                if isinstance(op, ir.Store) and self.is_local_binding(op.binding):
                    stored.setdefault(op.binding, []).append(op)
        params = {binding.var: i for i, binding in enumerate(self.function.params)}
        for binding in set(stored) | set(self.function.params):
            if isinstance(binding, ir.Cell):
                self.kinds[binding] = "slot"
                continue
            var = binding.var
            t = self.flow.var_types.get(id(var), ANY)
            if var.boxed:
                self.kinds[binding] = "box"
            elif any(id(op) in self.appends for op in stored.get(binding, ())):
                self.kinds[binding] = "builder"
            elif t == NUM:
                self.kinds[binding] = "num"
            elif only(t, SCALAR):
                self.kinds[binding] = "scalar"
            elif var in params and not var.reassigned and self.info.index not in self.cart.coroutine_bodies:
                # a coroutine's arguments are held only by the coresume that starts it, and its frame outlives that
                self.kinds[binding] = "param"
            elif self.borrowed_element(binding, stored.get(binding, ())):
                self.kinds[binding] = "element"
            else:
                self.kinds[binding] = "slot"

    def borrowed_element(self, binding: LocalRef, stores: Sequence[ir.Store[ir.Lowered]]) -> bool:
        # a loop variable lends what the iterator gave until its next step overwrites it
        if binding.var.reassigned or len(stores) != 1:
            return False
        source = self.definitions_of(stores[0].value)
        if not isinstance(source, ir.Pick):
            return False
        step = self.definitions_of(source.bundle)
        if isinstance(step, ir.IteratorNext) or isinstance(step, ir.Call) and step.source.expression in self.loop_steps:
            self.borrows[binding] = (stores[0].value,)
            return True
        return False

    def is_loop_step(self, op: ir.Call[ir.Lowered]) -> bool:
        # the call a generic for makes reads its control variable from the loop's cell
        control = op.arguments.prefix[1] if len(op.arguments.prefix) == 2 else None
        source = self.definitions_of(control) if control is not None else None
        return isinstance(source, ir.Load) and isinstance(source.binding, ir.Cell)

    def definitions_of(self, value: ir.Value) -> Optional[ir.Operation[ir.Lowered]]:
        found = self.definitions.get(value)
        return found[2] if found is not None else None

    def allocation(self, table: ir.Value) -> ir.Allocate[ir.Lowered]:
        found = self.definitions_of(table)
        assert isinstance(found, ir.Allocate), "a table built here is an Allocate's"
        return found

    def find_bundles(self) -> dict[ir.Value, Bundle]:
        bundles: dict[ir.Value, Bundle] = {}
        self.pick_counts: dict[tuple[ir.Value, int], int] = {}
        for block in self.function.blocks:
            for op in block.operations:
                if isinstance(op, (ir.Call, ir.Variadic, ir.IteratorNext)):
                    bundles.setdefault(op.result, Bundle())
        for block in self.function.blocks:
            for node in (*block.operations, block.end):
                if isinstance(node, ir.Pick) and node.bundle in bundles and node.result in self.uses:
                    bundles[node.bundle].picks = max(bundles[node.bundle].picks, node.index + 1)
                    self.pick_counts[node.bundle, node.index] = self.pick_counts.get((node.bundle, node.index), 0) + 1
                for arguments in self.trailing_arguments(node):
                    if arguments.tail is not None and arguments.tail in bundles:
                        bundle = bundles[arguments.tail]
                        assert bundle.consumer is None, "results expanded twice"
                        bundle.consumer, bundle.fixed = node, len(arguments.prefix)
                if isinstance(node, ir.AppendResults):
                    bundle = bundles[node.bundle]
                    bundle.consumer, bundle.fixed = node, 0
        return bundles

    @staticmethod
    def trailing_arguments(op: Node) -> list[ir.Arguments]:
        match op:
            case ir.Call(_, _, arguments, _):
                return [arguments]
            case ir.Return(values, _):
                return [values]
            case ir.Append(_, _, _, arguments) if arguments is not None:
                return [arguments]
        return []

    def find_data_runs(self) -> None:
        """Each run of ir.Construction.DATA tables, by the id of its first FoldedAllocate, which builds them all: the
        others are folded into it."""
        self.data_runs: dict[int, DataRun] = {}
        for block in self.function.blocks:
            start = 0
            while start < len(block.operations):
                if not _built_from_data(block.operations[start]):
                    start += 1
                    continue
                end = start
                while end + 1 < len(block.operations) and _built_from_data(block.operations[end + 1]):
                    end += 1
                tables = [op for op in block.operations[start:end + 1] if isinstance(op, ir.FoldedAllocate)]
                made = {table.result for table in tables}
                inputs = list(dict.fromkeys(value for table in tables for value in table.held if value not in made))
                for value in inputs:
                    defined_in, defined_at, _ = self.definitions[value]
                    assert defined_in != block.index or defined_at < start, "a folded table holds what comes after it"
                self.data_runs[id(tables[0])] = DataRun(tuple(tables), tuple(inputs))
                self.folded |= {id(table) for table in tables[1:]}
                start = end + 1

    def find_appends(self) -> None:
        """`s = s .. parts` on a string local appends the parts to the local's bytes at the store, so building a string
        a piece at a time doesn't make a string of every prefix; a chr only such a part uses appends its byte."""
        self.appends: dict[int, tuple[ir.Value, ...]] = {}
        self.chr_bytes: dict[ir.Value, ir.Value] = {}
        counts: dict[ir.Value, int] = {}
        for block in self.function.blocks:
            used = [v for op in block.operations for v in self.operation_inputs(op)]
            used += [v for op in block.operations if isinstance(op, ir.Phi) for _, v in op.incoming]
            for value in used + self.end_inputs(block.end):
                counts[value] = counts.get(value, 0) + 1
        for block in self.function.blocks:
            for position, store in enumerate(block.operations):
                if not isinstance(store, ir.Store) or not self.builds_string(store.binding):
                    continue
                found = self.definitions.get(store.value)
                if found is None or counts.get(store.value) != 1:
                    continue
                at, joined, compute = found
                if at != block.index or not isinstance(compute, ir.Compute) or compute.operator != ir.Operator.CONCATENATE:
                    continue
                if self.flow.operation_facts[operation_key(compute)].invokes:
                    continue
                head = self.definitions.get(compute.inputs[0])
                if head is None or head[0] != block.index or counts.get(compute.inputs[0]) != 1:
                    continue
                if not isinstance(head[2], ir.Load) or head[2].binding != store.binding:
                    continue
                # the append happens at the store, so the local must hold what the head read until then
                between = block.operations[head[1] + 1:position]
                if any(isinstance(op, ir.Store) and op.binding == store.binding for op in between):
                    continue
                parts = self.append_parts(compute.inputs[1:], block.index, counts)
                self.appends[id(store)] = parts
                self.folded.add(id(compute))
                for part in parts:
                    self.find_chr_byte(part, counts)

    def find_joined_numbers(self) -> None:
        """tonum(a .. b) reads the number from the parts' bytes at the call, so the string they join into, which
        nothing else sees, is never made."""
        counts: dict[ir.Value, int] = {}
        for block in self.function.blocks:
            used = [v for op in block.operations for v in self.operation_inputs(op)]
            used += [v for op in block.operations if isinstance(op, ir.Phi) for _, v in op.incoming]
            for value in used + self.end_inputs(block.end):
                counts[value] = counts.get(value, 0) + 1
        for block in self.function.blocks:
            for position, call in enumerate(block.operations):
                if not isinstance(call, ir.Call) or call.target != ir.Builtin("tonum"):
                    continue
                if call.arguments.tail is not None or len(call.arguments.prefix) != 1:
                    continue
                joined = call.arguments.prefix[0]
                found = self.definitions.get(joined)
                if found is None or counts.get(joined) != 1:
                    continue
                at, index, compute = found
                if at != block.index or not isinstance(compute, ir.Compute) or compute.operator != ir.Operator.CONCATENATE:
                    continue
                if self.flow.operation_facts[operation_key(compute)].invokes:
                    continue
                # the parts are read at the call, so nothing between may change what they hold
                if not all(isinstance(op, (ir.Line, ir.Constant)) for op in block.operations[index + 1:position]):
                    continue
                self.joined_numbers[id(call)] = compute.inputs
                self.folded.add(id(compute))

    def append_parts(self, inputs: tuple[ir.Value, ...], block: int, counts: Mapping[ir.Value, int]) -> tuple[ir.Value, ...]:
        # `s ..= a .. b` is `s = s .. (a .. b)`: joining strings and numbers is associative, so the inner join's
        # parts are appended in its place
        parts = []
        for value in inputs:
            found = self.definitions.get(value)
            inner = found[2] if found is not None and found[0] == block else None
            if not isinstance(inner, ir.Compute) or inner.operator != ir.Operator.CONCATENATE or counts.get(value) != 1 \
                    or self.flow.operation_facts[operation_key(inner)].invokes:
                parts.append(value)
                continue
            self.folded.add(id(inner))
            parts += self.append_parts(inner.inputs, block, counts)
        return tuple(parts)

    def find_chr_byte(self, part: ir.Value, counts: Mapping[ir.Value, int]) -> None:
        pick = self.definitions_of(part)
        if not isinstance(pick, ir.Pick) or pick.index != 0 or counts.get(part) != 1:
            return
        call = self.definitions_of(pick.bundle)
        if not isinstance(call, ir.Call) or call.target != ir.Builtin("chr") or counts.get(pick.bundle) != 1:
            return
        # the code is either its one argument or the one result of a call in the tail
        if self.flow.argument_count(call.arguments) != ResultCount(1) or self.flow.arguments(call.arguments, 1) != [NUM]:
            return
        self.chr_bytes[part] = call.arguments.values()[0]
        self.folded |= {id(pick), id(call)}

    def builds_string(self, binding: Binding | ir.Cell) -> bool:
        if not self.is_local_binding(binding) or not isinstance(binding, LocalRef):
            return False
        if binding.var.boxed or binding in self.function.params:
            return False
        return self.flow.var_types.get(id(binding.var), ANY) == STR

    def find_uses(self) -> dict[ir.Value, list[tuple[int, int]]]:
        uses: dict[ir.Value, list[tuple[int, int]]] = {}
        for block in self.function.blocks:
            for i, op in enumerate(block.operations):
                where = (block.index, i)
                if id(op) in self.folded:
                    continue
                if isinstance(op, ir.StoreIndex) and id(op) in self.constructors:
                    where = self.constructor_ends[self.constructors[id(op)][0]]
                    # the table only exists once its last store builds it: a table nothing reads after that dies
                    # there, not at its Allocate
                    if where == (block.index, i):
                        uses.setdefault(op.owner, []).append(where)
                for value in self.operation_inputs(op):
                    uses.setdefault(value, []).append(where)
                if isinstance(op, ir.Phi):
                    for predecessor, value in op.incoming:
                        if predecessor in self.blocks:
                            uses.setdefault(value, []).append((predecessor, len(self.blocks[predecessor].operations)))
            for value in self.end_inputs(block.end):
                uses.setdefault(value, []).append((block.index, len(block.operations)))
        # a read whose result nothing uses writes no code, so what it reads isn't used there either: a statement's
        # call is picked from by picks nothing reads, which would keep its result alive past the call
        reads = [(block.index, i, op) for block in self.function.blocks for i, op in enumerate(block.operations)
                 if isinstance(op, UNUSED_SKIPPED) and id(op) not in self.folded]
        dropped: set[tuple[int, int]] = set()
        changed = True
        while changed:
            changed = False
            for b, i, op in reads:
                if op.result in uses or (b, i) in dropped:
                    continue
                dropped.add((b, i))
                for value in self.operation_inputs(op):
                    uses[value].remove((b, i))
                    if not uses[value]:
                        del uses[value]
                        changed = True
        return uses

    def find_storage_uses(self) -> dict[ir.Value, set[tuple[int, int]]]:
        aliases = {}
        for block in self.function.blocks:
            for op in block.operations:
                if isinstance(op, ir.Alias):
                    aliases[op.result] = op.value
                elif isinstance(op, ir.Pick):
                    aliases[op.result] = op.bundle
        uses = {value: set(positions) for value, positions in self.uses.items()}
        for value, positions in self.uses.items():
            seen = {value}
            while value in aliases:
                value = aliases[value]
                assert value not in seen, "cyclic storage aliases"
                seen.add(value)
                uses.setdefault(value, set()).update(positions)
        return uses

    def liveness(self) -> None:
        use_sets, def_sets = {}, {}
        for block in self.function.blocks:
            used, defined = set(), set()
            for i, op in enumerate(block.operations):
                for item in self.with_sources(self.uses_at[block.index][i] | self.binding_uses(op)):
                    if item not in defined:
                        used.add(item)
                defined |= set(ir.results(op)) | self.binding_definitions(op)
            end = self.with_sources(self.uses_at[block.index][len(block.operations)])
            used |= end - defined
            use_sets[block.index], def_sets[block.index] = used, defined
        # a phi's result is defined on entry to its block, so predecessors don't keep it alive
        self.live_in, self.live_out = solve([self.blocks[index] for index in self.order], use_sets, def_sets,
                                            lambda target, live: live - self.phi_results(target))

    def binding_uses(self, op: ir.Operation[ir.Lowered]) -> set[Live]:
        # a box is in use while anything reads it, writes through it or a closure captures it
        match op:
            case ir.Load(result, binding) if self.is_local_binding(binding) and result in self.uses:
                return {binding}
            case ir.Store(binding, _, False) if self.kinds.get(binding) == "box":
                return {binding}
            case ir.Store(binding, _, _) if id(op) in self.appends:
                return {binding}
            case ir.Closure(_, captures, _):
                return {c.binding for c in captures if isinstance(c, ir.CaptureCell) and self.is_local_binding(c.binding)}
        return set()

    def binding_definitions(self, op: ir.Operation[ir.Lowered]) -> set[Live]:
        if isinstance(op, ir.Store) and self.is_local_binding(op.binding) \
                and (op.fresh or self.kinds.get(op.binding) != "box"):
            return {op.binding}
        return set()

    def phi_results(self, index: int) -> set[Live]:
        return {op.result for op in self.blocks[index].operations if isinstance(op, ir.Phi)}

    def is_local_binding(self, binding: Binding | ir.Cell) -> TypeGuard[LocalRef | ir.Cell]:
        return isinstance(binding, ir.Cell) or isinstance(binding, LocalRef) and binding.var.func is self.info

    # ---- what operations can do to borrowed values ----

    def effect(self, op: ir.Operation[ir.Lowered]) -> OperationEffect:
        return self.cart.operation_effects[self.function.index][operation_key(op)]

    def invokes(self, op: Node) -> TypeGuard[Invocation[ir.Lowered]]:
        """Whether op is a call, or an operator that may run a metamethod, which effects.py follows as one."""
        return isinstance(op, ir.Call) or isinstance(op, ir.Compute) \
            and op.result in self.cart.effects.scans[self.function.index].callees

    def runs_code(self, op: ir.Operation[ir.Lowered]) -> bool:
        # running cart code can reassign globals and boxes or free any table
        if self.invokes(op):
            return not self.effect(op).effects.preserves_values
        return self.flow.operation_facts[operation_key(op)].invokes

    def frees(self, op: ir.Operation[ir.Lowered]) -> bool:
        if self.runs_code(op):
            return True
        match op:
            case ir.StoreIndex() | ir.Append() | ir.AppendResults() | ir.SetMetatable():
                return id(op) not in self.constructors
            case ir.Store(binding, _):
                # storing over a local's reference can free the table it held, and everything read from it
                return self.kinds.get(binding, "slot") not in ("num", "scalar")
        return False

    def needs_snapshot(self, value: ir.Value, validity: Validity, source: Optional[ValueSource]) -> bool:
        return self.snapshot_reason(value, validity, source) is not None

    def snapshot_reason(self, value: ir.Value, validity: Validity,
                        source: Optional[ValueSource]) -> Optional[Disturbance]:
        """Why a load must keep what it observed: later operations, before its last use or the one it's passed to,
        can change or free its source."""
        if validity == Validity.ALWAYS:
            return None
        block_index, position, _ = self.definitions[value]
        uses = self.storage_uses.get(value, ())
        if any(b != block_index for b, _ in uses):
            return Disturbance.UNKNOWN
        if not uses:
            return None
        block = self.blocks[block_index]
        last = max(p for _, p in uses)
        for i in range(position + 1, min(last, len(block.operations) - 1) + 1):
            op = block.operations[i]
            if validity == Validity.BINDING and isinstance(op, ir.Store) and op.binding == source and i < last:
                return Disturbance.BINDING
            if validity == Validity.MUTABLE and (i < last or self.runs_code(op)):
                reason = self.disturbs(op, source)
                if reason is not None:
                    return reason
            if validity == Validity.MUTABLE and isinstance(source, ir.Value) and source in self.bundles \
                    and op is self.bundles[source].consumer and i < last:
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
            dispatch = self.cart.dispatches[self.info.index].get(op.result)
            named = isinstance(op, ir.Call) and isinstance(op.target, (ir.Direct, ir.Builtin)) \
                or dispatch is not None and not dispatch.guarded
            return Disturbance.UNKNOWN if named else Disturbance.DYNAMIC
        return Disturbance.DYNAMIC if self.runs_code(op) else Disturbance.UNKNOWN

    def owner_disturbed(self, op: ir.Operation[ir.Lowered], owner: ir.Value) -> Optional[Disturbance]:
        """Why op can free the table a value was read from: what holds it is overwritten. A value borrowed from it
        keeps it live (with_sources), so only where it was itself borrowed from matters."""
        e = self.values[owner]
        if e.pinned or e.validity == Validity.ALWAYS:
            return None
        if e.validity == Validity.BINDING:
            if isinstance(op, ir.Store) and op.binding == e.source:
                return Disturbance.BINDING
            if isinstance(e.source, LocalRef) and e.source.var.boxed and self.runs_code(op):
                return Disturbance.BINDING
            return None
        return self.disturbs(op, e.source)

    def field_source(self, owner: ir.Value, key: ir.Value, result: ir.Value) -> Optional[FieldSource]:
        """Where a read of a table's key finds its value, when that's only fields of known tables."""
        if not only(self.flow.get(owner), TAB | NIL) or self.flow.operation_facts[result].invokes:
            return None
        writes = self.cart.table_writes
        sites = self.cart.read_sites(writes.sites(self.function.index, owner))
        keys = writes.keys(self.function.index, key)
        return FieldSource(owner, keys | METATABLE_KEYS | {b"__index"}, sites)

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

    def number_c(self, value: Member) -> str:
        e = self.emitted(value)
        if e.repr == Repr.NUMBER:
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
        e = self.values[value]
        if e.repr == Repr.BOOLEAN:
            return e.c
        t = self.flow.get(value)
        if e.repr == Repr.NUMBER or t != NONE and not t & FALSY:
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
        return self.emitted(value).repr == Repr.NUMBER or only(self.type_of(value), NUM)

    # ---- defining values ----

    def define(self, value: ir.Value, repr: Repr, operand: CReference | CExpression,
               validity: Validity = Validity.ALWAYS, source: Optional[ValueSource] = None,
               pinned: bool = False) -> None:
        c = operand.code
        if repr == Repr.VALUE and self.ownership[value] == Ownership.SCALAR:
            repr = Repr.SCALAR
        snapshot = not pinned and validity != Validity.ALWAYS and self.needs_snapshot(value, validity, source)
        if snapshot and repr == Repr.VALUE:
            slot = self.slot()
            self.fill_copy(self.slot_ref(slot), c, self.ownership[value])
            self.values[value] = Emitted(repr, self.slot_ref(slot), owned=slot)
            return
        if snapshot or isinstance(operand, CExpression):
            type = {Repr.NUMBER: CType.NUMBER, Repr.BOOLEAN: CType.BOOLEAN,
                    Repr.SCALAR: CType.VALUE, Repr.VALUE: CType.VALUE}[repr]
            name = self.new_label("h" if snapshot else "v", value)
            self.declare(type, name, c)
            c = name
            if snapshot:
                validity, source = Validity.ALWAYS, None
        self.values[value] = Emitted(repr, c, validity=validity, source=source, pinned=pinned)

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
        if self.ownership[value] == Ownership.SCALAR:
            name = self.new_label("v", value)
            self.declare(CType.VALUE, name, call)
            self.values[value] = Emitted(Repr.SCALAR, name)
            return
        slot = self.slot()
        self.fill(self.slot_ref(slot), call)
        self.values[value] = Emitted(Repr.VALUE, self.slot_ref(slot), owned=slot)

    def result_slot(self, value: ir.Value) -> str:
        if self.ownership[value] == Ownership.SCALAR:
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
        self.emit(self.release_c(self.slot_ref(e.owned), self.ownership[value]))
        # a slot another pass through a loop writes again stays this value's, and one still live on another path
        # through the function can't be handed out again here
        if e.owned not in self.permanent and self.block_local(value):
            self.free_slots.append(e.owned)
            e.owned = None

    def take(self, value: ir.Value) -> Optional["Taken"]:
        """The reference the operation at hand can take over rather than copy, as nothing reads where it is held
        after it: an owned slot the value is in, or the slot of the local it was read from."""
        return self.reference_ending(value, self.ending, self.live_before)

    def reference_ending(self, value: ir.Value, ending: set[Live], held: set[Live]) -> Optional["Taken"]:
        """Where the reference a value is holds it, when that is a slot nothing reads after: of the items `held`
        hold references, those in `ending` aren't read again."""
        e = self.values[value]
        holder = value
        while e.owned is None:
            borrowed = self.borrows.get(holder)
            if borrowed is None:
                return None
            source = borrowed[0]
            if isinstance(source, ir.Value) and isinstance(self.definitions_of(holder), (ir.Alias, ir.Pick)) \
                    and source not in self.bundles and self.values[source].c == e.c:
                holder, e = source, self.values[source]
                continue
            bound = self.bindings.get(source)
            if bound is None:
                return None
            kind, name = bound
            if kind != "slot" or name != e.c or source not in held or source not in ending:
                return None
            return Taken(name, source)
        if e.repr != Repr.VALUE or holder not in ending or holder in self.bundle_items or holder in self.iterators:
            return None
        return Taken(e.c, holder)

    def give_up(self, taken: "Taken") -> None:
        """Empties where a reference the operation took over was held, which then has nothing to release."""
        self.emit(f"{taken.c} = RT_NIL_V;")
        self.taken_here.add(taken.item)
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
        if kind == "slot":
            self.emit(self.release_c(name, self.binding_ownership(binding)))
        elif kind == "box":
            self.emit(f"if ({name}) {{ rt_box_decref({name}); {name} = NULL; }}")
        elif kind == "builder":
            self.emit(f"rt_builder_clear(&{name});")

    def binding_ownership(self, binding: Live) -> Ownership:
        if not isinstance(binding, LocalRef):
            return classify(ANY, Lifetime.MAY_BE_COUNTED)
        t = self.flow.var_types.get(id(binding.var), ANY)
        flow = self.cart.flow
        candidates = frozenset(v for v in flow.variable(binding.var) if value_kind(v) & t)
        return classify(t, lifetime_of(candidates, self.cart.captured_functions, self.cart.framed, self.cart.pinned))

    def block_liveness(self, block: ir.Block[ir.Lowered], uses_at: list[set[Live]]) -> Iterator[tuple[set[Live], set[Live]]]:
        """What is live after each operation, and before it, in order."""
        count = len(block.operations)
        live = self.live_out[block.index] | self.phi_inputs(block)
        live |= self.with_sources(uses_at[count])
        # only what each operation changes is kept, and the two sets given are changed in place by it: a set per
        # operation would grow with the operations times what is live across them, which a long block building the
        # cart's data makes too much to hold, or to copy
        changes: list[tuple[set[Live], set[Live]]] = []
        for i in range(count - 1, -1, -1):
            op = block.operations[i]
            used = self.with_sources(uses_at[i]) | self.binding_uses(op)
            defined = {item for item in set(ir.results(op)) | self.binding_definitions(op)
                       if item in live and item not in used}
            dying = {item for item in used if item not in live}
            live -= defined
            live |= dying
            changes.append((defined, dying))
        before, after = live, set(live)
        for defined, dying in reversed(changes):
            after -= dying
            after |= defined
            yield after, before
            before -= dying
            before |= defined

    def with_sources(self, items: set[Live]) -> set[Live]:
        # a borrowed value is only as alive as what it was read from
        result, pending = set(items), list(items)
        while pending:
            item = pending.pop()
            for source in self.borrows.get(item, ()):
                if source not in result:
                    result.add(source)
                    pending.append(source)
        return result

    def release_after(self, op: ir.Operation[ir.Lowered], live_after: set[Live], used: set[Live]) -> None:
        defined = self.binding_definitions(op)
        # what wasn't live before this operation holds nothing, unless the operation filled it: a local's slot
        # isn't, since a store nothing reads is skipped
        results = set(ir.results(op))
        items = {item for item in self.with_sources(results | used | self.binding_uses(op) | defined)
                 if item in self.live_before or item in results
                 or item in defined and self.kinds.get(item) != "slot"}
        self.release_set(items - live_after - self.taken_here)

    def edge(self, source: ir.Block[ir.Lowered], target: int, dying: set[Live]) -> list[str]:
        # phis take their values before what the target doesn't need is released
        saved, self.lines = self.lines, []
        leaving = (self.live_out[source.index] - self.live_in[target]) | (dying - self.live_in[target])
        phis = [(op.result, dict(op.incoming)[source.index]) for op in self.blocks[target].operations
                if isinstance(op, ir.Phi)]
        incoming_counts = Counter(incoming for _, incoming in phis)
        phi_slots = {self.values[phi].c for phi, _ in phis}
        for phi, incoming in phis:
            taken = self.reference_ending(incoming, leaving, self.live_out[source.index] | dying) \
                if self.values[phi].repr == Repr.VALUE and incoming_counts[incoming] == 1 else None
            if taken is None or taken.c in phi_slots:
                self.assign_phi(phi, incoming)
                continue
            # what dies on this edge gives the phi its reference; its slot stays the value's, as another edge from
            # the same block may still release it
            self.emit(f"rt_move(&{self.values[phi].c}, {taken.c}); {taken.c} = RT_NIL_V;")
            leaving.discard(taken.item)
        for item in sorted(leaving, key=self.sort_key):
            if isinstance(item, ir.Value):
                self.release_value_on_edge(item)
            else:
                self.release_binding(item)
        lines, self.lines = self.lines, saved
        return [line.strip() for line in lines]

    def release_value_on_edge(self, value: ir.Value) -> None:
        for slot in self.iterator_slots(value):
            self.emit(f"rt_release(&{self.slot_ref(slot)});")
        for item in self.bundle_items.get(value, []):
            if item.owned is not None:
                self.emit(f"rt_release(&{self.slot_ref(item.owned)});")
        e = self.values.get(value)
        if e is not None and e.owned is not None:
            self.emit(self.release_c(self.slot_ref(e.owned), self.ownership[value]))

    @staticmethod
    def sort_key(item: Live) -> tuple[int, int | BindingKey]:
        match item:
            case ir.Value(index):
                return (0, index)
            case ir.Cell(index):
                return (1, index)
        return (2, binding_order(item))

    # ---- the function ----

    def generate(self) -> list[str]:
        from .codegen import ReturnKind
        node = self.info.node
        self.analyze()
        self.permanent: set[int] = set()
        self.expanded: dict[ir.Value, tuple[str, str, int]] = {}
        # calls that give one value or none, passed on as the one value or nil to an entry that reads nil as missing
        self.value_tails: set[ir.Value] = set()
        self.iterators: dict[ir.Value, IteratorSlots] = {}
        self.numeric_loops: dict[ir.Value, tuple[str, str, str]] = {}
        self.pending_constructors: dict[ir.Value, list[Optional[ir.Value]]] = {}
        # how many of a pending constructor's values are still to come: a cart's data can be a constructor of
        # thousands, which looking through on every store would make quadratic
        self.unfilled: dict[ir.Value, int] = {}
        self.element_values: dict[object, ir.Value] = {}
        self.const_strs: dict[ir.Value, int] = {}
        # the values and locals nothing reads after the operation at hand, and those of them whose reference it took
        self.ending: set[Live] = set()
        self.taken_here: set[Live] = set()
        self.live_here: set[Live] = set()
        self.live_before: set[Live] = set()
        # what a return reads is all a slot can hold by then: everything else was released where it died
        self.exit_slots: set[str] = set()
        self.bundle_items: dict[ir.Value, list[Emitted]] = {}
        self.tail_calls: set[ir.Value] = set()
        self.line = node.line if node is not None else 0
        self.parameters()
        self.declare_phis()
        # every local starts here, on entry only: declared where first touched, a later block could reset it
        for block in self.function.blocks:
            for op in block.operations:
                if isinstance(op, (ir.Load, ir.Store)) and op.binding in self.kinds:
                    self.binding_c(op.binding)
        self.returning_calls = self.calls_returned() if self.resumable else frozenset()
        for block in self.function.blocks:
            self.label(f"B{block.index}")
            # a block's own temporaries are used only within it, so scoping them to it lets the C compiler give
            # the same stack to those of blocks that never run at once: a recursive function's frame is only
            # as big as its biggest block needs, rather than the sum of them
            scoped = not self.resumable
            if scoped:
                self.emit("{")
            uses_at = self.uses_at[block.index]
            self.c_locals.begin_statement()
            for (i, op), (live_after, live_before) in zip(enumerate(block.operations),
                                                          self.block_liveness(block, uses_at), strict=True):
                if isinstance(op, ir.Line):
                    self.c_locals.end_statement()
                    self.c_locals.begin_statement()
                    self.line = op.number
                self.ending = self.with_sources(uses_at[i] | self.binding_uses(op)) - live_after
                self.taken_here = set()
                self.live_here = live_after
                self.live_before = live_before
                self.operation(op)
                if self.cart.kind_checks == KindChecks.CHECKED:
                    self.check_kinds(ir.results(op))
                self.release_after(op, live_after, uses_at[i])
            self.terminator(block, uses_at[len(block.operations)])
            self.c_locals.end_statement()
            if scoped:
                self.emit("}")
        return self.assemble(node)

    def check_kinds(self, values: Iterable[ir.Value]) -> None:
        # numbers and booleans held unboxed were converted from values already checked here
        for value in values:
            e = self.values.get(value)
            t = self.flow.get(value)
            if e is None or e.repr in (Repr.NUMBER, Repr.BOOLEAN) or t in (NONE, ANY):
                continue
            self.emit(f"rt_check_kind({self.value_of(e)}, {kinds(t)}, {self.where()});")

    def where(self) -> str:
        return self.cart.c_string(f"{self.cart.source_name}:{self.line} in {self.c_name}".encode())

    def block_uses(self) -> dict[int, list[set[Live]]]:
        uses_at: dict[int, list[set[Live]]] = {block.index: [set() for _ in range(len(block.operations) + 1)]
                                               for block in self.function.blocks}
        for value, positions in self.uses.items():
            for b, p in positions:
                uses_at[b][p].add(value)
        return uses_at

    def parameters(self) -> None:
        from .codegen import ArgumentLayout
        positional = self.native_entry if self.positional_entry else None
        for i, binding in enumerate(self.function.params):
            var = binding.var
            kind = self.kinds.get(binding, "param" if not var.reassigned else "slot")
            arg = argument_or_nil(i)
            if positional is not None:
                arg = f"RT_NUM_BITS(a{i})" if positional.params[i] == NUM else f"a{i}"
            t = self.flow.initial.get(binding, ANY)
            if self.cart.kind_checks == KindChecks.CHECKED and t not in (NONE, ANY):
                self.emit(f"rt_check_kind({arg}, {kinds(t)}, {self.where()});")
            if kind == "num":
                name = self.c_locals.reference(self.colors.get(var, f"n_{var.name}_{i}" if var.name.isidentifier() else f"n{i}"))
                self.declare(CType.NUMBER, name, f"a{i}" if positional is not None and positional.params[i] == NUM
                             else f"{arg}.num.bits" if positional is not None else f"args[{i}].num.bits")
            elif kind == "param":
                name = self.c_locals.reference(f"p{i}")
                self.declare(CType.VALUE, name, arg)
            elif kind == "scalar":
                name = self.c_locals.reference(self.colors.get(var, f"s{i}"))
                self.declare(CType.VALUE, name, arg)
            elif kind == "box":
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

    def new_box(self) -> str:
        box = self.owned_name(f"b{len(self.boxes)}")
        self.boxes.append(box)
        return box

    def declare_phis(self) -> None:
        for block in self.function.blocks:
            for op in block.operations:
                if not isinstance(op, ir.Phi):
                    continue
                t = self.flow.get(op.result)
                if t == NUM:
                    name = self.new_label("phi", persistent=True)
                    self.declare(CType.NUMBER, name, "0")
                    self.values[op.result] = Emitted(Repr.NUMBER, name)
                elif only(t, SCALAR):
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

    def binding_c(self, binding: Binding | ir.Cell) -> tuple[str, str]:
        if binding in self.bindings:
            return self.bindings[binding]
        kind = self.kinds.get(binding, "slot")
        color = self.colors.get(binding.var) if isinstance(binding, LocalRef) else None
        if color and self.c_locals.reference(color) in self.parameter_names:
            # sharing a parameter's field: the parameter's value is already there, and the local is stored before
            # it is ever read
            self.bindings[binding] = (kind, self.c_locals.reference(color))
            return self.bindings[binding]
        if kind == "num":
            name = self.c_locals.reference(color) if color else self.new_label("n", persistent=True)
            self.declare(CType.NUMBER, name, "0")
        elif kind == "scalar":
            name = self.c_locals.reference(color) if color else self.new_label("s", persistent=True)
            self.declare(CType.VALUE, name, "RT_NIL_V")
        elif kind == "box":
            name = self.new_box()
        elif kind == "builder":
            name = self.owned_name(f"sb{len(self.builders)}")
            self.builders.append(name)
        elif kind == "element":
            name = ""
        else:
            slot = self.slot()
            self.permanent.add(slot)
            name = self.slot_ref(slot)
        self.bindings[binding] = (kind, name)
        return kind, name

    def terminator(self, block: ir.Block[ir.Lowered], used: set[Live]) -> None:
        end = block.end
        # what dies with this block goes on its edges, after any phi there has read it
        dying = self.with_sources(used | self.phi_inputs(block)) - self.live_out[block.index]
        match end:
            case ir.Unreachable():
                if self.cart.kind_checks == KindChecks.CHECKED:
                    # the flow found what comes before can't return, so arriving here means a fact it relied on
                    # was wrong, which would otherwise run on into whatever code follows
                    self.emit(f"rt_error(\"%s: reached code the compiler proved can't be reached\", {self.where()});")
                self.emit("__builtin_unreachable();")
            case ir.Jump(target):
                for line in self.edge(block, target, dying):
                    self.emit(line)
                self.emit(f"goto B{target};")
            case ir.Branch(value, yes, no, condition):
                test = self.condition_c(value) if condition == ir.Condition.TRUTHY \
                    else f"{self.value_c(value)}.tag != RT_NIL"
                yes_lines, no_lines = self.edge(block, yes, dying), self.edge(block, no, dying)
                self.emit(f"if ({test}) {{ {' '.join(yes_lines + [f'goto B{yes};'])} }}")
                self.emit(" ".join(no_lines + [f"goto B{no};"]))
            case ir.Return(values, _):
                self.ending, self.taken_here = dying, set()
                emptied = self.return_values(values)
                self.exit_slots |= self.held_slots(self.with_sources(used)) - emptied
                self.emit("goto exit;")

    def held_slots(self, items: set[Live]) -> set[str]:
        """The slots what these items are can be in."""
        slots: set[str] = set()
        for item in items:
            if not isinstance(item, ir.Value):
                bound = self.bindings.get(item)
                if bound is not None and bound[0] == "slot":
                    slots.add(bound[1])
                continue
            slots |= {self.slot_ref(slot) for slot in self.iterator_slots(item)}
            slots |= {self.slot_ref(e.owned) for e in self.bundle_items.get(item, []) if e.owned is not None}
            e = self.values.get(item)
            if e is not None and e.owned is not None:
                slots.add(self.slot_ref(e.owned))
        return slots

    def phi_inputs(self, block: ir.Block[ir.Lowered]) -> set[Live]:
        inputs: set[Live] = set()
        for successor in ir.successors(block.end):
            for op in self.blocks[successor].operations:
                if isinstance(op, ir.Phi):
                    inputs |= {v for pred, v in op.incoming if pred == block.index}
        return inputs

    def release_set(self, items: set[Live]) -> None:
        for item in sorted(items, key=self.sort_key):
            if isinstance(item, ir.Value):
                self.release_value(item)
            else:
                self.release_binding(item)

    # ---- operations ----

    def operation(self, op: ir.Operation[ir.Lowered]) -> None:
        from .codegen import CodegenError
        # reads and allocations nothing uses have no effect worth keeping
        if isinstance(op, UNUSED_SKIPPED) and op.result not in self.uses:
            return
        if id(op) in self.data_runs:
            self.build_data_run(self.data_runs[id(op)])
            return
        if id(op) in self.folded:
            return
        if isinstance(op, ir.Store) and id(op) in self.appends:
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
                    self.pending_constructors[result] = [None] * (len(keys) or fields)
                    self.unfilled[result] = len(keys) or fields
                elif grown:
                    # only slots that start nil: nothing to wait for
                    self.pending_constructors[result] = []
                    self.construct(result)
                else:
                    self.new_table(op)
            case ir.LoadIndex(result, owner, key, mode):
                self.load_index(result, owner, key, mode)
            case ir.StoreIndex(owner, key, value, mode):
                if id(op) in self.constructors:
                    target, k = self.constructors[id(op)]
                    pending = self.pending_constructors[target]
                    if pending[k] is None:
                        self.unfilled[target] -= 1
                    pending[k] = value
                    if not self.unfilled[target]:
                        self.construct(target)
                elif mode == ir.IndexMode.RAW and isinstance(self.definitions_of(owner), ir.Allocate):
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
                e = self.values[value]
                self.define(result, e.repr, CReference(e.c),
                            Validity.ALWAYS if e.owned is not None else e.validity, e.source, e.pinned)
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
            if kind == "num":
                self.define(result, Repr.NUMBER, CReference(name), Validity.BINDING, binding)
            elif kind == "scalar":
                self.define(result, Repr.SCALAR, CReference(name), Validity.BINDING, binding)
            elif kind == "param":
                self.define(result, Repr.VALUE, CReference(name))
            elif kind == "element":
                e = self.values[self.element_values[binding]]
                self.values[result] = Emitted(e.repr, e.c, validity=e.validity, source=e.source, pinned=e.pinned)
            elif kind == "box":
                self.define(result, Repr.VALUE, CReference(f"{name}->v"), Validity.MUTABLE)
            elif kind == "builder":
                self.emit(f"rt_builder_string(&{name});")
                self.define(result, Repr.VALUE, CReference(f"{name}.str"), Validity.BINDING, binding)
            else:
                self.define(result, Repr.VALUE, CReference(name), Validity.BINDING, binding)
            return
        match binding:
            case UpvalueRef(var, index):
                if var.boxed:
                    self.define(result, Repr.VALUE, CReference(f"self->up[{index}].box->v"), Validity.MUTABLE)
                else:
                    self.define(result, Repr.VALUE, CReference(f"self->up[{index}].v"))
            case GlobalRef("_ENV"):
                self.define(result, Repr.VALUE, CReference("ENV"))
            case GlobalRef(name) if name in self.cart.type_summaries.globals:
                self.define(result, Repr.VALUE, CReference(f"G[{self.cart.global_index(name)}]"), Validity.MUTABLE,
                            GlobalSource(binding))
            case GlobalRef(name) if self.cart.is_builtin(name):
                slot = self.slot()
                wrapper = self.cart.builtin_wrapper(name)
                self.emit(f"rt_closure_static(&{self.slot_ref(slot)}, {wrapper}, {self.cart.closure_handle(wrapper)});")
                self.values[result] = Emitted(Repr.VALUE, self.slot_ref(slot), owned=slot)
            case GlobalRef(name):
                self.define(result, Repr.VALUE, CReference(f"G[{self.cart.global_index(name)}]"), Validity.MUTABLE,
                            GlobalSource(binding))
            case _:
                raise AssertionError(f"unhandled binding {binding!r}")

    def append_string(self, op: ir.Store[ir.Lowered]) -> None:
        if op.binding not in self.live_here:
            return
        _, name = self.binding_c(op.binding)
        for part in self.appends[id(op)]:
            if part in self.chr_bytes:
                self.emit(f"rt_builder_byte(&{name}, (uint8_t)({self.code_c(self.chr_bytes[part])} >> 16));")
            else:
                self.emit(f"rt_builder_append(&{name}, {self.value_c(part)});")

    def code_c(self, code: ir.Value) -> str:
        if code not in self.bundles:
            return self.number_c(code)
        item = self.items(code)[0]
        return item.c if item.repr == Repr.NUMBER else f"{item.c}.num.bits"

    def store(self, binding: Binding | ir.Cell, value: ir.Value, fresh: bool) -> None:
        from .codegen import CodegenError
        if self.is_local_binding(binding) and self.kinds.get(binding) in ("slot", "num", "scalar", "builder") \
                and binding not in self.live_here:
            # nothing reads the local again
            return
        if self.is_local_binding(binding):
            kind, name = self.binding_c(binding)
            if kind == "num":
                self.emit(f"{name} = {self.number_c(value)};")
            elif kind == "scalar":
                self.emit(f"{name} = {self.value_c(value)};")
            elif kind == "element":
                self.element_values[binding] = value
            elif kind == "builder":
                self.emit(f"rt_builder_set(&{name}, {self.value_c(value)});")
            elif kind == "box":
                if fresh:
                    self.emit(f"if ({name}) rt_box_decref({name});")
                    self.emit(f"{name} = rt_box_new({self.value_c(value)});")
                else:
                    self.emit(f"rt_store(&{name}->v, {self.value_c(value)});")
            elif kind == "param":
                raise AssertionError("a parameter that is never reassigned was stored to")
            else:
                # a local nothing live is in was released where it died; a parameter's slot it shares may still
                # hold the parameter
                self.store_slot(name, value, binding not in self.live_before and name not in self.parameter_names)
            return
        match binding:
            case UpvalueRef(var, index):
                assert var.boxed, f"assignment to unboxed upvalue {var.name}"
                self.emit(f"rt_store(&self->up[{index}].box->v, {self.value_c(value)});")
            case GlobalRef("_ENV"):
                raise CodegenError("assigning the global _ENV isn't supported; declare a local _ENV instead", 0)
            case GlobalRef(name) if only(self.cart.type_summaries.globals.get(name, 0), SCALAR):
                # it never holds a reference, so neither the old value nor the new one is counted
                self.emit(f"G[{self.cart.global_index(name)}] = {self.value_c(value)};")
            case GlobalRef(name):
                self.store_slot(f"G[{self.cart.global_index(name)}]", value)
            case _:
                raise AssertionError(f"unhandled store {binding!r}")

    def store_slot(self, target: str, value: ir.Value, empty: bool = False) -> None:
        taken = self.take(value)
        if taken is not None:
            # the value dies here, so its reference moves instead of being copied
            if empty:
                self.fill(target, taken.c)
            else:
                self.emit(f"rt_move(&{target}, {taken.c});")
            self.give_up(taken)
            return
        if empty:
            self.fill_copy(target, self.value_c(value), self.ownership[value])
            return
        ownership = self.ownership[value]
        helper = "rt_move" if ownership in (Ownership.SCALAR, Ownership.IMMORTAL_REFERENCE) else \
            "rt_store_ref" if ownership == Ownership.COUNTED_REFERENCE else "rt_store"
        self.emit(f"{helper}(&{target}, {self.value_c(value)});")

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

    def load_index(self, result: ir.Value, owner: ir.Value, key: ir.Value, mode: ir.IndexMode) -> None:
        o, k = self.value_c(owner), self.value_c(key)
        if mode == ir.IndexMode.RAW:
            self.define_owned(result, f"rt_std_rawget({o}, {k})")
            return
        source = self.field_source(owner, key, result)
        named = self.named_read(owner, self.flow.constants.get(key))
        if named is not None:
            repr = Repr.NUMBER if named.form == Form.NUMBER else Repr.VALUE
            self.define(result, repr, CExpression(named.code), Validity.MUTABLE, source)
            return
        if not self.is_num(key):
            self.define(result, Repr.VALUE, CExpression(f"rt_get({o}, {k})"), Validity.MUTABLE, source)
            return
        kind = self.read_elements(owner)
        if kind is None:
            self.define(result, Repr.VALUE, CExpression(f"rt_get_num({o}, {self.number_c(key)})"), Validity.MUTABLE,
                        source)
            return
        reach = Reach.WITHIN if result in self.flow.found_elements else Reach.TESTED
        read = self.cart.fields.element_read(o, self.flow.shape(owner).sites, kind, self.guard(owner), reach,
                                             self.element_key(key))
        repr = Repr.NUMBER if read.form == Form.NUMBER else Repr.VALUE
        self.define(result, repr, CExpression(read.code), Validity.MUTABLE, source)

    def element_key(self, key: ir.Value) -> ElementKey:
        constant = self.flow.constants.get(key)
        integer = constant >> 16 if type(constant) is int and constant & 0xFFFF == 0 and 0 < constant < 1 << 31 \
            else None
        return ElementKey(self.number_c(key), integer)

    def walked_elements(self, owner: ir.Value) -> Optional[Kept]:
        """read_elements() for a walk of all(owner), whose typed steps take only a table or nil."""
        if not only(self.flow.get(owner), TAB | NIL):
            return None
        return self.read_elements(owner)

    def read_elements(self, owner: ir.Value) -> Optional[Kept]:
        """What a read of an element of the tables owner can be reads the array parts of every one as (slots.join);
        None, for the generic access, when no one kind reads them all. Its typed versions hand anything that isn't a
        table to the generic access just as it would go, so owner can be anything else too."""
        shapes = self.flow.shape(owner)
        if shapes.unknown or not shapes.sites or not self.flow.get(owner) & TAB:
            return None
        found = joined([self.cart.elements_of(site) for site in shapes.sites])
        match found:
            case Bound.MIXED:
                return None
            # no table of these sites ever has an element, so every read misses whatever it reads them as
            case Bound.EMPTY:
                return Kept.of(SlotKind.BOXED)
        return found

    def written_elements(self, owner: ir.Value, values: Optional[int] = None) -> Optional[Kept]:
        """What a write of an element to the tables owner can be writes as, when every one's array part keeps one kind
        (slots.written_as); None for the generic access. A write of add() takes only a table or nil, as values says
        then: the other writes hand anything else to the generic access."""
        if values is not None and not only(self.flow.get(owner), values):
            return None
        shapes = self.flow.shape(owner)
        if shapes.unknown or not shapes.sites or not self.flow.get(owner) & TAB:
            return None
        return written_as([self.cart.array_kind(site) for site in shapes.sites])

    def set_index(self, owner: ir.Value, key: ir.Value, value: ir.Value, reach: Reach) -> None:
        if self.named_write(owner, key, value):
            return
        if self.is_num(key):
            o, k = self.value_c(owner), self.number_c(key)
            kept = self.written_elements(owner)
            if kept is not None and reach == Reach.WITHIN and self.element_write(owner, key, value, kept):
                return
            if kept is None:
                self.emit(f"rt_set_num({o}, {k}, {self.value_c(value)});")
                return
            if self.cart.kind_checks == KindChecks.CHECKED:
                self.emit(f"rt_check_elements({o}, {kept.kind.c});")
            match kept.kind:
                case SlotKind.BOXED:
                    self.emit(f"rt_set_element_boxed({o}, {k}, {self.value_c(value)});")
                case SlotKind.NUMBER:
                    self.emit(f"rt_set_element_number({o}, {k}, {self.stored_number(value)});")
                case SlotKind.TRUTH:
                    self.emit(f"rt_set_element_truth({o}, {k}, {self.value_c(value)});")
                case handle:
                    assert handle.facts.repr == SlotRepr.HANDLE, handle
                    self.emit(f"rt_set_element_handle({o}, {k}, {handle.c}, {self.value_c(value)});")
        else:
            self.emit(f"rt_setindex({self.value_c(owner)}, {self.value_c(key)}, {self.value_c(value)});")

    def element_write(self, owner: ir.Value, key: ir.Value, value: ir.Value, kept: Kept) -> bool:
        """Writes over an element proven there, where the array keeps what it replaces without a reference or as a
        value: the store itself, as nothing asks __newindex of a present key."""
        guard = self.guard(owner)
        if guard == Guard.LOOKUP:
            return False
        kind = kept.kind
        table = self.cart.fields.element_table(self.value_c(owner), self.flow.shape(owner).sites, kept, guard,
                                               Reach.WITHIN, self.element_key(key))
        index = self.element_key(key).index()
        element = f"RT_ELEMENT({table}, {kind.facts.repr.c_type}, {index})"
        match kind:
            # a number array releases nothing, and a number is never nil
            case SlotKind.NUMBER:
                self.emit(f"{element} = {self.stored_number(value)};")
            case SlotKind.BOXED:
                self.store_slot(element, value)
            case SlotKind.TRUTH:
                proof, c = self.proof(kept, value)
                assert proof != Proof.ABSENT, "a nil written over an element proven there"
                self.emit(f"{element} = {c if proof == Proof.PRESENT else f'rt_shape_truth({c})'};")
            case handle if handle.facts.repr == SlotRepr.HANDLE and kept.holds == Holds.NEVER_COUNTED:
                proof, c = self.proof(kept, value)
                assert proof != Proof.ABSENT, "a nil written over an element proven there"
                self.emit(f"{element} = {c if proof == Proof.PRESENT else shape_handle(kept, c)};")
            case _:
                return False
        return True

    def named_write(self, owner: ir.Value, key: ir.Value, value: ir.Value) -> bool:
        """Writes by a constant string key into slots, when the tables are all known and each has a slot for it."""
        name, shapes = self.flow.constants.get(key), self.flow.shape(owner)
        if not isinstance(name, bytes) or shapes.unknown or not self.flow.get(owner) & TAB:
            return False
        planned = access.write(shapes.sites, name, self.cart.tables)
        if planned is None:
            return False
        o = self.value_c(owner)
        guard = Guard.NONE if self.guard(owner) == Guard.NONE else Guard.ERROR
        slot = self.cart.fields.slot(o, shapes.sites, name, planned.placement, guard)

        def put() -> None:
            # a value nothing reads after gives the table its reference rather than lending it one to copy
            taken = self.take(value)
            if taken is None:
                self.emit(f"rt_put({o}, {slot.place}, {self.cart.const_str(name)}, {self.value_c(value)});")
                return
            self.emit(f"rt_put_owned({o}, {slot.place}, {self.cart.const_str(name)}, {taken.c});")
            self.give_up(taken)

        if slot.values is None:
            if slot.kind is not None and slot.kind.kind == SlotKind.NUMBER and slot.complete:
                self.emit(f"rt_place_set_number(&TV, {o}, {slot.place}, {self.stored_number(value)});")
            else:
                put()
            return True
        kept = slot.kind
        assert kept is not None, "a slot of one layout keeps its key as one kind"
        offset, bit = slot.offset, slot.bit
        match kept.kind:
            # a number slot is never nil, so no write over it asks __newindex
            case SlotKind.NUMBER:
                self.emit(f"rt_put_number({slot.values}, {offset}, {self.stored_number(value)});")
            case _ if planned.asks:
                if self.cart.kind_checks == KindChecks.CHECKED:
                    self.emit(f"(void){slot.values};")
                put()
            case SlotKind.MAYBE_NUMBER:
                proof, c = self.proof(kept, value)
                if proof == Proof.PRESENT:
                    self.emit(f"rt_put_maybe_bits({slot.values}, {offset}, {bit}, {c});")
                else:
                    self.emit(f"rt_put_maybe_number({slot.values}, {offset}, {bit}, {self.value_c(value)});")
            case SlotKind.TRUTH:
                proof, c = self.proof(kept, value)
                stored = c if proof == Proof.PRESENT else "0" if proof == Proof.ABSENT else f"rt_shape_truth({self.value_c(value)})"
                self.emit(f"rt_put_truth({slot.values}, {offset}, {stored});")
            # a handle into a slot that never counts has no reference to take or release, so no call into the runtime
            case kind if kind.facts.repr == SlotRepr.HANDLE and kept.holds == Holds.NEVER_COUNTED:
                proof, c = self.proof(kept, value)
                stored = c if proof == Proof.PRESENT else "0" if proof == Proof.ABSENT \
                    else shape_handle(kept, self.value_c(value))
                self.emit(f"rt_put_handle({slot.values}, {offset}, {stored});")
            case _:
                if self.cart.kind_checks == KindChecks.CHECKED:
                    self.emit(f"(void){slot.values};")
                put()
        return True

    def proof(self, kept: Kept, value: Member) -> tuple[Proof, str]:
        """How a value goes into an unboxed slot or element kept so: its stored form when the compiler proved it
        has that kind, or the value itself for the runtime to convert."""
        e, t = self.emitted(value), self.type_of(value)
        if t == NIL:
            return Proof.ABSENT, ""
        kind = kept.kind
        match kind:
            case SlotKind.NUMBER | SlotKind.MAYBE_NUMBER if self.is_num(value):
                return Proof.PRESENT, self.number_c(value)
            case SlotKind.TRUTH if e.repr == Repr.BOOLEAN:
                return Proof.PRESENT, f"(uint8_t)(({e.c}) ? 2 : 1)"
            case SlotKind.TRUTH if t in (TRUE, FALSE):
                return Proof.PRESENT, "2" if t == TRUE else "1"
            case SlotKind.TRUTH if only(t, BOOL):
                return Proof.PRESENT, f"(uint8_t)({self.value_c(value)}.b + 1)"
            # a table built in a frame's storage never reaches a handle slot (codegen.frame_built), so a table
            # here is the heap's and its handle is its index; the slot holds what its values can be, so one of
            # them counts references as the slot says, which a checking build has the runtime verify
            case _ if kind.facts.handle is not None and only(t, kind.facts.handle.bit) \
                    and (kept.holds == Holds.TAG_SAYS or self.cart.kind_checks != KindChecks.CHECKED):
                return Proof.PRESENT, f"(uint16_t)({self.value_c(value)}.idx + 1)"
        return Proof.UNPROVEN, self.value_c(value)

    def store_unboxed(self, values_c: str, place: Placement, value: Member) -> Proof:
        """Writes a value into an unboxed slot or element, nil as 0, but for a maybe-number's presence bit, which
        the caller sets with the others in its word before."""
        slot = f"RT_SLOT({values_c}, {place.kind.facts.repr.c_type}, {place.offset})"
        if place.kind == SlotKind.NUMBER:
            self.emit(f"{slot} = {self.stored_number(value)};")
            return Proof.PRESENT
        proof, c = self.proof(place.kept, value)
        match proof, place.kind:
            case Proof.ABSENT, SlotKind.MAYBE_NUMBER:
                pass
            case Proof.ABSENT, _:
                self.emit(f"{slot} = 0;")
            case Proof.PRESENT, _:
                self.emit(f"{slot} = {c};")
            case Proof.UNPROVEN, SlotKind.MAYBE_NUMBER:
                self.emit(f"rt_shape_maybe_number({values_c}, {place.offset}, {place.bit}, {c});")
            case Proof.UNPROVEN, SlotKind.TRUTH:
                self.emit(f"{slot} = rt_shape_truth({c});")
            case Proof.UNPROVEN, handle:
                assert handle.facts.repr == SlotRepr.HANDLE, handle
                self.emit(f"{slot} = {shape_handle(place.kept, c)};")
        return proof

    def stored_number(self, value: Member) -> str:
        """The fix32 a slot or element that keeps only numbers stores for a value, checked unless proven."""
        proof, c = self.proof(Kept.of(SlotKind.NUMBER), value)
        assert proof != Proof.ABSENT, "a nil going where only numbers are kept"
        return c if proof == Proof.PRESENT else f"rt_shape_number({c})"

    def build_data_run(self, run: DataRun) -> None:
        """Builds a run of folded tables from the data tabledata.py writes for them, as the analysis laid each out;
        those something after the run reads come out owned, in slots of their own."""
        made = {table.result: TableRef(i) for i, table in enumerate(run.tables)}
        given = {value: TableRef(len(run.tables) + i) for i, value in enumerate(run.inputs)}
        storages: list[str] = []

        def item(allocate: ir.FoldedAllocate[ir.Lowered], piece: ir.Piece) -> Item:
            if isinstance(piece, ir.Held):
                value = allocate.held[piece.index]
                return made[value] if value in made else given[value]
            return StringConstant(self.cart.const_str(piece)) if isinstance(piece, bytes) else piece

        tables = []
        for allocate in run.tables:
            target = self.storage_target(allocate.storage)
            storage = None
            if target is not None:
                storage = len(storages)
                storages.append(target)
            site = allocate.source.expression
            begin: Positional | Shaped | Dictionary
            pieces = [(item(allocate, key), item(allocate, piece)) for key, piece in allocate.contents.entries()]
            entries: list[tuple[Item, Item]] = []
            if allocate.positional:
                begin = Positional(self.cart.array_kind(site), tuple(value for _, value in pieces))
            elif allocate.keys or allocate.grown:
                n, arranged = self.cart.layout(allocate.keys + allocate.grown)
                # a grown key's slot starts nil, but for one that keeps only numbers: the key is then written after
                # the run and before anything can read it, so it starts 0, as construct leaves it
                values: list[Item] = [0 if kept.kind == SlotKind.NUMBER else None for kept in arranged.kinds]
                for i, (_, value) in enumerate(pieces):
                    values[arranged.slots[i]] = value
                begin = Shaped(n + 1, arranged, tuple(values))
            else:
                # the entries from 1 up go straight into the array part, as rawset would have put them
                elements: list[Item] = []
                for key, value in pieces:
                    if len(elements) == allocate.array or key != (len(elements) + 1) << 16:
                        break
                    elements.append(value)
                entries = pieces[len(elements):]
                begin = Dictionary(self.cart.array_kind(site), allocate.array, allocate.hash, tuple(elements))
            tables.append(TableData(begin, storage, tuple(entries),
                                    allocate.sizes if self.cart.keeps_sizes(site) else None))
        outputs = tuple(i for i, table in enumerate(run.tables) if table.result in self.uses)
        data = self.cart.static_data("uint8_t", tuple(map(str, encode(Run(tuple(tables), len(run.inputs), outputs)))))
        storages_c = "NULL"
        if storages:
            assert not self.resumable, "a frame that can suspend keeps no storage"
            storages_c = self.new_label("s")
            self.emit(f"rt_table_storage* {storages_c}[{len(storages)}] = {{{', '.join(storages)}}};")
        inputs_c = "NULL"
        if run.inputs:
            inputs_c = self.new_label("in")
            self.array(inputs_c, str(len(run.inputs)), tuple(self.value_c(value) for value in run.inputs))
        # side by side, for the runtime to write them as one array
        first = self.nslots
        self.nslots += len(outputs)
        for j, i in enumerate(outputs):
            assert self.ownership[run.tables[i].result] != Ownership.SCALAR
            self.expect_empty(self.slot_ref(first + j))
            self.values[run.tables[i].result] = Emitted(Repr.VALUE, self.slot_ref(first + j), owned=first + j)
        outputs_c = f"&{self.slot_ref(first)}" if outputs else "NULL"
        self.emit(f"rt_tables_from_data({data}, {storages_c}, {inputs_c}, {outputs_c});")
        for table in run.tables:
            if table.result in self.uses:
                self.pin(table.result)
            else:
                assert table.source.expression not in self.cart.pinned, "a pinned table nothing reads after its run"

    def construct(self, result: ir.Value) -> None:
        self.build(self.allocation(result), _present(self.pending_constructors.pop(result)))

    def ownership_of(self, value: Member) -> Ownership:
        if isinstance(value, ir.Value):
            return self.ownership[value]
        return Ownership.IMMORTAL_REFERENCE if isinstance(value.value, bytes) else Ownership.SCALAR

    def build(self, allocate: ir.Allocate[ir.Lowered], values: Sequence[Member]) -> None:
        """Builds a constructor's table of a layout or of only positional values, given each slot's or element's
        value in order."""
        from .codegen import CodegenError
        result = allocate.result
        lent = self.lent_fields(allocate, values)
        counted = [i for i, value in enumerate(values)
                   if self.ownership_of(value) not in (Ownership.SCALAR, Ownership.IMMORTAL_REFERENCE) and i not in lent]
        # the values nothing reads after give the table their references, rather than lend them for it to take its own
        given = self.given_values(values, counted)
        checked = [i for i in counted if i not in given]
        if allocate.positional:
            self.construct_array(result, allocate, values, checked)
            self.give_up_all(given.values())
            return
        n, arranged = self.cart.layout(allocate.keys + allocate.grown)
        boxed = arranged.count(SlotKind.BOXED)
        # a value that may count is one a slot's kind takes as a reference (Layout.reference)
        refs = self.constructor_refs(arranged, checked)
        given_refs = self.constructor_refs(arranged, list(given))
        storage = self.storage_target(allocate.storage)
        slot = self.slot()
        target = self.slot_ref(slot)
        self.expect_empty(target)
        # the fields are written where the table keeps them, rather than gathered for the runtime to copy
        fields = self.new_label("f")
        if storage is None:
            begin = f"rt_shape_new(&LAYOUT{n}, &{target})"
        else:
            kind = self.cart.frame_table(allocate.source.expression, frozenset(allocate.keys + allocate.grown),
                                         frozenset(allocate.keys[i] for i in lent))
            begin = f"rt_shape_begin(&LAYOUT{n}, {storage}, {kind.value}, &{target})"
        self.declare(CType.VALUES, fields, begin)
        by_slot: list[Optional[Member]] = [None] * len(arranged.slots)
        for i, value in enumerate(values):
            by_slot[arranged.slots[i]] = value
        # a key grown onto the constructor starts nil; the slots between those are written as runs, so a run of
        # constants still comes from the cart's data
        start = 0
        for field in range(boxed + 1):
            if field < boxed and by_slot[field] is not None:
                continue
            if start < field:
                self.write_fields(f"({fields} + {start})" if start else fields, _present(by_slot[start:field]))
            if field < boxed:
                self.emit(f"{fields}[{field}] = RT_NIL_V;")
            start = field + 1
        # rt_shape_begin leaves the unboxed values as it found them, so every one is written here, nil as 0 in
        # every kind, which lets the C compiler drop what a later store overwrites rather than clearing them in a
        # call. The presence words go first, a word at a time, named by any slot in that word's group, with the
        # bits of the maybe-numbers known present; an unproven one sets its own bit when it isn't nil
        presence: dict[int, tuple[Placement, int]] = {}
        for field in range(boxed, len(by_slot)):
            place = arranged.place(field)
            if place.kind != SlotKind.MAYBE_NUMBER:
                continue
            held = by_slot[field]
            present = held is not None and self.proof(place.kept, held)[0] == Proof.PRESENT
            named, mask = presence.get(place.bit // 32, (place, 0))
            presence[place.bit // 32] = (named, mask | (1 << place.bit % 32 if present else 0))
        for named, mask in presence.values():
            self.emit(f"RT_PRESENCE({fields}, {named.offset}, {named.bit}) = 0x{mask:08x}u;")
        for field in range(boxed, len(by_slot)):
            held = by_slot[field]
            place = arranged.place(field)
            if held is not None:
                self.store_unboxed(fields, place, held)
            elif place.kind != SlotKind.MAYBE_NUMBER:
                self.emit(f"RT_SLOT({fields}, {place.kind.facts.repr.c_type}, {place.offset}) = 0;")
        if checked:
            self.emit(f"rt_shape_refs({target}, {refs}, {len(checked)});")
        if given:
            self.emit(f"rt_shape_given({target}, {given_refs}, {len(given)});")
        self.give_up_all(given.values())
        self.keep_sizes(allocate, target)
        self.values[result] = Emitted(Repr.VALUE, target, owned=slot)
        self.pin(result)

    def new_table(self, allocate: ir.Allocate[ir.Lowered]) -> None:
        """Begins a constructor's table of no layout, empty, for the stores after it to fill."""
        elements = self.cart.array_kind(allocate.source.expression)
        self.define_owned(allocate.result, f"rt_table_new_typed({allocate.array}, {allocate.hash}, {elements.kind.c}, "
                                           f"{elements.counting.c})")
        self.keep_sizes(allocate, self.value_c(allocate.result))
        self.pin(allocate.result)

    def folded_table(self, allocate: ir.FoldedAllocate[ir.Lowered]) -> None:
        """Builds a folded table with what it holds, as a constructor's stores would."""
        entries = [(key, allocate.held[piece.index] if isinstance(piece, ir.Held) else FoldedPiece(piece))
                   for key, piece in allocate.contents.entries()]
        if allocate.keys or allocate.positional or allocate.grown:
            self.build(allocate, [value for _, value in entries])
            return
        self.new_table(allocate)
        table = self.value_c(allocate.result)
        for key, value in entries:
            self.emit(f"rt_rawset({table}, {self.value_c(FoldedPiece(key))}, {self.value_c(value)});")

    def keep_sizes(self, allocate: ir.Allocate[ir.Lowered], table: str) -> None:
        """A table of a site that keeps Lua's sizes starts keeping them once begun, before anything stores into it
        through rt_rawset."""
        if self.cart.keeps_sizes(allocate.source.expression):
            self.emit(f"rt_keep_sizes({table}, {allocate.sizes.array}, {allocate.sizes.nodes});")

    def pin(self, table: ir.Value) -> None:
        """Moves a table just built to its pinned handle, when its site is pinned (pinning.py)."""
        handle = self.cart.pinned.get(self.allocation(table).source.expression)
        if handle is not None:
            self.emit(f"rt_pin_table(&{self.values[table].c}, {handle});")

    def lent_fields(self, allocate: ir.Allocate[ir.Lowered], values: Sequence[Member]) -> frozenset[int]:
        """Of a constructor's values, by position, those a table in this frame's storage holds without a reference
        of its own: each kept alive for the whole call by something else, under a key nothing else writes, so the
        table neither takes a reference when built nor releases one when it dies."""
        if allocate.positional or not isinstance(allocate.storage, (ir.FrameStorage, ir.ArenaStorage)):
            return frozenset()
        _, arranged = self.cart.layout(allocate.keys + allocate.grown)
        # a table of more references than its release bits cover releases every one of them
        if arranged.references() > RELEASE_SLOTS:
            return frozenset()
        site = allocate.source.expression
        return frozenset(i for i, value in enumerate(values)
                         if isinstance(value, ir.Value)
                         and self.ownership[value] not in (Ownership.SCALAR, Ownership.IMMORTAL_REFERENCE)
                         and whole_call(self.definitions_of, self.kinds.get, value)
                         and self.cart.lendable(site, allocate.keys[i]))

    def given_values(self, values: Sequence[Member], counted: list[int]) -> dict[int, Taken]:
        """Of the values a table is built with, by position, those whose references it can take over: each a slot
        nothing reads after, which no other of them is."""
        given: dict[int, Taken] = {}
        for i in counted:
            value = values[i]
            assert isinstance(value, ir.Value), "a constant counts no reference"
            taken = self.take(value)
            if taken is not None:
                given[i] = taken
        slots = Counter(taken.c for taken in given.values())
        return {i: taken for i, taken in given.items() if slots[taken.c] == 1}

    def give_up_all(self, given: Iterable[Taken]) -> None:
        for taken in given:
            self.give_up(taken)

    def constructor_refs(self, arranged: Layout, positions: list[int]) -> str:
        """The data naming the slots of the values at these positions of a constructor that may hold references."""
        if not positions:
            return "NULL"
        plan = tuple(sorted(arranged.reference(arranged.slots[i]) for i in positions))
        if plan not in self.cart.constructor_refs:
            p = len(self.cart.constructor_refs)
            self.cart.constructor_refs[plan] = p
            self.cart.layouts.append(f"static const uint8_t LR{p}[] = {{{', '.join(map(str, plan))}}};")
        return f"LR{self.cart.constructor_refs[plan]}"

    def write_fields(self, fields: str, values: Sequence[Member]) -> None:
        """Writes a constructor's values into the fields it starts with: constants all copied from the cart's
        data, numbers alone as their fix32 words and strings alone as their handles."""
        constants = [self.constant_of(value) for value in values if self.is_constant(value)]
        if len(values) < CONSTANT_DATA_LEAST or len(constants) < len(values):
            for i, value in enumerate(values):
                self.emit(f"{fields}[{i}] = {self.value_c(value)};")
            return
        numbers = [c for c in constants if isinstance(c, int) and not isinstance(c, bool)]
        if len(numbers) == len(constants):
            data = self.cart.static_data("int32_t", tuple(f"(int32_t)0x{c & 0xFFFFFFFF:08x}" for c in numbers))
            self.emit(f"rt_values_from_nums({fields}, {data}, {len(values)});")
            return
        strings = [c for c in constants if isinstance(c, bytes)]
        if len(strings) == len(constants):
            data = self.cart.static_data("uint16_t", tuple(str(self.cart.const_str(c)) for c in strings))
            self.emit(f"rt_values_from_strs({fields}, {data}, {len(values)});")
            return
        data = self.cart.static_data("rt_value", tuple(self.value_c(value) for value in values))
        self.emit(f"memcpy({fields}, {data}, sizeof({data}));")

    def write_elements(self, elements: str, kept: Kept, values: Sequence[Member], converted: dict[int, str]) -> None:
        """Writes a positional constructor's values as an array part of an unboxed kind keeps them, constants all
        copied from the cart's data, and those in converted as the C there gives them."""
        kind = kept.kind
        constants = [self.constant_of(value) for value in values if self.is_constant(value)]
        if len(values) >= CONSTANT_DATA_LEAST and len(constants) == len(values):
            if kind == SlotKind.NUMBER:
                numbers = [c for c in constants if isinstance(c, int) and not isinstance(c, bool)]
                assert len(numbers) == len(constants), "an array of numbers built of other constants"
                data = self.cart.static_data("int32_t", tuple(f"(int32_t)0x{c & 0xFFFFFFFF:08x}" for c in numbers))
                self.emit(f"memcpy({elements}, {data}, sizeof({data}));")
                return
            if kind.facts.handle == Handle.STR:
                strings = [c for c in constants if c is None or isinstance(c, bytes)]
                assert len(strings) == len(constants), "an array of string handles built of other constants"
                # a handle is its string's index plus one, and nil's is 0
                data = self.cart.static_data("uint16_t", tuple("0" if c is None else str(self.cart.const_str(c) + 1)
                                                               for c in strings))
                self.emit(f"memcpy({elements}, {data}, sizeof({data}));")
                return
        for i, value in enumerate(values):
            if i in converted:
                self.emit(f"RT_SLOT({elements}, {kind.facts.repr.c_type}, {kind.facts.repr.unboxed_size * i}) = {converted[i]};")
                continue
            self.store_unboxed(elements, Placement(kept, str(kind.facts.repr.unboxed_size * i), 0), value)

    def construct_array(self, result: ir.Value, allocate: ir.Allocate[ir.Lowered], values: Sequence[Member],
                        checked: list[int]) -> None:
        storage = self.storage_target(allocate.storage)
        slot = self.slot()
        target = self.slot_ref(slot)
        self.expect_empty(target)
        elements = self.new_label("f")
        kept = self.cart.array_kind(allocate.source.expression)
        kind = kept.kind
        # rt_array_begin's length covers every element, which hold what the memory held before until written: an
        # error converting a handle among them would leave the table to be freed over handles never written and
        # without the references taken after them, so those conversions come first
        converted: dict[int, str] = {}
        if kind.facts.repr == SlotRepr.HANDLE and kept.is_reference:
            for i, value in enumerate(values):
                proof, c = self.proof(kept, value)
                if proof != Proof.UNPROVEN:
                    continue
                converted[i] = self.new_label("h")
                self.declare(CType.HANDLE, converted[i], shape_handle(kept, c))
        if storage is None:
            begin = f"rt_array_new({len(values)}, {kind.c}, {kept.counting.c}, &{target})"
        else:
            held = self.cart.frame_table(allocate.source.expression, None, frozenset())
            begin = f"rt_array_begin({len(values)}, {kind.c}, {kept.counting.c}, {storage}, {held.value}, &{target})"
        if kind == SlotKind.BOXED:
            self.declare(CType.VALUES, elements, f"(rt_value*){begin}")
            self.write_fields(elements, values)
            for i in checked:
                self.emit(f"rt_incref({elements}[{i}]);")
        else:
            self.declare(CType.ELEMENTS, elements, begin)
            self.write_elements(elements, kept, values, converted)
            if kept.is_reference:
                for i in checked:
                    self.emit(f"rt_incref({self.value_c(values[i])});")
        last = self.type_of(values[-1])
        if last == NONE or last & NIL:
            self.emit(f"rt_array_trim({target});")
        self.keep_sizes(allocate, target)
        self.values[result] = Emitted(Repr.VALUE, target, owned=slot)
        self.pin(result)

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

    def compute(self, op: ir.Compute[ir.Lowered]) -> None:
        operator, inputs, result = op.operator.value, op.inputs, op.result
        t = self.flow.get(result)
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
        if operator in BITWISE_FIX32 and len(inputs) == 2:
            x, y = self.number_c(inputs[0]), self.number_c(inputs[1])
            self.define_number(result, f"fix32_{BITWISE_FIX32[operator]}(fix32_from_bits({x}), fix32_from_bits({y})).bits")
            return
        if operator == "~":
            self.define_number(result, f"rt_std_bnot({self.value_c(inputs[0])})")
            return
        # a metamethod can give a number too, so only operands that can't run one take the numeric path
        numeric = t == NUM and not self.flow.operation_facts[operation_key(op)].invokes
        if operator == "-" and len(inputs) == 1 and numeric:
            self.define_number(result, f"rt_nneg({self.number_c(inputs[0])})")
            return
        if operator in DIVISION_FIX32 and numeric and type(divisor := self.flow.constants.get(inputs[1])) is int:
            # written out, a division by a constant reduces to shifts and masks; by anything else it is rt_ndiv's
            # (and the others') one copy, as dividing 48 bits and pico-8's clamping are too much to repeat
            x, y = self.number_c(inputs[0]), f"((int32_t)0x{divisor & 0xFFFFFFFF:08x})"
            self.define_number(result, f"fix32_{DIVISION_FIX32[operator]}(fix32_from_bits({x}), fix32_from_bits({y})).bits")
            return
        if operator in ARITH_C and len(inputs) == 2 and numeric:
            x, y = self.number_c(inputs[0]), self.number_c(inputs[1])
            self.define_number(result, f"rt_n{ARITH_C[operator]}({x}, {y})")
            return
        self.operator_into(op, self.result_slot(result))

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
            self.free_slots.append(item.owned)
            item.owned = None
        return truth

    def set_metatable(self, op: ir.SetMetatable[ir.Lowered]) -> None:
        result, owner, metatable = op.result, op.owner, op.metatable
        # setmetatable gives back the table it was given, so only a result something reads takes a reference
        if result not in self.uses:
            self.store_metatable(op, self.value_c(owner))
            return
        taken = self.take(owner)
        if taken is None and not self.puts_metatable(op):
            self.define_owned(result, f"rt_std_setmetatable({self.value_c(owner)}, {self.value_c(metatable)})")
            return
        if taken is None:
            self.store_metatable(op, self.value_c(owner))
            slot = self.slot()
            self.fill_copy(self.slot_ref(slot), self.value_c(owner), self.ownership[owner])
            self.values[result] = Emitted(Repr.VALUE, self.slot_ref(slot), owned=slot)
            return
        self.store_metatable(op, taken.c)
        slot = self.slot()
        self.fill(self.slot_ref(slot), taken.c)
        self.give_up(taken)
        self.values[result] = Emitted(Repr.VALUE, self.slot_ref(slot), owned=slot)

    def puts_metatable(self, op: ir.SetMetatable[ir.Lowered]) -> bool:
        """Whether a setmetatable gives a table just built, which has none, a metatable that is a table of the heap
        or nil: nothing it checks can fail and there is nothing to release, so the metatable goes straight in."""
        meta = self.flow.shape(op.metatable)
        return id(op) in self.first_metatables and only(self.flow.get(op.metatable), TAB | NIL) \
            and not meta.unknown and not any(site in self.cart.fields.framed for site in meta.sites)

    def store_metatable(self, op: ir.SetMetatable[ir.Lowered], table: str) -> None:
        """Sets the metatable of a table, given as its C, as rt_setmetatable puts it there where puts_metatable."""
        if not self.puts_metatable(op):
            self.emit(f"rt_setmetatable({table}, {self.value_c(op.metatable)});")
            return
        heap = not any(site in self.cart.fields.framed for site in self.flow.shape(op.owner).sites)
        struct = f"rt_heap_table_of(&TV, {table})" if heap else f"rt_table_of(&TV, {table})"
        self.emit(f"rt_meta_put({struct}, {self.value_c(op.metatable)});")

    def append(self, op: ir.Append[ir.Lowered]) -> None:
        # add() picks its form by how many arguments it really gets, which a trailing call decides
        count = self.argument_count(op.arguments) if op.arguments is not None else ResultCount(2 + (op.position is not None))
        if count.value is None or op.arguments is not None and op.arguments.tail in self.expanded:
            assert op.arguments is not None, "only a trailing call leaves how many arguments add gets unknown"
            self.prepare_tail(op.arguments)
            array = self.arguments_array(op.arguments)
            self.emit(f"(void)rt_std_add_args({array}, {self.arguments_count(op.arguments)});")
            self.finish_tail(op, op.arguments)
            return
        if count.value >= 3:
            assert op.position is not None, "add given three arguments is given a position"
            if self.flow.get(op.position) != NIL:
                self.emit(f"(void)rt_std_insert({self.value_c(op.owner)}, {self.value_c(op.value)}, {self.value_c(op.position)});")
                return
        self.append_value(op.owner, op.value)

    def append_value(self, owner: ir.Value, value: ir.Value) -> None:
        """add(owner, value), straight into the array part when every table owner can be keeps one kind there."""
        o = self.value_c(owner)
        kept = self.written_elements(owner, TAB | NIL)
        # a value nothing reads after gives the array its reference rather than lending it one to copy
        taken = self.take(value) if kept is not None and kept.is_reference else None
        match None if kept is None else kept.kind:
            case None:
                self.emit(f"(void)rt_std_add({o}, {self.value_c(value)});")
            case SlotKind.BOXED if taken is not None:
                self.emit(f"rt_append_boxed_owned({o}, {taken.c});")
            case SlotKind.BOXED:
                self.emit(f"rt_append_boxed({o}, {self.value_c(value)});")
            case SlotKind.NUMBER:
                self.emit(f"rt_append_number({o}, {self.stored_number(value)});")
            case SlotKind.TRUTH:
                self.emit(f"rt_append_truth({o}, {self.value_c(value)});")
            case handle if taken is not None:
                self.emit(f"rt_append_handle_owned({o}, {handle.c}, {taken.c});")
            case handle:
                assert handle.facts.repr == SlotRepr.HANDLE, handle
                self.emit(f"rt_append_handle({o}, {handle.c}, {self.value_c(value)});")
        if taken is not None:
            self.give_up(taken)

    def append_results(self, owner: ir.Value, start: int, bundle: ir.Value) -> None:
        if isinstance(self.definitions_of(bundle), ir.Variadic) and self.flow.count(bundle).value is None:
            self.expand(bundle, None)
        if bundle in self.expanded:
            array, count, _ = self.expanded[bundle]
            self.emit(f"rt_table_setlist({self.value_c(owner)}, {start}, {array}, {count});")
            self.end_expansion(bundle)
            return
        items = self.items(bundle)
        if items and self.cart.keeps_sizes(self.allocation(owner).source.expression):
            self.emit(f"rt_table_listed({self.value_c(owner)}, {start + len(items) - 1});")
        for i, item in enumerate(items):
            self.emit(f"rt_rawset({self.value_c(owner)}, RT_INT({start + i}), {self.value_of(item)});")

    def random(self, result: ir.Value, owner: ir.Value) -> None:
        if rnd_picks(self.flow.get(owner)):
            self.define_owned(result, f"rt_std_rnd({self.value_c(owner)})")
        elif self.is_num(owner):
            self.define_number(result, f"rt_rnd_limit({self.number_c(owner)})")
        elif owner in self.flow.constants:
            bits = self.cart.evaluator.number(self.flow.constants[owner], 0)
            self.define_number(result, f"rt_rnd_limit((int32_t)0x{bits & 0xFFFFFFFF:08x})")
        else:
            self.define_number(result, f"rt_std_rnd_number({self.value_c(owner)})")

    def closure(self, result: ir.Value, captures: tuple[ir.CaptureValue | ir.CaptureCell, ...], function: int) -> None:
        from .codegen import CodegenError
        info = self.res_function(function)
        c_name = self.cart.function_name(info)
        slot = self.slot()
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
                if taken is not None and all(taken.c != other.c for other in given):
                    self.emit(f"{c}->up[{i}].v = {taken.c};")
                    given.append(taken)
                    continue
                value = self.value_c(capture.value)
                self.emit(f"{c}->up[{i}].v = {value};")
                ownership = self.ownership[capture.value]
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

    def held_by(self, binding: Binding | ir.Cell) -> str:
        """What a variable holding a table holds, read where no load of it is."""
        if self.is_local_binding(binding):
            kind, name = self.binding_c(binding)
            match kind:
                case "slot" | "param":
                    return name
                case "box":
                    return f"{name}->v"
                case "element":
                    return self.value_of(self.values[self.element_values[binding]])
            raise AssertionError(f"a table held by a {kind} local")
        match binding:
            case UpvalueRef(var, index):
                return f"self->up[{index}].box->v" if var.boxed else f"self->up[{index}].v"
            case GlobalRef(name):
                return f"G[{self.cart.global_index(name)}]"
        raise AssertionError(f"unhandled binding {binding!r}")

    # ---- results of calls and varargs ----

    def wanted(self, op: ir.Call[ir.Lowered]) -> ResultCount:
        bundle = self.bundles[op.result]
        if bundle.consumer is not None:
            return self.flow.count(op.result)
        return ResultCount(bundle.picks)

    def items(self, bundle: ir.Value) -> list[Emitted]:
        if bundle not in self.bundles:
            # a builtin lowered to its own operation gives exactly its one value
            return [self.values[bundle]]
        if isinstance(self.definitions_of(bundle), ir.Variadic):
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

    def pick(self, result: ir.Value, bundle: ir.Value, index: int) -> None:
        source = self.definitions_of(bundle)
        if bundle not in self.bundles:
            e = self.values[bundle]
            if index == 0:
                self.define(result, e.repr, CReference(e.c),
                            Validity.ALWAYS if e.owned is not None else e.validity, e.source, e.pinned)
            else:
                self.values[result] = Emitted(Repr.SCALAR, "RT_NIL_V")
            return
        if bundle in self.expanded:
            array, count, fixed = self.expanded[bundle]
            # the expansion is freed once its consumer has run
            self.define(result, Repr.VALUE, CExpression(f"rt_arg({array}, {count}, {fixed + index})"), Validity.MUTABLE, bundle)
            return
        if isinstance(source, ir.Variadic):
            self.values[result] = self.vararg(index)
            return
        items = self.items(bundle)
        if index >= len(items):
            self.values[result] = Emitted(Repr.SCALAR, "RT_NIL_V")
            return
        item = items[index]
        # the only pick of a result, next to the call, takes its reference; any other reads it from the call
        claims = self.pick_counts.get((bundle, index)) == 1 and self.bundles[bundle].consumer is None \
            and self.definitions[bundle][0] == self.definitions[result][0]
        picked = Emitted(item.repr, item.c, owned=item.owned if claims else None,
                         validity=item.validity if item.owned is None else Validity.ALWAYS, source=item.source,
                         pinned=item.pinned)
        if claims:
            item.owned = None
        if picked.repr == Repr.VALUE and self.ownership[result] == Ownership.SCALAR:
            picked.repr = Repr.SCALAR
        if picked.owned is None:
            self.define(result, picked.repr, CReference(picked.c), picked.validity, picked.source, picked.pinned)
        else:
            self.values[result] = picked

    def release_bundle(self, bundle: ir.Value) -> None:
        local = self.block_local(bundle)
        for item in self.bundle_items.get(bundle, []):
            if item.owned is not None:
                self.emit(f"rt_release(&{self.slot_ref(item.owned)});")
                if local:
                    self.free_slots.append(item.owned)
                    item.owned = None

    def arguments_array(self, arguments: ir.Arguments) -> str:
        prefix = [self.value_c(v) for v in arguments.prefix]
        tail = arguments.tail
        if tail is not None and tail in self.expanded:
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
        if arguments.tail is not None and arguments.tail in self.expanded:
            return self.expanded[arguments.tail][1]
        return str(len(arguments.prefix) + (len(self.items(arguments.tail)) if arguments.tail is not None else 0))

    def value_of(self, item: Emitted) -> str:
        if item.repr == Repr.NUMBER:
            return f"RT_NUM_BITS({item.c})"
        if item.repr == Repr.BOOLEAN:
            return f"RT_BOOL_V({item.c})"
        return item.c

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
        fixed = self.bundles[bundle].fixed
        array, count, inline = self.expansion(fixed, f"{fixed} + RT_EXPAND_INLINE")
        self.declare_expansion(CType.COUNT, count)
        source = self.definitions_of(bundle)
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
        if tail is not None and isinstance(self.definitions_of(tail), ir.Variadic) and tail not in self.expanded:
            self.expand(tail, None)

    def finish_tail(self, op: Node, arguments: ir.Arguments) -> None:
        tail = arguments.tail
        if tail is not None and tail in self.expanded and self.bundles[tail].consumer is op:
            self.end_expansion(tail)

    # ---- calls ----

    def call(self, op: ir.Call[ir.Lowered]) -> None:
        wanted = self.wanted(op).value
        bundle = self.bundles[op.result]
        if id(op) in self.returning_calls and self.can_suspend(op):
            self.resumable_tail_call(op)
            self.tail_calls.add(op.result)
            return
        if id(op) in self.joined_numbers:
            self.joined_number(op, wanted)
            return
        if wanted is None:
            if self.returns_straight(bundle.consumer):
                self.tail_call(op)
                return
            optional = self.optional_result(op)
            if optional is not None:
                self.pass_optional(op.result, optional)
                return
            self.expand(op.result, lambda out, nout: self.call_into(op, out, nout))
            return
        # storage planned for the one result can only be passed through the native entry, and the values past it
        # are nil
        dispatch = self.cart.dispatches[self.info.index].get(op.result)
        if dispatch is not None and (wanted <= 1 or op.result_storage != ir.HEAP_STORAGE):
            self.bundle_items[op.result] = self.dispatched_call(op, dispatch, wanted)
            return
        if wanted <= 1 or op.result_storage != ir.HEAP_STORAGE:
            native = self.native_call(op)
            if native is not None:
                self.bundle_items[op.result] = [native] if wanted >= 1 or native.owned is not None else []
                return
        if wanted > 1 and self.takes_results_packed(bundle.consumer):
            # results in fixed slots would each be copied into the consumer's array and released after, C that
            # grows with their count; expanded, they move into the array, which the consumer releases at once
            if self.returns_straight(bundle.consumer):
                self.tail_call(op)
                return
            self.expand(op.result, lambda out, nout: self.call_into(op, out, nout))
            return
        if wanted == 0:
            self.call_into(op, "NULL", "0")
            return
        if wanted == 1:
            target = self.result_slot_item()
            self.call_into(op, f"&{target.c}", "1")
            self.bundle_items[op.result] = [target]
            return
        base = self.nslots
        self.nslots += wanted
        self.call_into(op, f"&{self.slot_ref(base)}", str(wanted))
        self.bundle_items[op.result] = [Emitted(Repr.VALUE, self.slot_ref(base + i), owned=base + i) for i in range(wanted)]

    def returns_straight(self, consumer: Optional[Node]) -> bool:
        """Whether a consumer returns a call's results, and nothing before them, from this function's generic entry."""
        return isinstance(consumer, ir.Return) and not consumer.values.prefix and self.native_entry is None

    def tail_call(self, op: ir.Call[ir.Lowered]) -> None:
        # a tail call writes straight into our caller's result slots
        self.call_into(op, "out", "nout")
        self.tail_calls.add(op.result)

    def takes_results_packed(self, consumer: Optional[Node]) -> bool:
        """Whether a consumer of a call's results takes them all as one array of arguments, which an expansion
        can be: a call's or add()'s trailing arguments, a constructor's list, or what a function returns. A native
        entry of this function returns only the first value, read where it is."""
        match consumer:
            case None:
                return False
            case ir.Return():
                return self.native_entry is None
            case ir.Call() | ir.Append() | ir.AppendResults():
                return True
        raise AssertionError(f"a call's results consumed by {consumer!r}")

    def dispatched_call(self, op: ir.Call[ir.Lowered] | ir.Compute[ir.Lowered], dispatch: "Dispatch",
                        wanted: int) -> list[Emitted]:
        """A call through a value, or an operator calling its metamethod, made straight to what it can reach
        (codegen's Dispatch): to its one target, or to the one of several whose closure the value is, or to an
        operator's when its operand is a table, and through the dynamic call or the runtime's operator otherwise.
        What it gives: its one item, or none when nothing wants it."""
        callee = self.dispatched_callee(op, dispatch)
        captures = any(isinstance(target, int) and self.res_function(target).upvalues for target in dispatch.targets)
        held = None
        if captures and isinstance(op, ir.Call) and isinstance(op.target, ir.Method) and self.method_disturbed(op) is not None:
            # the method may replace itself in its receiver while it runs, and its captures are its closure's
            held = self.new_label("m")
            self.declare(CType.VALUE, held, callee)
            self.emit(f"rt_incref({held});")
            callee = held
        if not dispatch.tested:
            closure = f"rt_closure_get({callee})" if callee is not None else None
            item = self.dispatch_target(op, dispatch.targets[0], closure, wanted)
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
        for i, target in enumerate(dispatch.targets):
            last = i == len(dispatch.targets) - 1 and not dispatch.guarded
            lead = "" if i == 0 else "else "
            if isinstance(op, ir.Compute):
                test = self.handler_test(op, dispatch)
            else:
                assert value is not None, "a call telling its targets apart has the closure it tests"
                test = self.identity_test(target, value, closure)
            self.emit(f"{lead}{{" if last else f"{lead}if ({test}) {{")
            item = self.dispatch_target(op, target, closure, wanted)
            if out is not None:
                self.take_item(out, item)
            elif item.owned is not None:
                # a result nothing wants, which the branches can't each hand on
                self.emit(f"rt_release(&{item.c});")
                self.free_slots.append(item.owned)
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
            return self.result_slot_item() if wanted >= 1 else None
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

    def method_disturbed(self, op: ir.Call[ir.Lowered]) -> Optional[Disturbance]:
        """Why a method call can free the closure it found before the method returns, if it can."""
        assert isinstance(op.target, ir.Method)
        receiver = op.arguments.prefix[0]
        writes = self.cart.table_writes
        sites = self.cart.read_sites(writes.sites(self.function.index, receiver))
        return self.disturbs(op, FieldSource(receiver, frozenset({op.target.name}) | METATABLE_KEYS | {b"__index"}, sites))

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
            case ir.Method(name):
                method = self.named_read(op.arguments.prefix[0], name)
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
                        closure: Optional[str], wanted: int) -> Emitted:
        """One target of a dispatched call called with its arguments: a cart function through its native entry,
        a builtin through the entry a call naming it would take."""
        if isinstance(target, int):
            item = self.native_call(op, ir.Direct(target), closure)
            assert item is not None, "a dispatched function's native entry fits the call"
            return item
        item = self.native_call(op, ir.Builtin(target))
        if item is not None:
            return item
        arguments = known_passed(op)
        self.prepare_tail(arguments)
        args, n = self.arguments_array(arguments), self.arguments_count(arguments)
        symbol = self.cart.builtin_symbol(target)
        if wanted == 0:
            self.emit(f"{symbol}(NULL, 0, {args}, {n});")
            item = Emitted(Repr.SCALAR, "RT_NIL_V")
        else:
            item = self.result_slot_item()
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
            self.free_slots.append(item.owned)
            item.owned = None
            return
        self.emit(f"{out.c} = {self.value_of(item)};")

    def joined_number(self, op: ir.Call[ir.Lowered], wanted: Optional[int]) -> None:
        from .codegen import ReturnKind
        parts = self.joined_numbers[id(op)]
        array = self.new_label("cat")
        self.array(array, str(len(parts)), tuple(self.value_c(v) for v in parts))
        item = self.native_result(ReturnKind.SCALAR, f"rt_tonum_joined({array}, {len(parts)})", op.result)
        if wanted is None:
            self.pass_optional(op.result, item)
            return
        self.bundle_items[op.result] = [item] if wanted >= 1 else []

    def optional_result(self, op: ir.Call[ir.Lowered]) -> Optional[Emitted]:
        """The call through a native entry whose nil stands for no result, made, if it has one."""
        from .codegen import NATIVE_BUILTINS
        if not isinstance(op.target, ir.Builtin) or op.target.name in self.cart.direct \
                or op.target.name not in NATIVE_BUILTINS:
            return None
        native = self.flow.fitting_entry(NATIVE_BUILTINS[op.target.name], op.arguments)
        if native is None or not native.entry.nil_for_none:
            return None
        item = self.native_call(op)
        assert item is not None, "a fitting native entry made no call"
        return item

    def pass_optional(self, bundle: ir.Value, item: Emitted) -> None:
        """Hands on a call's one value or none, which its nil stands for: as the value to a positional entry, which
        reads a missing argument as nil, and expanded to anything else."""
        if item.owned is None and self.takes_missing_as_nil(self.bundles[bundle].consumer, bundle):
            self.bundle_items[bundle] = [item]
            self.value_tails.add(bundle)
            return
        self.expand_optional(bundle, item)

    def takes_missing_as_nil(self, consumer: Optional[Node], bundle: ir.Value) -> bool:
        """Whether the call consuming `bundle` as its tail goes through a builtin's positional entry taking no
        numbers, where a nil argument and a missing one are the same."""
        from .codegen import NATIVE_BUILTINS, ArgumentLayout
        if not isinstance(consumer, ir.Call) or consumer.arguments.tail != bundle or not isinstance(consumer.target, ir.Builtin):
            return False
        wanted = self.wanted(consumer).value
        if wanted is None or wanted > 1 or consumer.result_storage != ir.HEAP_STORAGE:
            return False
        name = consumer.target.name
        if name in self.cart.direct:
            found = self.flow.direct_entry(name, consumer.arguments)
        elif name in NATIVE_BUILTINS:
            found = self.flow.fitting_entry(NATIVE_BUILTINS[name], consumer.arguments)
        else:
            return False
        if found is None:
            return False
        entry = found.entry
        return entry.layout == ArgumentLayout.POSITIONAL and not entry.vararg and entry.words is None \
            and not entry.storage and NUM not in entry.params and not entry.counted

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

    def result_slot_item(self) -> Emitted:
        slot = self.slot()
        return Emitted(Repr.VALUE, self.slot_ref(slot), owned=slot)

    def call_into(self, op: ir.Call[ir.Lowered], out: str, nout: str) -> None:
        self.prepare_tail(op.arguments)
        match op.target:
            case ir.Method(name):
                key = f"RT_CONST_STR({self.cart.const_str(name)})"
                # the receiver goes first in the arguments, which are then the method's own
                if op.arguments.tail is not None and op.arguments.tail in self.expanded:
                    array, count, fixed = self.expanded[op.arguments.tail]
                    for i, value in enumerate(op.arguments.prefix):
                        self.emit(f"{array}[{i}] = {self.value_c(value)};")
                    args, n = array, count
                else:
                    args, n = self.arguments_array(op.arguments), self.arguments_count(op.arguments)
                # a resumed call finds its callee again, which only the runtime's lookup may do
                method = None if self.resumable else self.named_read(op.arguments.prefix[0], name)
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

    def calls_returned(self) -> frozenset[int]:
        """The calls whose function returns straight after them what they gave, or never gets past them: a call
        known to give nothing that the function returns nothing after (at its end, say) gives what it would have."""
        def emits(op: ir.Operation[ir.Lowered]) -> bool:
            # as operation() leaves out
            unused = isinstance(op, (ir.Load, ir.Pick, ir.Alias, ir.Closure, ir.Constant)) and op.result not in self.uses
            return not (unused or isinstance(op, ir.Line))

        def ending(block: ir.Block[ir.Lowered]) -> ir.Jump | ir.Branch | ir.Return | ir.Unreachable:
            while isinstance(block.end, ir.Jump):
                following = self.blocks[block.end.target]
                if any(map(emits, following.operations)):
                    return block.end
                block = following
            return block.end

        found = set()
        for block in self.function.blocks:
            last = next(filter(emits, reversed(block.operations)), None)
            if not isinstance(last, ir.Call):
                continue
            match ending(block):
                case ir.Unreachable():
                    found.add(id(last))
                case ir.Return(values) if values == ir.Arguments((), last.result):
                    found.add(id(last))
                case ir.Return(values) if values == ir.Arguments(()) and self.flow.count(last.result).value == 0:
                    found.add(id(last))
        return frozenset(found)

    def can_suspend(self, op: ir.Call[ir.Lowered]) -> bool:
        match op.target:
            case ir.Method() | ir.Indirect():
                return True
            case ir.Direct(function):
                return function in self.cart.resumable
        return False

    def resumable_tail_call(self, op: ir.Call[ir.Lowered]) -> None:
        """`return f(...)` that can suspend, which leaves this function's frame before f starts as Lua's tail call
        would: f's frame takes its place in the coroutine, so a coroutine whose functions hand on to each other
        this way, as a game's modes do, keeps one frame for them rather than one more each time."""
        self.prepare_tail(op.arguments)
        arguments = op.arguments
        if arguments.tail is not None and arguments.tail in self.expanded:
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

    def native_call(self, op: ir.Call[ir.Lowered] | ir.Compute[ir.Lowered],
                    target: Optional[ir.Direct | ir.Indirect | ir.Method | ir.Builtin] = None,
                    closure: Optional[str] = None) -> Optional[Emitted]:
        """The call made through a native entry or straight to numeric code, if it has one: its single result
        (an empty item for calls that give none). A call through a value, or an operator calling its metamethod,
        names the target it reaches, and the C of the closure whose captures that takes."""
        from .codegen import NATIVE_BUILTINS, ArgumentLayout
        arguments = known_passed(op)
        if target is None:
            assert isinstance(op, ir.Call), "an operator names the target its dispatch reaches"
            target = op.target
        numeric = self.numeric_call(op) if isinstance(op, ir.Call) else None
        if numeric is not None:
            return numeric
        storage = None
        match target:
            case ir.Direct(function):
                storage = self.storage_target(op.result_storage)
                entry = self.cart.native_functions.get(function)
                if entry is None:
                    assert storage is None, "planned storage call has no native entry"
                    return None
                symbol = self.cart.function_name(self.res_function(function)) + "_" + entry.result.value[1]
            case ir.Builtin(name) if name in self.cart.direct:
                direct = self.flow.direct_entry(name, arguments)
                if direct is None:
                    return None
                symbol, entry = direct.symbol, direct.entry
            case ir.Builtin(name) if name in NATIVE_BUILTINS:
                native = self.flow.fitting_entry(NATIVE_BUILTINS[name], arguments)
                if native is None:
                    return None
                symbol, entry = native.symbol, native.entry
                if name == "getmetatable" and op.result in self.flow.unprotected:
                    symbol = "rt_raw_getmetatable"
            case _:
                return None
        tail = arguments.tail
        tail_source = self.definitions_of(tail) if tail is not None else None
        forward_varargs = entry.vararg and isinstance(tail_source, ir.Variadic) and len(arguments.prefix) == len(entry.params)
        count = ResultCount(0) if tail is None else ResultCount(1) if tail in self.value_tails else self.flow.count(tail)
        input_types = self.flow.arguments(arguments, max(len(entry.params), len(arguments.prefix)))
        known = len(arguments.prefix) + (count.value if count.value is not None else 0)
        if entry.layout == ArgumentLayout.POSITIONAL:
            for i, t in enumerate(entry.params):
                if t != NUM:
                    continue
                if i >= known and count.value is not None or i >= len(arguments.prefix) and count.value is None:
                    if i < len(entry.params) - len(entry.defaults):
                        assert storage is None, "planned storage call has a missing numeric argument"
                        return None
                elif input_types[i] != NUM:
                    assert storage is None, "planned storage call has an unproven numeric argument"
                    return None
        expanded = tail is not None and tail in self.expanded
        if expanded and entry.words is not None:
            # words read one by one would be C for each result; the generic entry takes the expansion as it is
            assert storage is None, "planned storage call has an entry taking words"
            return None
        args = [storage or "NULL"] if entry.storage else []
        if entry.captures:
            assert isinstance(target, ir.Direct), "only a cart function's entry takes captures"
            args.append(closure if closure is not None else
                        f"rt_closure_get(G[{self.cart.global_index(self.cart.function_globals[target.function])}])")
        if entry.layout == ArgumentLayout.PACKED or expanded or (count.value is None and not forward_varargs):
            if tail is not None and count.value is None and not expanded:
                if isinstance(tail_source, ir.Variadic):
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
        result = self.native_result(entry.result, call, op.result)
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

    def argument_count(self, arguments: ir.Arguments) -> ResultCount:
        return arguments.count(self.flow.count(arguments.tail) if arguments.tail is not None else ResultCount(0))

    def native_result(self, kind: "ReturnKind", call: str, value: ir.Value) -> Emitted:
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
        slot = self.slot()
        self.fill(self.slot_ref(slot), call)
        return Emitted(Repr.VALUE, self.slot_ref(slot), owned=slot)

    def numeric_call(self, op: ir.Call[ir.Lowered]) -> Optional[Emitted]:
        if not isinstance(op.target, ir.Builtin) or op.arguments.tail is not None:
            return None
        name = op.target.name
        if name in NUMERIC and NUMERIC[name].fix32 is not None:
            symbol, arity, fixed = NUMERIC[name].fix32, NUMERIC[name].arity, True
        elif name in ("min", "max", "mid"):
            symbol, arity, fixed = name, NUMERIC[name].arity, False
        else:
            return None
        values = op.arguments.prefix
        if len(values) != arity or any(not self.is_num(v) for v in values):
            return None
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

    def borrowed_loop(self, state: ir.Value) -> bool:
        step = next((op for block in self.function.blocks for op in block.operations
                     if isinstance(op, ir.IteratorNext) and op.state == state), None)
        if step is None or step.loop not in self.cart.borrowed_loops:
            return False
        # the loop variable has to be the one lending the element
        for block in self.function.blocks:
            for op in block.operations:
                if isinstance(op, ir.Store) and self.kinds.get(op.binding) == "element":
                    source = self.definitions_of(op.value)
                    if isinstance(source, ir.Pick) and source.bundle == step.result:
                        return True
        return False

    def called_loop(self, state: ir.Value) -> CalledLoop:
        found = self.iterators[state]
        assert isinstance(found, CalledLoop), "a loop that neither all() nor a walk steps calls what it was given"
        return found

    def iterator_state(self, op: ir.IteratorState[ir.Lowered]) -> None:
        state: IteratorSlots
        if op.called is not None:
            # calling nil errors before the arguments are looked at, with the message the dynamic call gives
            called = self.value_c(op.called)
            self.emit(f"if ({called}.tag == RT_NIL) rt_call(NULL, 0, {called}, NULL, 0);")
        if op.kind == ir.IteratorKind.ALL:
            table = self.slot()
            self.permanent.add(table)
            self.fill_copy(self.slot_ref(table), self.value_c(op.table), self.ownership[op.table])
            self.emit(f"rt_all_check({self.slot_ref(table)});")
            walked = self.walked(op.table)
            if walked == Walked.TABLES:
                self.reserve(op.result, self.walk_length(self.slot_ref(table)))
            else:
                self.reserve(op.result, f"rt_all_length({self.slot_ref(table)})")
            cursor = self.new_label("cursor", persistent=True)
            self.declare(CType.NUMBER, cursor, "1")
            borrowed = walked == Walked.TABLES and self.borrowed_loop(op.result)
            elements = self.walked_elements(op.table)
            last = None
            if not borrowed and walked != Walked.STRINGS:
                last = self.slot()
                self.permanent.add(last)
                self.expect_empty(self.slot_ref(last))
            state = AllLoop(table, cursor, walked, borrowed, elements, last)
        elif op.result in self.walks:
            table = self.slot()
            self.permanent.add(table)
            self.fill_copy(self.slot_ref(table), self.value_c(op.table), self.ownership[op.table])
            self.emit(f"{WALK_CHECKS[op.kind]}({self.slot_ref(table)});")
            self.reserve(op.result, self.walk_length(self.slot_ref(table)))
            cursor = self.new_label("cursor", persistent=True)
            self.declare(CType.NUMBER, cursor, "0")
            last = None
            # an ipairs step finds its place from its cursor alone
            if self.walks[op.result] == WalkStep.COUNTED and op.kind.visit == ir.Visit.ENTRIES:
                last = self.slot()
                self.permanent.add(last)
                self.expect_empty(self.slot_ref(last))
            state = WalkLoop(table, cursor, last)
        else:
            base = self.nslots
            self.nslots += 3
            self.permanent.update({base, base + 1, base + 2})
            builtin = "pairs" if op.kind == ir.IteratorKind.PAIRS else "ipairs"
            array = self.new_label("a")
            self.array(array, "1", (self.value_c(op.table),))
            self.emit(f"{self.cart.builtin_symbol(builtin)}(&{self.slot_ref(base)}, 3, {array}, 1);")
            state = CalledLoop(base)
        self.iterators[op.result] = state

    def walked(self, iterated: ir.Value) -> Walked:
        t = self.flow.get(iterated)
        if not t & STR:
            return Walked.TABLES
        return Walked.STRINGS if only(t, STR | NIL) else Walked.EITHER

    @staticmethod
    def walk_length(table: str) -> str:
        """How many elements a checked table walked by all() or ipairs has, nil walking as none."""
        return f"({table}.tag == RT_NIL ? 0 : rt_rawlen({table}))"

    def iterator_next(self, op: ir.IteratorNext[ir.Lowered]) -> None:
        state = self.iterators[op.state]
        wanted = max(self.bundles[op.result].picks, 1)
        if isinstance(state, AllLoop):
            table = self.slot_ref(state.table)
            if state.walked == Walked.STRINGS:
                slot = self.slot()
                self.fill(self.slot_ref(slot), f"rt_all_next_string({table}, &{state.cursor})")
                self.bundle_items[op.result] = [Emitted(Repr.VALUE, self.slot_ref(slot), owned=slot)]
                return
            element = self.new_label("e", op.result)
            if state.borrowed:
                step = self.all_step("rt_all_next_borrowed", state.elements, (table, f"&{state.cursor}"))
            else:
                assert state.last is not None, "an all() step that lends no element keeps one"
                # lent from the reference the step keeps of it to find its place again, which keeps it alive
                # through a body removing it from the table until the next step
                step = self.all_step("rt_all_next", state.elements,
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
        results = self.nslots
        self.nslots += wanted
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
        slot = self.slot()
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
        slot = self.slot()
        self.expect_empty(self.slot_ref(slot))
        self.declare(CType.VALUE, key, f"rt_ipairs_next({table}, {cursor}, &{self.slot_ref(slot)})")
        self.bundle_items[op.result] = [Emitted(Repr.VALUE, key),
                                        Emitted(Repr.VALUE, self.slot_ref(slot), owned=slot)]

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
        if tail is not None and isinstance(self.definitions_of(tail), ir.Variadic) and tail not in self.expanded:
            self.prepare_tail(values)
        array, count = self.arguments_array(values), self.arguments_count(values)
        if array == "NULL":
            self.emit("rt_return(out, nout, NULL, 0);")
        else:
            self.emit(f"rt_return(out, nout, {array}, {count});")
        if tail is not None and tail in self.expanded:
            self.end_expansion(tail)
        return set()

    def first_value(self, values: ir.Arguments) -> Optional[Emitted]:
        if values.prefix:
            return self.values[values.prefix[0]]
        if values.tail is None:
            return None
        if values.tail in self.expanded:
            array, count, fixed = self.expanded[values.tail]
            return Emitted(Repr.VALUE, f"rt_arg({array}, {count}, 0)")
        if isinstance(self.definitions_of(values.tail), ir.Variadic):
            return self.vararg(0)
        items = self.items(values.tail)
        return items[0] if items else Emitted(Repr.SCALAR, "RT_NIL_V")

    def item_number(self, item: Emitted) -> str:
        return item.c if item.repr == Repr.NUMBER else f"{self.value_of(item)}.num.bits"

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
