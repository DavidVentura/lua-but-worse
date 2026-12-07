from enum import Enum, auto

from .lattice import ANY, FUN, NONE, SCALAR, STR, only
from .valueflow import AbstractValue, Fn, Native, Primitive, Str, Table


class Lifetime(Enum):
    IMMORTAL = auto()
    MAY_BE_COUNTED = auto()
    # a table that may be built in a frame's storage, whose count a trusted build doesn't keep: only a test of its
    # tag knows whether there is a count to change
    MAY_BE_FRAMED = auto()


class Ownership(Enum):
    SCALAR = auto()
    IMMORTAL_REFERENCE = auto()
    COUNTED_REFERENCE = auto()
    MAYBE_COUNTED = auto()

def lifetime_of(values: frozenset[AbstractValue], captured_functions: frozenset[int],
                framed: frozenset[int]) -> Lifetime:
    if not values:
        return Lifetime.MAY_BE_COUNTED
    if any(isinstance(value, Table) and value.site in framed for value in values):
        return Lifetime.MAY_BE_FRAMED
    for value in values:
        if isinstance(value, (Primitive, Str, Native)) and value != Primitive.STRING:
            continue
        if isinstance(value, Fn) and value.function not in captured_functions:
            continue
        return Lifetime.MAY_BE_COUNTED
    return Lifetime.IMMORTAL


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
    if not types & (SCALAR | STR | FUN) and lifetime != Lifetime.MAY_BE_FRAMED:
        return Ownership.COUNTED_REFERENCE
    return Ownership.MAYBE_COUNTED
