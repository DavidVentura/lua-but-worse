from dataclasses import dataclass, field
from enum import Enum, auto
from types import MappingProxyType
from typing import TYPE_CHECKING, Container, Iterable, Mapping

from . import ir
from .definitions import Definitions
from .flow_facts import FunctionFacts
from .lattice import ANY, FUN, NONE, SCALAR, STR, Body, only
from .resolve import LocalRef
from .slots import Counts
from .valueflow import AbstractValue, EmptyIterator, Fn, Native, Num, Primitive, Str, Table, ValueFlow, kind

if TYPE_CHECKING:
    from .bindings import Live


class Lifetime(Enum):
    IMMORTAL = auto()
    MAY_BE_COUNTED = auto()
    # a table that may be built in a frame's storage, whose count a trusted build doesn't keep, or be pinned among
    # counted ones: only a test of its tag knows whether there is a count to change
    MAY_BE_UNCOUNTED = auto()


class Ownership(Enum):
    SCALAR = auto()
    IMMORTAL_REFERENCE = auto()
    COUNTED_REFERENCE = auto()
    MAYBE_COUNTED = auto()

def lifetime_of(values: frozenset[AbstractValue], captured_functions: frozenset[int],
                framed: Container[int], pinned: Container[int], made_texts: Container[bytes]) -> Lifetime:
    if not values:
        return Lifetime.MAY_BE_COUNTED
    if any(isinstance(value, Table) and value.site in framed for value in values):
        return Lifetime.MAY_BE_UNCOUNTED
    if all(immortal(value, captured_functions, pinned, made_texts) for value in values):
        return Lifetime.IMMORTAL
    if any(isinstance(value, Table) and value.site in pinned for value in values):
        return Lifetime.MAY_BE_UNCOUNTED
    return Lifetime.MAY_BE_COUNTED


def immortal(value: AbstractValue, captured_functions: frozenset[int], pinned: Container[int],
             made_texts: Container[bytes]) -> bool:
    """Whether a value is never counted: a scalar, a constant string, a builtin, a function without upvalues or a
    pinned table."""
    # the solve can know the text of a string the cart's code makes as it runs (ValueFlow.made_texts), which is
    # counted unless the cart registered the same text as a constant
    if isinstance(value, Str):
        return value.value not in made_texts
    if isinstance(value, (Primitive, Num, Native, EmptyIterator)):
        return value != Primitive.STRING
    if isinstance(value, Fn):
        return value.function not in captured_functions
    return isinstance(value, Table) and value.site in pinned


def classify(types: int, lifetime: Lifetime) -> Ownership:
    if types < NONE or types & ~ANY:
        raise ValueError("invalid type mask")
    if not isinstance(lifetime, Lifetime):
        raise TypeError("invalid lifetime")
    if types == NONE:
        return Ownership.MAYBE_COUNTED
    if only(types, SCALAR):
        return Ownership.SCALAR
    if lifetime == Lifetime.IMMORTAL:
        return Ownership.IMMORTAL_REFERENCE
    # a string or function may be pinned, which only its tag says, so testing it saves a call for those
    if not types & (SCALAR | STR | FUN) and lifetime != Lifetime.MAY_BE_UNCOUNTED:
        return Ownership.COUNTED_REFERENCE
    return Ownership.MAYBE_COUNTED


def counts(values: frozenset[AbstractValue], captured_functions: frozenset[int], framed: Container[int],
           pinned: Container[int], made_texts: Container[bytes]) -> Counts:
    """Whether the values other than nil a slot can hold may count references, may not, or both, each as the value
    alone would be owned: a slot's kind takes this from here, so it never disagrees with the ownership of a value
    stored into it."""
    result = Counts(0)
    for value in values:
        if value == Primitive.NIL:
            continue
        lifetime = lifetime_of(frozenset((value,)), captured_functions, framed, pinned, made_texts)
        match classify(kind(value), lifetime):
            case Ownership.SCALAR | Ownership.IMMORTAL_REFERENCE:
                result |= Counts.UNCOUNTED
            case Ownership.COUNTED_REFERENCE:
                result |= Counts.COUNTED
            case Ownership.MAYBE_COUNTED:
                result |= Counts.COUNTED | Counts.UNCOUNTED
    return result


@dataclass(frozen=True)
class Lifetimes:
    """What decides whether a value of the cart counts references beyond the value itself (lifetime_of)."""
    captured_functions: frozenset[int]
    framed: Container[int]
    pinned: Container[int]
    made_texts: Container[bytes]
    # what owned and counts found, by what they were asked of: a cart's functions and slots ask them of the same sets
    # over and over, every escaped value of a kind in each set that can hold them
    found_owned: dict[tuple[int, frozenset[AbstractValue]], Ownership] = field(default_factory=dict, compare=False,
                                                                                repr=False)
    found_counts: dict[frozenset[AbstractValue], Counts] = field(default_factory=dict, compare=False, repr=False)

    def owned(self, types: int, candidates: frozenset[AbstractValue]) -> Ownership:
        """How a reference with these types to one of candidates is owned."""
        found = self.found_owned.get((types, candidates))
        if found is None:
            held = frozenset(v for v in candidates if kind(v) & types)
            found = self.found_owned[types, candidates] = classify(types, lifetime_of(
                held, self.captured_functions, self.framed, self.pinned, self.made_texts))
        return found

    def counts(self, values: frozenset[AbstractValue]) -> Counts:
        """counts of values."""
        found = self.found_counts.get(values)
        if found is None:
            found = self.found_counts[values] = counts(values, self.captured_functions, self.framed, self.pinned,
                                                       self.made_texts)
        return found


@dataclass(frozen=True)
class Ownerships:
    # by value a function's reachable operations give, how a reference to it is owned
    values: Mapping[ir.Value, Ownership]
    # by local of the function, how a reference it holds is owned
    locals: Mapping[LocalRef, Ownership]

    def of_binding(self, binding: "Live") -> Ownership:
        if not isinstance(binding, LocalRef):
            return classify(ANY, Lifetime.MAY_BE_COUNTED)
        return self.locals[binding]


def ownerships(function: ir.Function[ir.Lowered], facts: FunctionFacts, flow: ValueFlow, body: Body,
               defined: Definitions, locals: Iterable[LocalRef | ir.Cell], lifetimes: Lifetimes) -> Ownerships:
    """How each value and local of a function owns its references: by its types, and the lifetime of every
    candidate of the solve it can hold that has one of those types."""
    values = {value: lifetimes.owned(facts.get(value), flow.body_value(function.index, body, value))
              for value in defined.at}
    held = {binding: lifetimes.owned(facts.var_types.get(id(binding.var), ANY), flow.variable(binding.var))
            for binding in locals if isinstance(binding, LocalRef)}
    return Ownerships(MappingProxyType(values), MappingProxyType(held))
