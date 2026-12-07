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
        sets: dict[str, set] = {name: set() for name in SET_FIELDS}
        flags = dict.fromkeys(FLAG_FIELDS, False)
        for effect in effects:
            for name, gathered in sets.items():
                gathered.update(getattr(effect, name))
            for name in FLAG_FIELDS:
                flags[name] = flags[name] or getattr(effect, name)
        return Effects(**{name: frozenset(gathered) for name, gathered in sets.items()}, **flags)


class GatheredEffects:
    """Effects gathered a part at a time, in sets that grow in place, telling what each part adds."""

    def __init__(self, start: Effects):
        self.sets: dict[str, set] = {name: set(getattr(start, name)) for name in SET_FIELDS}
        self.flags: dict[str, bool] = {name: getattr(start, name) for name in FLAG_FIELDS}

    def add(self, effect: Effects) -> "Effects | None":
        """Takes in effect, and gives what of it wasn't here, or None if all of it was."""
        new_sets = {}
        for name, held in self.sets.items():
            gained = getattr(effect, name) - held
            if gained:
                held.update(gained)
                new_sets[name] = gained
        new_flags = {name: True for name, held in self.flags.items() if not held and getattr(effect, name)}
        self.flags.update(new_flags)
        if not new_sets and not new_flags:
            return None
        return Effects(**new_sets, **new_flags)

    def effects(self) -> Effects:
        return Effects(**{name: frozenset(held) for name, held in self.sets.items()}, **self.flags)


SET_FIELDS = ("global_reads", "global_writes", "captured_reads", "captured_writes", "table_reads", "table_writes",
              "array_writes")
FLAG_FIELDS = ("callbacks", "suspends", "unknown", "external", "allocates", "may_error")


def custom_iteration(kind: ir.IteratorKind, summaries: TypeSummaries) -> bool:
    """Whether a pairs or ipairs loop may iterate with what the table's __pairs or __ipairs gave instead."""
    return kind.metamethod is not None and summaries.may_define(kind.metamethod.decode())


def builtin_effects(name: str, summaries: TypeSummaries) -> Effects:
    builtin = summaries.facts[name]
    first = frozenset({Parameter(0)})
    match builtin.calls:
        case Calls.NEVER:
            callbacks = False
        case Calls.EQUALITY:
            callbacks = summaries.may_define("__eq")
        case Calls.ITERATION:
            callbacks = custom_iteration(ir.IteratorKind[name.upper()], summaries)
        case Calls.ALWAYS:
            callbacks = True
    return Effects(table_reads=first if builtin.reads else frozenset(),
                   table_writes=first if builtin.writes else frozenset(),
                   array_writes=first if builtin.array_writes else frozenset(),
                   allocates=builtin.allocates, external=builtin.external, suspends=builtin.suspends,
                   callbacks=callbacks, may_error=True)
