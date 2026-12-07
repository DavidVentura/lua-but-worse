from dataclasses import dataclass
from enum import Enum, auto
from typing import Optional

@dataclass(frozen=True)
class ResultCount:
    value: Optional[int]

    def __post_init__(self) -> None:
        if isinstance(self.value, int) and (isinstance(self.value, bool) or self.value < 0):
            raise ValueError("result count must be nonnegative")
        if self.value is not None and not isinstance(self.value, int):
            raise TypeError("invalid result count")

    def with_prefix(self, prefix: int) -> "ResultCount":
        if prefix < 0:
            raise ValueError("prefix count must be nonnegative")
        return ResultCount(prefix + self.value) if isinstance(self.value, int) else self

    def join(self, other: "ResultCount") -> "ResultCount":
        return self if self == other else VARYING

    def fits(self, minimum: int, maximum: Optional[int]) -> bool:
        if minimum < 0 or maximum is not None and maximum < minimum:
            raise ValueError("invalid result count bounds")
        if self.value is None:
            return minimum == 0 and maximum is None
        return self.value >= minimum and (maximum is None or self.value <= maximum)


VARYING = ResultCount(None)


class Position(Enum):
    PREFIX = auto()
    FIRST_TAIL = auto()
    FIRST_TAIL_OR_MISSING = auto()
    LATER_TAIL = auto()
    MISSING = auto()


def project(prefix_count: int, tail_count: ResultCount, index: int) -> Position:
    if prefix_count < 0 or index < 0:
        raise ValueError("position and prefix count must be nonnegative")
    if index < prefix_count:
        return Position.PREFIX
    offset = index - prefix_count
    if tail_count.value is None:
        return Position.FIRST_TAIL_OR_MISSING if offset == 0 else Position.LATER_TAIL
    if offset >= tail_count.value:
        return Position.MISSING
    return Position.FIRST_TAIL if offset == 0 else Position.LATER_TAIL
