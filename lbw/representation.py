"""How the emitted code holds each value of a function: as fix32 bits, a C bool, an rt_value that never holds a
reference, or one that may, and whether it is defined into a slot of the frame's own that holds its reference. Decided
in program order, as the emitter defines them: a call's route through a native entry or numeric code reads how its
arguments are held (callplan.route), and what a value is held as reads the route of the call that gave it."""
from dataclasses import dataclass
from enum import Enum, auto
from types import MappingProxyType
from typing import TYPE_CHECKING, AbstractSet, Callable, Mapping, Optional

from . import access, ir
from .bindings import BindingKind, Bindings, is_local
from .borrows import Borrows
from .builtin_facts import rnd_picks
from .callplan import CallPlan, Dispatched, EntryRoute, Expanded, Fixed, Handing, JoinedNumber, NativeFirst, \
    NativeRoute, NumericRoute, OptionalValue, ResumableTail, Routing, TailCall, route
from .calls import Invocation, known_passed
from .definitions import Definitions
from .fieldcode import FieldCode, Form, Guard, Reach, element_form
from .flow_facts import FunctionFacts, operation_key
from .idioms import Idioms
from .lattice import NIL, NUM, SCALAR, TAB, only
from .ownership import Ownership, Ownerships
from .resolve import Binding, FunctionInfo, GlobalRef, HeaderRef, LocalRef, UpvalueRef
from .slots import Elements, read_elements
from .uses import UNUSED_SKIPPED, Bundle, Uses
from .writes import AppendForm, append_form
from .walks import AllWalk, CalledWalk, IteratorPlan, TableWalk, Walked, WalkStep

if TYPE_CHECKING:
    from .codegen import Dispatch, ReturnKind


class Repr(Enum):
    NUMBER = auto()     # int32_t fixed-point bits
    BOOLEAN = auto()    # a C bool truth value
    SCALAR = auto()     # an rt_value that never holds a reference
    VALUE = auto()      # an rt_value that may hold one


@dataclass(frozen=True)
class Representation:
    repr: Repr
    # defined into a slot of the frame's own, which holds its reference
    owned: bool = False


BORROWED_VALUE = Representation(Repr.VALUE)
OWNED_VALUE = Representation(Repr.VALUE, owned=True)
PLAIN_SCALAR = Representation(Repr.SCALAR)


@dataclass(frozen=True)
class Representations:
    # by value the emitter defines
    values: Mapping[ir.Value, Representation]
    # by bundle of a call or a loop step, the items it gives, as many as it makes
    items: Mapping[ir.Value, tuple[Representation, ...]]
    # by call, the native entry or numeric code it is made through, where its plan lets it be
    routes: Mapping[ir.Value, NativeRoute]
    # by dispatched call or operator, how each target of its dispatch is called: through the route, or through the
    # builtin's generic entry where None
    targets: Mapping[ir.Value, tuple[Optional[NativeRoute], ...]]
    # the values emitted as fix32 bits
    numbers: frozenset[ir.Value]
    # the calls whose results are expanded into an array
    expanded: frozenset[ir.Value]
    # the varargs expanded into an array by what takes every one of them
    expanded_varargs: frozenset[ir.Value]
    # the values that are numbers: those emitted as fix32 bits, and those the solve found only numbers for
    numeric: frozenset[ir.Value]
    # by read of a constant string key, and by call of a method, the read through the tables' layouts, where they
    # are all known and have one
    reads: Mapping[ir.Value, access.Read]

    def is_number(self, value: ir.Value) -> bool:
        return value in self.numbers

    def is_expanded(self, bundle: ir.Value) -> bool:
        return bundle in self.expanded or bundle in self.expanded_varargs

    def is_numeric(self, value: ir.Value) -> bool:
        assert value in self.values, "a value the emitter defines"
        return value in self.numeric


