"""How each write the emitter makes goes, chosen from the facts alone: a store into a local or a global, a write by
key into a table's slot or element, add()'s append, and which of a constructor's values the table it builds holds
without a reference. The release plan reads these choices to know which writes hand the value's reference over."""
from dataclasses import dataclass
from enum import Enum, auto
from typing import AbstractSet, Callable, Mapping, Optional, Sequence

from . import access, ir
from .bindings import BindingKind, Bindings, Live, is_local
from .definitions import Definitions
from .fieldcode import FieldCode, Guard, Reach, WriteForm
from .flow_facts import FunctionFacts
from .frame_tables import whole_call
from .lattice import NIL, SCALAR, TAB, only
from .ownership import Ownership, Ownerships
from .resolve import Binding, FunctionInfo, GlobalRef, LocalRef, UpvalueRef
from .results import ResultCount
from .slots import Holds, Kept, Repr as SlotRepr, SlotKind, written_as

# how many of a table's references its release bits cover (rt.c)
RELEASE_SLOTS = 32


@dataclass(frozen=True)
class CartWrites:
    """What choosing how writes go reads of the cart."""
    fields: FieldCode
    tables: access.Tables
    # what the array part of a site's tables keeps its elements as in memory
    array_kind: Callable[[int], Kept]
    # by global the analyses know, its types
    globals: Mapping[str, int]
    # whether a constructor of a site can lend a key a value something else keeps alive for the table's life
    lendable: Callable[[int, bytes], bool]


class StoreForm(Enum):
    # nothing reads the local again
    SKIPPED = auto()
    # `s = s .. parts` appending the parts to the local's bytes (idioms.appends)
    APPEND = auto()
    NUM = auto()
    SCALAR = auto()
    ELEMENT = auto()
    BUILDER = auto()
    BOX = auto()
    SLOT = auto()
    # a local nothing live is in, released where it died, whose slot holds nothing
    EMPTY_SLOT = auto()
    UPVALUE = auto()
    ENV = auto()
    # a global that never holds a reference, so neither the old value nor the new one is counted
    GLOBAL_SCALAR = auto()
    GLOBAL = auto()

    @property
    def stores_slot(self) -> bool:
        """Whether the store moves or copies a reference into a slot, which takes the value's over where it dies."""
        return self in (StoreForm.SLOT, StoreForm.EMPTY_SLOT, StoreForm.GLOBAL)


def store_form(binding: Binding | ir.Cell, info: FunctionInfo, held: Bindings, params: AbstractSet[LocalRef],
               live_after: AbstractSet[Live], live_before: AbstractSet[Live], globals: Mapping[str, int]) -> StoreForm:
    if is_local(binding, info):
        kind = held.kind(binding)
        if kind in (BindingKind.SLOT, BindingKind.NUM, BindingKind.SCALAR, BindingKind.BUILDER) \
                and binding not in live_after:
            return StoreForm.SKIPPED
        if kind is None:
            assert not (isinstance(binding, LocalRef) and binding in params and not binding.var.reassigned), \
                "a parameter that is never reassigned was stored to"
            kind = BindingKind.SLOT
        match kind:
            case BindingKind.NUM:
                return StoreForm.NUM
            case BindingKind.SCALAR:
                return StoreForm.SCALAR
            case BindingKind.ELEMENT:
                return StoreForm.ELEMENT
            case BindingKind.BUILDER:
                return StoreForm.BUILDER
            case BindingKind.BOX:
                return StoreForm.BOX
            case BindingKind.PARAM:
                raise AssertionError("a parameter that is never reassigned was stored to")
        # a parameter's slot it shares may still hold the parameter
        return StoreForm.EMPTY_SLOT if binding not in live_before and binding not in params else StoreForm.SLOT
    match binding:
        case UpvalueRef():
            return StoreForm.UPVALUE
        case GlobalRef("_ENV"):
            return StoreForm.ENV
        case GlobalRef(name) if only(globals.get(name, 0), SCALAR):
            return StoreForm.GLOBAL_SCALAR
        case GlobalRef():
            return StoreForm.GLOBAL
    raise AssertionError(f"unhandled store {binding!r}")


def guard(facts: FunctionFacts, owner: ir.Value) -> Guard:
    types = facts.get(owner)
    return Guard.NONE if only(types, TAB) else Guard.ERROR if only(types, TAB | NIL) else Guard.LOOKUP


def written_elements(facts: FunctionFacts, owner: ir.Value, array_kind: Callable[[int], Kept],
                     values: Optional[int] = None) -> Optional[Kept]:
    """What a write of an element to the tables owner can be writes as, when every one's array part keeps one kind
    (slots.written_as); None for the generic access. A write of add() takes only a table or nil, as values says
    then: the other writes hand anything else to the generic access."""
    if values is not None and not only(facts.get(owner), values):
        return None
    shapes = facts.shape(owner)
    if shapes.unknown or not shapes.sites or not facts.get(owner) & TAB:
        return None
    return written_as([array_kind(site) for site in shapes.sites])


@dataclass(frozen=True)
class NamedWrite:
    """A write by a constant string key into slots, when the tables are all known and each has a slot for it."""
    write: access.Write
    form: WriteForm


@dataclass(frozen=True)
class ElementStore:
    """A write over an element proven there, where the array keeps what it replaces without a reference or as a
    value: the store itself, as nothing asks __newindex of a present key."""
    kept: Kept


