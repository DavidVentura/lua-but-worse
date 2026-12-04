from dataclasses import dataclass
from enum import Enum, auto
from typing import Optional

from .builtin_facts import UNKNOWN


class CountState(Enum):
    UNRESOLVED = auto()
    UNKNOWN = auto()


@dataclass(frozen=True)
class ResultCount:
    value: int | CountState

    def __post_init__(self):
        if isinstance(self.value, int) and (isinstance(self.value, bool) or self.value < 0):
            raise ValueError("result count must be nonnegative")
        if not isinstance(self.value, (int, CountState)):
            raise TypeError("invalid result count")

    @classmethod
    def from_legacy(cls, count: Optional[int]) -> "ResultCount":
        if count is None:
            return cls(CountState.UNRESOLVED)
        if count == UNKNOWN:
            return cls(CountState.UNKNOWN)
        return cls(count)

    def to_legacy(self) -> Optional[int]:
        if self.value == CountState.UNRESOLVED:
            return None
        if self.value == CountState.UNKNOWN:
            return UNKNOWN
        return self.value

    def with_prefix(self, prefix: int) -> "ResultCount":
        if prefix < 0:
            raise ValueError("prefix count must be nonnegative")
        return ResultCount(prefix + self.value) if isinstance(self.value, int) else self

    def join(self, other: "ResultCount") -> "ResultCount":
        if self.value == CountState.UNRESOLVED:
            return other
        if other.value == CountState.UNRESOLVED or self == other:
            return self
        return ResultCount(CountState.UNKNOWN)

    def fits(self, minimum: int, maximum: Optional[int]) -> bool:
        if minimum < 0 or maximum is not None and maximum < minimum:
            raise ValueError("invalid result count bounds")
        if self.value == CountState.UNRESOLVED:
            raise ValueError("unresolved result count")
        if self.value == CountState.UNKNOWN:
            return minimum == 0 and maximum is None
        return self.value >= minimum and (maximum is None or self.value <= maximum)


class Position(Enum):
    PREFIX = auto()
    FIRST_TAIL = auto()
    FIRST_TAIL_OR_MISSING = auto()
    LATER_TAIL = auto()
    MISSING = auto()


def project(prefix_count: int, tail_count: ResultCount, index: int) -> Position:
    if prefix_count < 0 or index < 0:
        raise ValueError("position and prefix count must be nonnegative")
    if tail_count.value == CountState.UNRESOLVED:
        raise ValueError("unresolved result count")
    if index < prefix_count:
        return Position.PREFIX
    offset = index - prefix_count
    if tail_count.value == CountState.UNKNOWN:
        return Position.FIRST_TAIL_OR_MISSING if offset == 0 else Position.LATER_TAIL
    if offset >= tail_count.value:
        return Position.MISSING
    return Position.FIRST_TAIL if offset == 0 else Position.LATER_TAIL
