from dataclasses import dataclass
from typing import Iterable
from . import ir
from .builtin_facts import Calls
from .lattice import TypeSummaries
from .resolve import GlobalRef, Var


@dataclass(frozen=True)
class Parameter:
    index: int


@dataclass(frozen=True)
class Reached:
    """A table reached through the fields of the one passed as parameter index."""
    index: int


@dataclass(frozen=True)
class GlobalTable:
    binding: GlobalRef


@dataclass(frozen=True)
class CapturedTable:
    var: Var


@dataclass(frozen=True)
class FreshTable:
    site: int


@dataclass(frozen=True)
class UnknownTable:
    pass


TableOrigin = Parameter | Reached | GlobalTable | CapturedTable | FreshTable | UnknownTable
Origins = frozenset[TableOrigin]
UNKNOWN_TABLE = UnknownTable()


@dataclass(frozen=True)
class Effects:
    global_reads: frozenset[GlobalRef] = frozenset()
    global_writes: frozenset[GlobalRef] = frozenset()
    captured_reads: frozenset[Var] = frozenset()
    captured_writes: frozenset[Var] = frozenset()
    table_reads: Origins = frozenset()
    table_writes: Origins = frozenset()
    # the writes among those that can reach integer keys, the part all() walks; a field write by name can't
    array_writes: Origins = frozenset()
    callbacks: bool = False
    suspends: bool = False
    unknown: bool = False
    external: bool = False
    allocates: bool = False
    may_error: bool = False

    @property
    def invalidates_all_bindings(self) -> bool:
        return self.callbacks or self.suspends or self.unknown

    @property
    def preserves_values(self) -> bool:
        return not (self.invalidates_all_bindings or self.global_writes or self.captured_writes
                    or any(not isinstance(origin, FreshTable) for origin in self.table_writes))

    def join(self, other: "Effects") -> "Effects":
        return Effects(
            global_reads=self.global_reads | other.global_reads, global_writes=self.global_writes | other.global_writes,
            captured_reads=self.captured_reads | other.captured_reads,
            captured_writes=self.captured_writes | other.captured_writes,
            table_reads=self.table_reads | other.table_reads, table_writes=self.table_writes | other.table_writes,
            array_writes=self.array_writes | other.array_writes,
            callbacks=self.callbacks or other.callbacks, suspends=self.suspends or other.suspends,
            unknown=self.unknown or other.unknown, external=self.external or other.external,
            allocates=self.allocates or other.allocates, may_error=self.may_error or other.may_error)

    @staticmethod
    def joined(effects: "Iterable[Effects]") -> "Effects":
        """The join of all of effects, each set gathered once: joining them one at a time copies what the ones
        before gave again at every step, and a call can reach hundreds of functions that each touch most tables."""
        gathered = GatheredEffects(Effects())
        for effect in effects:
            gathered.take(effect)
        return gathered.effects()


class GatheredEffects:
    """Effects gathered a part at a time, in sets that grow in place, telling what each part adds."""

    def __init__(self, start: Effects):
        self.global_reads = set(start.global_reads)
        self.global_writes = set(start.global_writes)
        self.captured_reads = set(start.captured_reads)
        self.captured_writes = set(start.captured_writes)
        self.table_reads = set(start.table_reads)
        self.table_writes = set(start.table_writes)
        self.array_writes = set(start.array_writes)
        self.callbacks, self.suspends, self.unknown = start.callbacks, start.suspends, start.unknown
        self.external, self.allocates, self.may_error = start.external, start.allocates, start.may_error

    def take(self, effect: Effects) -> None:
        self.global_reads.update(effect.global_reads)
        self.global_writes.update(effect.global_writes)
        self.captured_reads.update(effect.captured_reads)
        self.captured_writes.update(effect.captured_writes)
        self.table_reads.update(effect.table_reads)
        self.table_writes.update(effect.table_writes)
        self.array_writes.update(effect.array_writes)
        self.callbacks = self.callbacks or effect.callbacks
        self.suspends = self.suspends or effect.suspends
        self.unknown = self.unknown or effect.unknown
        self.external = self.external or effect.external
        self.allocates = self.allocates or effect.allocates
        self.may_error = self.may_error or effect.may_error

    def add(self, effect: Effects) -> "Effects | None":
        """Takes in effect, and gives what of it wasn't here, or None if all of it was."""
        gained = Effects(
            global_reads=effect.global_reads - self.global_reads,
            global_writes=effect.global_writes - self.global_writes,
            captured_reads=effect.captured_reads - self.captured_reads,
            captured_writes=effect.captured_writes - self.captured_writes,
            table_reads=effect.table_reads - self.table_reads,
            table_writes=effect.table_writes - self.table_writes,
            array_writes=effect.array_writes - self.array_writes,
            callbacks=effect.callbacks and not self.callbacks, suspends=effect.suspends and not self.suspends,
            unknown=effect.unknown and not self.unknown, external=effect.external and not self.external,
            allocates=effect.allocates and not self.allocates, may_error=effect.may_error and not self.may_error)
        self.take(gained)
        return None if gained == NO_EFFECTS else gained

    def effects(self) -> Effects:
        return Effects(frozenset(self.global_reads), frozenset(self.global_writes), frozenset(self.captured_reads),
                       frozenset(self.captured_writes), frozenset(self.table_reads), frozenset(self.table_writes),
                       frozenset(self.array_writes), self.callbacks, self.suspends, self.unknown, self.external,
                       self.allocates, self.may_error)


NO_EFFECTS = Effects()


def custom_iteration(kind: ir.IteratorKind, summaries: TypeSummaries) -> bool:
    """Whether a pairs or ipairs loop may iterate with what the table's __pairs or __ipairs gave instead."""
    return kind.metamethod is not None and summaries.may_define(kind.metamethod.decode())


def _calls_back(name: str, calls: Calls, summaries: TypeSummaries) -> bool:
    match calls:
        case Calls.NEVER:
            return False
        case Calls.EQUALITY:
            return summaries.may_define("__eq")
        case Calls.ITERATION:
            return custom_iteration(ir.IteratorKind[name.upper()], summaries)
        case Calls.ALWAYS:
            return True


def builtin_effects(name: str, summaries: TypeSummaries) -> Effects:
    builtin = summaries.facts[name]
    first = frozenset({Parameter(0)})
    callbacks = _calls_back(name, builtin.calls, summaries)
    return Effects(table_reads=first if builtin.reads else frozenset(),
                   table_writes=first if builtin.writes else frozenset(),
                   array_writes=first if builtin.array_writes else frozenset(),
                   allocates=builtin.allocates, external=builtin.external, suspends=builtin.suspends,
                   callbacks=callbacks, may_error=True)
