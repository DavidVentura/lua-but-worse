from enum import Enum, auto
from typing import Container

from .lattice import ANY, FUN, NONE, SCALAR, STR, only
from .slots import Counts
from .valueflow import AbstractValue, Fn, Native, Num, Primitive, Str, Table, kind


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
                framed: Container[int], pinned: Container[int]) -> Lifetime:
    if not values:
        return Lifetime.MAY_BE_COUNTED
    if any(isinstance(value, Table) and value.site in framed for value in values):
        return Lifetime.MAY_BE_UNCOUNTED
    if all(immortal(value, captured_functions, pinned) for value in values):
        return Lifetime.IMMORTAL
    if any(isinstance(value, Table) and value.site in pinned for value in values):
        return Lifetime.MAY_BE_UNCOUNTED
    return Lifetime.MAY_BE_COUNTED


def immortal(value: AbstractValue, captured_functions: frozenset[int], pinned: Container[int]) -> bool:
    """Whether a value is never counted: a scalar, a constant string, a builtin, a function without upvalues or a
    pinned table."""
    if isinstance(value, (Primitive, Num, Str, Native)):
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
           pinned: Container[int]) -> Counts:
    """Whether the values other than nil a slot can hold may count references, may not, or both, each as the value
    alone would be owned: a slot's kind takes this from here, so it never disagrees with the ownership of a value
    stored into it."""
    result = Counts(0)
    for value in values:
        if value == Primitive.NIL:
            continue
        match classify(kind(value), lifetime_of(frozenset((value,)), captured_functions, framed, pinned)):
            case Ownership.SCALAR | Ownership.IMMORTAL_REFERENCE:
                result |= Counts.UNCOUNTED
            case Ownership.COUNTED_REFERENCE:
                result |= Counts.COUNTED
            case Ownership.MAYBE_COUNTED:
                result |= Counts.COUNTED | Counts.UNCOUNTED
    return result
