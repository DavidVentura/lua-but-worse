from enum import Enum, auto

from .lattice import ANY, NONE, SCALAR, only
from .valueflow import AbstractValue, Fn, Native, Primitive, Str


class Lifetime(Enum):
    IMMORTAL = auto()
    MAY_BE_COUNTED = auto()


class Retain(Enum):
    NONE = auto()
    REFERENCE = auto()
    CHECKED = auto()


class Release(Enum):
    CLEAR = auto()
    REFERENCE = auto()
    CHECKED = auto()


class Ownership(Enum):
    SCALAR = auto()
    IMMORTAL_REFERENCE = auto()
    COUNTED_REFERENCE = auto()
    MAYBE_COUNTED = auto()

    @property
    def retain(self) -> Retain:
        if self in (Ownership.SCALAR, Ownership.IMMORTAL_REFERENCE):
            return Retain.NONE
        return Retain.REFERENCE if self == Ownership.COUNTED_REFERENCE else Retain.CHECKED

    @property
    def release(self) -> Release:
        if self in (Ownership.SCALAR, Ownership.IMMORTAL_REFERENCE):
            return Release.CLEAR
        return Release.REFERENCE if self == Ownership.COUNTED_REFERENCE else Release.CHECKED


def lifetime_of(values: frozenset[AbstractValue], captured_functions: frozenset[int]) -> Lifetime:
    if not values:
        return Lifetime.MAY_BE_COUNTED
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
    if not types & SCALAR:
        return Ownership.COUNTED_REFERENCE
    return Ownership.MAYBE_COUNTED