@dataclass(frozen=True)
class CartReads:
    """What deciding how values are held reads of the cart."""
    fields: FieldCode
    tables: access.Tables
    elements_read: Callable[[frozenset[int]], Elements]
    # the cart's globals the analyses know, read from their slot
    globals: AbstractSet[str]
    is_builtin: Callable[[str], bool]
    dispatches: Mapping[ir.Value, "Dispatch"]
    routing: Routing


def constant_repr(value: ir.ConstantValue) -> Repr:
    if type(value) is int:
        return Repr.NUMBER
    return Repr.VALUE if isinstance(value, bytes) else Repr.SCALAR


def returned(kind: "ReturnKind") -> Representation:
    """How the result of a native entry giving kind is held."""
    from .codegen import ReturnKind
    match kind:
        case ReturnKind.NONE | ReturnKind.SCALAR:
            return PLAIN_SCALAR
        case ReturnKind.NUMBER:
            return Representation(Repr.NUMBER)
        case ReturnKind.BOOLEAN:
            return Representation(Repr.BOOLEAN)
    return OWNED_VALUE


def routed(found: NativeRoute) -> Representation:
    if isinstance(found, EntryRoute):
        return returned(found.entry.result)
    return Representation(Repr.NUMBER)


def guard(facts: FunctionFacts, owner: ir.Value) -> Guard:
    types = facts.get(owner)
    return Guard.NONE if only(types, TAB) else Guard.ERROR if only(types, TAB | NIL) else Guard.LOOKUP


ARITHMETIC = {"+", "-", "*", "/", "\\", "%", "^"}
BITWISE = {"&", "|", "^^", "<<", ">>", ">>>", "<<>", ">><"}
DIVISION = {"/", "\\", "%"}
COMPARE = {"<", "<=", ">", ">=", "==", "!="}


