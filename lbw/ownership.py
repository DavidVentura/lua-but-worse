from enum import Enum, auto
from typing import Container

from .lattice import ANY, FUN, NONE, SCALAR, STR, only
from .valueflow import AbstractValue, Fn, Native, Primitive, Str, Table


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
    if isinstance(value, (Primitive, Str, Native)):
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