@dataclass(frozen=True)
class ElementsSet:
    """A write by a number key into array parts that all keep one kind, which the runtime tests the key against."""
    kept: Kept


class GenericWrite(Enum):
    # by a number key, to tables whose array parts keep different kinds
    NUMBER_KEY = auto()
    ANY_KEY = auto()


IndexWrite = NamedWrite | ElementStore | ElementsSet | GenericWrite


def stores_element(kept: Kept, guard: Guard) -> bool:
    """Whether a write over an element proven there is the store itself."""
    if guard == Guard.LOOKUP:
        return False
    match kept.kind:
        case SlotKind.NUMBER | SlotKind.BOXED | SlotKind.TRUTH:
            return True
        case kind:
            return kind.facts.repr == SlotRepr.HANDLE and kept.holds == Holds.NEVER_COUNTED


def index_write(owner: ir.Value, key: ir.Value, reach: Reach, facts: FunctionFacts, is_num: Callable[[ir.Value], bool],
                cart: CartWrites) -> IndexWrite:
    """How a write of owner[key] that may ask __newindex goes."""
    name, shapes = facts.constants.get(key), facts.shape(owner)
    if isinstance(name, bytes) and not shapes.unknown and facts.get(owner) & TAB:
        planned = access.write(shapes.sites, name, cart.tables)
        if planned is not None:
            return NamedWrite(planned, cart.fields.write_form(planned))
    if not is_num(key):
        return GenericWrite.ANY_KEY
    kept = written_elements(facts, owner, cart.array_kind)
    if kept is None:
        return GenericWrite.NUMBER_KEY
    if reach == Reach.WITHIN and stores_element(kept, guard(facts, owner)):
        return ElementStore(kept)
    return ElementsSet(kept)


def index_write_takes(write: IndexWrite) -> bool:
    """Whether a write hands the table the value's reference where nothing reads it after."""
    match write:
        case NamedWrite(_, form):
            return form.puts
        case ElementStore(kept):
            return kept.kind == SlotKind.BOXED
    return False


class AppendForm(Enum):
    # add() given a trailing call's results, whose count picks its form
    ARGUMENTS = auto()
    # add(t, v, i) at a position that may not be nil
    INSERT = auto()
    VALUE = auto()


def append_form(op: ir.Append[ir.Lowered], facts: FunctionFacts, expanded: AbstractSet[ir.Value]) -> AppendForm:
    # add() picks its form by how many arguments it really gets, which a trailing call decides
    if op.arguments is not None:
        tail = op.arguments.tail
        count = op.arguments.count(facts.count(tail) if tail is not None else ResultCount(0))
    else:
        count = ResultCount(2 + (op.position is not None))
    if count.value is None or op.arguments is not None and op.arguments.tail in expanded:
        assert op.arguments is not None, "only a trailing call leaves how many arguments add gets unknown"
        return AppendForm.ARGUMENTS
    if count.value >= 3:
        assert op.position is not None, "add given three arguments is given a position"
        if facts.get(op.position) != NIL:
            return AppendForm.INSERT
    return AppendForm.VALUE


def puts_metatable(op: ir.SetMetatable[ir.Lowered], facts: FunctionFacts, first_metatables: AbstractSet[int],
                   cart: CartWrites) -> bool:
    """Whether a setmetatable gives a table just built, which has none, a metatable that is a table of the heap
    or nil: nothing it checks can fail and there is nothing to release, so the metatable goes straight in."""
    meta = facts.shape(op.metatable)
    return id(op) in first_metatables and only(facts.get(op.metatable), TAB | NIL) \
        and not meta.unknown and not any(site in cart.fields.framed for site in meta.sites)


def lent_fields(allocate: ir.Allocate[ir.Lowered], values: Sequence[Optional[ir.Value]], owners: Ownerships,
                defined: Definitions, held: Bindings, cart: CartWrites) -> frozenset[int]:
    """Of a constructor's values, by position, those a table in this frame's storage holds without a reference
    of its own: each kept alive for the whole call by something else, under a key nothing else writes, so the
    table neither takes a reference when built nor releases one when it dies. A value None is a constant."""
    if allocate.positional or not isinstance(allocate.storage, (ir.FrameStorage, ir.ArenaStorage)):
        return frozenset()
    arranged = cart.fields.arranged(allocate.keys + allocate.grown)
    # a table of more references than its release bits cover releases every one of them
    if arranged.references() > RELEASE_SLOTS:
        return frozenset()
    site = allocate.source.expression
    return frozenset(i for i, value in enumerate(values)
                     if value is not None
                     and owners.values[value] not in (Ownership.SCALAR, Ownership.IMMORTAL_REFERENCE)
                     and whole_call(defined.operation, held.kind, value)
                     and cart.lendable(site, allocate.keys[i]))


def counted_values(allocate: ir.Allocate[ir.Lowered], values: Sequence[Optional[ir.Value]], owners: Ownerships,
                   defined: Definitions, held: Bindings, cart: CartWrites) -> tuple[frozenset[int], tuple[int, ...]]:
    """Of a constructor's values, by position, those lent (lent_fields), and those the table takes a reference of,
    in order. A value None is a constant, which counts no reference."""
    lent = lent_fields(allocate, values, owners, defined, held, cart)
    counted = tuple(i for i, value in enumerate(values)
                    if value is not None and owners.values[value] not in (Ownership.SCALAR, Ownership.IMMORTAL_REFERENCE)
                    and i not in lent)
    return lent, counted