class _Representer:
    def __init__(self, function: ir.Function[ir.Lowered], info: FunctionInfo, facts: FunctionFacts,
                 defined: Definitions, used: Uses,
                 bundles: Mapping[ir.Value, Bundle], held: Bindings, owners: Ownerships, borrows: Borrows,
                 idioms: Idioms, walks: Mapping[ir.Value, WalkStep], loops: Mapping[ir.Value, IteratorPlan],
                 calls: Mapping[ir.Value, CallPlan], returns: Optional["ReturnKind"], cart: CartReads):
        self.function = function
        self.info = info
        self.facts = facts
        self.defined = defined
        self.used = used
        self.bundles = bundles
        self.held = held
        self.owners = owners
        self.borrows = borrows
        self.idioms = idioms
        self.walks = walks
        self.loops = loops
        self.calls = calls
        self.returns = returns
        self.cart = cart
        self.values: dict[ir.Value, Representation] = {}
        self.items: dict[ir.Value, tuple[Representation, ...]] = {}
        self.routes: dict[ir.Value, NativeRoute] = {}
        self.targets: dict[ir.Value, tuple[Optional[NativeRoute], ...]] = {}
        self.numbers: set[ir.Value] = set()
        self.reads: dict[ir.Value, access.Read] = {}
        # the bundles whose results are expanded, and those of calls handing on their one value or nil
        self.expanded: set[ir.Value] = set()
        self.one_values: set[ir.Value] = set()
        # by element local, the value last stored to it, which a load of it is
        self.element_values: dict[LocalRef | ir.Cell, ir.Value] = {}
        self.params = {binding: i for i, binding in enumerate(function.params)}

    def set(self, value: ir.Value, representation: Representation) -> None:
        self.values[value] = representation
        if representation.repr == Repr.NUMBER:
            self.numbers.add(value)

    def is_num(self, value: ir.Value) -> bool:
        return value in self.numbers or only(self.facts.get(value), NUM)

    def define(self, value: ir.Value, repr: Repr) -> None:
        """A value read where something else holds it, or computed into a C local: one never holding a reference is
        a scalar, and one that something before its last use can free takes its own reference (a snapshot)."""
        if repr == Repr.VALUE and self.owners.values[value] == Ownership.SCALAR:
            repr = Repr.SCALAR
        self.set(value, Representation(repr, owned=repr == Repr.VALUE and value in self.borrows.snapshots))

    def define_owned(self, value: ir.Value) -> None:
        """A value made with its own reference, held in a slot of its own unless it never holds one."""
        self.set(value, PLAIN_SCALAR if self.owners.values[value] == Ownership.SCALAR else OWNED_VALUE)

    def handing(self, op: Invocation[ir.Lowered]) -> Handing:
        tail = known_passed(op).tail
        if tail in self.expanded:
            return Handing.EXPANDED
        if tail in self.one_values:
            return Handing.ONE_VALUE
        return Handing.COUNTED

    def route(self, op: Invocation[ir.Lowered], target: ir.Direct | ir.Indirect | ir.Method | ir.Builtin) \
            -> Optional[NativeRoute]:
        return route(op, target, self.cart.routing, self.handing(op), self.numbers)

    def run(self) -> Representations:
        for block in self.function.blocks:
            for op in block.operations:
                if not isinstance(op, ir.Phi):
                    continue
                t = self.facts.get(op.result)
                self.set(op.result, Representation(Repr.NUMBER) if t == NUM else PLAIN_SCALAR if only(t, SCALAR)
                         else OWNED_VALUE)
        for block in self.function.blocks:
            for op in block.operations:
                self.operation(op)
        return Representations(MappingProxyType(self.values), MappingProxyType(self.items),
                               MappingProxyType(self.routes), MappingProxyType(self.targets), frozenset(self.numbers),
                               frozenset(self.expanded), self.expanded_varargs(),
                               frozenset(value for value in self.values if self.is_num(value)),
                               MappingProxyType(self.reads))

    def expanded_varargs(self) -> frozenset[ir.Value]:
        """The varargs whose consumer takes them as an array: every consumer but a native entry passed them one by
        one or handed them as they are, a native body's return, which gives only the first, and add() or a
        constructor's list given as many as the flow found."""
        found = set()
        for block in self.function.blocks:
            for op in block.operations:
                if not isinstance(op, ir.Variadic):
                    continue
                consumer = self.bundles[op.result].consumer
                match consumer:
                    case None:
                        continue
                    case ir.Call(result):
                        expands = self.call_expands(result)
                    case ir.Return():
                        expands = self.returns is None
                    case ir.Append():
                        expands = append_form(consumer, self.facts, self.expanded) == AppendForm.ARGUMENTS
                    case ir.AppendResults():
                        expands = self.facts.count(op.result).value is None
                    case _:
                        raise AssertionError(f"varargs taken by {consumer!r}")
                if expands:
                    found.add(op.result)
        return frozenset(found)

    def call_expands(self, call: ir.Value) -> bool:
        """Whether a call passing the varargs last passes them as an array: through anything but a native entry,
        or through one reading its arguments from an array that the flow knows no count for."""
        match self.calls[call]:
            case OptionalValue():
                route: Optional[NativeRoute] = self.routes[call]
            case NativeFirst():
                route = self.routes.get(call)
            case Dispatched():
                route = self.targets[call][0]
            case _:
                return True
        if isinstance(route, NumericRoute):
            return False
        return route is None or route.packed and route.count.value is None

    def operation(self, op: ir.Operation[ir.Lowered]) -> None:
        if isinstance(op, UNUSED_SKIPPED) and op.result not in self.used:
            return
        key = operation_key(op)
        if key in self.idioms.data_runs:
            # those something after the run reads come out owned
            for table in self.idioms.data_runs[key].tables:
                if table.result in self.used:
                    self.set(table.result, OWNED_VALUE)
            return
        if key in self.idioms.folded or isinstance(op, ir.Store) and key in self.idioms.appends:
            return
        match op:
            case ir.Constant(result, value):
                self.set(result, Representation(constant_repr(value)))
            case ir.Load(result, binding):
                self.load(result, binding)
            case ir.Store(binding, value) if is_local(binding, self.info) \
                    and self.held.kind(binding) == BindingKind.ELEMENT:
                self.element_values[binding] = value
            # a table of a layout or of positional values is built where its last store is
            case ir.Allocate(result, keys=keys, grown=grown) if keys or op.positional or grown:
                self.set(result, OWNED_VALUE)
            case ir.Allocate(result):
                self.define_owned(result)
            case ir.LoadIndex(result, owner, key_value, mode):
                self.load_index(result, owner, key_value, mode)
            case ir.Compute():
                self.compute(op)
            case ir.ReadMemory(result):
                self.define_owned(result)
            case ir.Alias(result, value):
                self.define(result, self.values[value].repr)
            case ir.Random(result, owner):
                if rnd_picks(self.facts.get(owner)):
                    self.define_owned(result)
                else:
                    self.set(result, Representation(Repr.NUMBER))
            case ir.SetMetatable(result) if result in self.used:
                self.set(result, OWNED_VALUE)
            case ir.Pick(result, bundle, index):
                self.pick(result, bundle, index)
            case ir.Closure(result):
                self.set(result, OWNED_VALUE)
            case ir.Call():
                self.call(op)
            case ir.IteratorControl(result, _, state):
                # the triple's slots hold their references until the loop ends
                self.set(result, PLAIN_SCALAR if state in self.walks else BORROWED_VALUE)
            case ir.IteratorNext():
                self.iterator_next(op)
            case ir.CallsSelf(result):
                self.set(result, Representation(Repr.BOOLEAN))
            case ir.NumericNext(_, value, valid):
                self.set(valid, Representation(Repr.BOOLEAN))
                self.set(value, Representation(Repr.NUMBER))

    def load(self, result: ir.Value, binding: Binding | ir.Cell) -> None:
        if is_local(binding, self.info):
            kind = self.held.kind(binding)
            if kind is None and isinstance(binding, LocalRef) and binding in self.params:
                kind = BindingKind.PARAM if not binding.var.reassigned else BindingKind.SLOT
            match kind:
                case BindingKind.NUM:
                    self.define(result, Repr.NUMBER)
                case BindingKind.SCALAR:
                    self.define(result, Repr.SCALAR)
                case BindingKind.ELEMENT:
                    self.set(result, Representation(self.values[self.element_values[binding]].repr))
                case _:
                    self.define(result, Repr.VALUE)
            return
        match binding:
            case GlobalRef(name) if name != "_ENV" and name not in self.cart.globals and self.cart.is_builtin(name):
                self.set(result, OWNED_VALUE)
            case HeaderRef():
                self.set(result, OWNED_VALUE)
            case UpvalueRef() | GlobalRef():
                self.define(result, Repr.VALUE)
            case _:
                raise AssertionError(f"unhandled binding {binding!r}")

    def load_index(self, result: ir.Value, owner: ir.Value, key: ir.Value, mode: ir.IndexMode) -> None:
        if mode == ir.IndexMode.RAW:
            self.define_owned(result)
            return
        planned = self.named_read(result, owner, self.facts.constants.get(key))
        if planned is not None:
            form = self.cart.fields.read_form(planned, guard(self.facts, owner))
            self.define(result, Repr.NUMBER if form == Form.NUMBER else Repr.VALUE)
            return
        if not self.is_num(key):
            self.define(result, Repr.VALUE)
            return
        kind = read_elements(self.facts.shape(owner), self.facts.get(owner), self.cart.elements_read)
        if kind is None:
            self.define(result, Repr.VALUE)
            return
        reach = Reach.WITHIN if result in self.facts.found_elements else Reach.TESTED
        form = element_form(kind, guard(self.facts, owner), reach)
        self.define(result, Repr.NUMBER if form == Form.NUMBER else Repr.VALUE)

    def named_read(self, result: ir.Value, owner: ir.Value, name: ir.ConstantValue) -> Optional[access.Read]:
        """The read of name from owner's tables, when they are all known and have layouts, planned for result."""
        shapes = self.facts.shape(owner)
        if not isinstance(name, bytes) or shapes.unknown or not self.facts.get(owner) & TAB:
            return None
        planned = access.read(shapes.sites, name, self.cart.tables)
        if planned is not None:
            self.reads[result] = planned
        return planned

    def compute(self, op: ir.Compute[ir.Lowered]) -> None:
        operator, inputs, result = op.operator.value, op.inputs, op.result
        dispatch = self.cart.dispatches.get(result)
        if dispatch is not None:
            item = self.dispatched(op, dispatch, 1)[0]
            self.set(result, Representation(Repr.BOOLEAN) if operator in COMPARE else item)
            return
        if operator == "not" or operator in COMPARE:
            self.set(result, Representation(Repr.BOOLEAN))
            return
        if operator in BITWISE and len(inputs) == 2 or operator == "~":
            self.set(result, Representation(Repr.NUMBER))
            return
        # a metamethod can give a number too, so only operands that can't run one take the numeric path
        numeric = self.facts.get(result) == NUM and not self.facts.operation_facts[operation_key(op)].invokes
        if numeric and (operator == "-" and len(inputs) == 1
                        or operator in DIVISION and type(self.facts.constants.get(inputs[1])) is int
                        or operator in ARITHMETIC and len(inputs) == 2):
            self.set(result, Representation(Repr.NUMBER))
            return
        self.define_owned(result)

    def dispatched(self, op: Invocation[ir.Lowered], dispatch: "Dispatch", wanted: int) -> tuple[Representation, ...]:
        """What a dispatched call or operator gives (backend's dispatched_call), with the routes of its targets."""
        routes: list[Optional[NativeRoute]] = []
        for target in dispatch.targets:
            if isinstance(target, int):
                found = self.route(op, ir.Direct(target))
                assert found is not None, "a dispatched function's native entry fits the call"
                routes.append(found)
            else:
                routes.append(self.route(op, ir.Builtin(target)))
        self.targets[op.result] = tuple(routes)
        if dispatch.tested:
            if isinstance(op, ir.Compute):
                if op.operator.value in COMPARE:
                    return (Representation(Repr.BOOLEAN),)
                self.define_owned(op.result)
                return (self.values[op.result],)
            return (OWNED_VALUE,) if wanted >= 1 else ()
        first = routes[0]
        item = routed(first) if first is not None else OWNED_VALUE if wanted >= 1 else PLAIN_SCALAR
        return (item,) if wanted >= 1 or item.owned else ()

    def call(self, op: ir.Call[ir.Lowered]) -> None:
        result = op.result
        if isinstance(op.target, ir.Method):
            self.named_read(result, op.arguments.prefix[0], op.target.name)
        match self.calls[result]:
            case ResumableTail() | TailCall() | Fixed(0):
                pass
            case JoinedNumber(None, True):
                self.items[result] = (PLAIN_SCALAR,)
                self.one_values.add(result)
            case JoinedNumber(None, False):
                self.expanded.add(result)
            case JoinedNumber(wanted, _):
                assert wanted is not None
                self.items[result] = (PLAIN_SCALAR,) if wanted >= 1 else ()
            case OptionalValue(as_value):
                found = self.route(op, op.target)
                assert found is not None, "a fitting native entry made no call"
                self.routes[result] = found
                if as_value:
                    item = routed(found)
                    assert not item.owned, "a value handed on as the one argument is owned by what gave it"
                    self.items[result] = (item,)
                    self.one_values.add(result)
                else:
                    self.expanded.add(result)
            case Expanded():
                self.expanded.add(result)
            case Dispatched(dispatch, wanted):
                self.items[result] = self.dispatched(op, dispatch, wanted)
            case NativeFirst(wanted, otherwise):
                found = self.route(op, op.target)
                if found is None:
                    self.unrouted(result, otherwise)
                    return
                self.routes[result] = found
                item = routed(found)
                self.items[result] = (item,) if wanted >= 1 or item.owned else ()
            case Fixed(wanted):
                self.items[result] = (OWNED_VALUE,) * wanted

    def unrouted(self, result: ir.Value, plan: TailCall | Expanded | Fixed) -> None:
        match plan:
            case Expanded():
                self.expanded.add(result)
            case Fixed(wanted) if wanted >= 1:
                self.items[result] = (OWNED_VALUE,) * wanted

    def iterator_next(self, op: ir.IteratorNext[ir.Lowered]) -> None:
        wanted = max(self.bundles[op.result].picks, 1)
        lent = self.walks.get(op.state) == WalkStep.LENT
        items: tuple[Representation, ...]
        match self.loops[op.state]:
            case AllWalk(walked=Walked.STRINGS):
                items = (OWNED_VALUE,)
            case AllWalk():
                items = (BORROWED_VALUE,)
            case TableWalk() if op.kind.visit == ir.Visit.SEQUENCE:
                items = (BORROWED_VALUE,) if wanted == 1 else (BORROWED_VALUE, BORROWED_VALUE) if lent \
                    else (BORROWED_VALUE, OWNED_VALUE)
            case TableWalk():
                items = (BORROWED_VALUE, BORROWED_VALUE)[:wanted] if lent else (BORROWED_VALUE,) if wanted == 1 \
                    else (BORROWED_VALUE, OWNED_VALUE)
            case CalledWalk():
                items = (OWNED_VALUE,) * wanted
        self.items[op.result] = items

    def pick(self, result: ir.Value, bundle: ir.Value, index: int) -> None:
        if bundle not in self.bundles:
            # a builtin lowered to its own operation gives exactly its one value
            if index == 0:
                self.define(result, self.values[bundle].repr)
            else:
                self.set(result, PLAIN_SCALAR)
            return
        if bundle in self.expanded:
            self.define(result, Repr.VALUE)
            return
        if isinstance(self.defined.operation(bundle), ir.Variadic):
            self.set(result, BORROWED_VALUE)
            return
        items = self.items.get(bundle, ())
        if index >= len(items):
            self.set(result, PLAIN_SCALAR)
            return
        item = items[index]
        repr = Repr.SCALAR if item.repr == Repr.VALUE and self.owners.values[result] == Ownership.SCALAR \
            else item.repr
        if item.owned and self.claims(result, bundle, index):
            self.set(result, Representation(repr, owned=True))
            return
        self.define(result, repr)

    def claims(self, result: ir.Value, bundle: ir.Value, index: int) -> bool:
        """Whether a pick takes its item's reference: the only pick of it, next to the call."""
        found = self.bundles[bundle]
        return found.pick_counts.get(index) == 1 and found.consumer is None \
            and self.defined[bundle].position.block == self.defined[result].position.block


def representations(function: ir.Function[ir.Lowered], info: FunctionInfo, facts: FunctionFacts,
                    defined: Definitions, used: Uses,
                    bundles: Mapping[ir.Value, Bundle], held: Bindings, owners: Ownerships, borrows: Borrows,
                    idioms: Idioms, walks: Mapping[ir.Value, WalkStep], loops: Mapping[ir.Value, IteratorPlan],
                    calls: Mapping[ir.Value, CallPlan], returns: Optional["ReturnKind"],
                    cart: CartReads) -> Representations:
    """How the emitted code holds each value of the function, and the routes of its calls that reads. A native
    entry of the function's body gives returns, None for a closure's body."""
    return _Representer(function, info, facts, defined, used, bundles, held, owners, borrows, idioms, walks, loops, calls,
                        returns, cart).run()
