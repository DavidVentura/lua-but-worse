from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType
from typing import Callable, Iterable, Mapping, TypeGuard
from . import ir
from .builtin_facts import Builtin, Calls
from .lattice import TypeSummaries
from .resolve import GlobalRef, LocalRef, UpvalueRef, Var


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
    captured_writes: frozenset[Var] = frozenset()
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
            captured_writes=self.captured_writes | other.captured_writes, table_writes=self.table_writes | other.table_writes,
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
        self.captured_writes = set(start.captured_writes)
        self.table_writes = set(start.table_writes)
        self.array_writes = set(start.array_writes)
        self.callbacks, self.suspends, self.unknown = start.callbacks, start.suspends, start.unknown
        self.external, self.allocates, self.may_error = start.external, start.allocates, start.may_error

    def take(self, effect: Effects) -> None:
        self.global_reads.update(effect.global_reads)
        self.global_writes.update(effect.global_writes)
        self.captured_writes.update(effect.captured_writes)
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
            captured_writes=effect.captured_writes - self.captured_writes,
            table_writes=effect.table_writes - self.table_writes,
            array_writes=effect.array_writes - self.array_writes,
            callbacks=effect.callbacks and not self.callbacks, suspends=effect.suspends and not self.suspends,
            unknown=effect.unknown and not self.unknown, external=effect.external and not self.external,
            allocates=effect.allocates and not self.allocates, may_error=effect.may_error and not self.may_error)
        self.take(gained)
        return None if gained == NO_EFFECTS else gained

    def effects(self) -> Effects:
        return Effects(frozenset(self.global_reads), frozenset(self.global_writes), frozenset(self.captured_writes),
                       frozenset(self.table_writes),
                       frozenset(self.array_writes), self.callbacks, self.suspends, self.unknown, self.external,
                       self.allocates, self.may_error)


NO_EFFECTS = Effects()


class KeyClass(Enum):
    # add, del and deli fill or shift a table's elements; the IR holds every number as an int (fix32), so any
    # number key is one of these
    NUMBERS = "number keys"
    STRINGS = "string keys"
    ANY = "any key"
    # which table a table's metatable is, which decides what reads that miss go on to
    METATABLE = "the metatable"


Key = bytes | int | KeyClass


def overlaps(left: frozenset[Key], right: frozenset[Key]) -> bool:
    if not left or not right:
        return False
    if left & right or KeyClass.ANY in left or KeyClass.ANY in right:
        return True
    for classes, values in ((left, right), (right, left)):
        if KeyClass.NUMBERS in classes and any(isinstance(key, int) for key in values):
            return True
        if KeyClass.STRINGS in classes and any(isinstance(key, bytes) for key in values):
            return True
    return False


def folded_keys(contents: ir.Contents) -> frozenset[Key]:
    """The keys a folded table's constructor writes: a boolean one is among any key."""
    found: set[Key] = set()
    for key, _ in contents.entries():
        assert key is not None, "a folded table has no nil key"
        found.add(KeyClass.ANY if type(key) is bool else key)
    return frozenset(found)


class EscapedTables(Enum):
    """The tables that escaped (Escaped) as one batch of sites, for what a node holding the bit of escaped tables
    does with each of them: what it does with each is the same for every such node, so it is done once for all of them
    as they escape, and each node takes that."""
    ALL = "escaped tables"


@dataclass(frozen=True)
class WriteItem:
    """A write by a context to the tables of an allocation site under a key, which the solve passes on to the
    contexts calling it (table_writes.py). A write through the bit of escaped tables is one to EscapedTables.ALL,
    which stands for a write to each escaped table: once for all of them rather than once for each, as a cart whose
    tables all escape writes most keys through it."""
    site: int | EscapedTables
    key: Key


class EffectKind(Enum):
    GLOBAL_WRITE = "global write"
    CAPTURED_WRITE = "captured write"
    TABLE_WRITE = "table write"
    ARRAY_WRITE = "array write"


@dataclass(frozen=True)
class EffectItem:
    """A part of what a context of a function does, which effect_flow passes on to the contexts calling it: a table it
    writes by where the table comes from, as Effects has them, or a global or captured variable."""
    kind: EffectKind
    target: GlobalRef | Var | TableOrigin

    def through_parameter(self) -> bool:
        """Whether each call names the table another way: one passed as an argument, or reached through one."""
        return isinstance(self.target, (Parameter, Reached))


def from_items(items: Iterable[object]) -> Effects:
    """The Effects of items, the EffectItems among them, with no flags."""
    found: dict[EffectKind, set[object]] = {kind: set() for kind in EffectKind}
    for item in items:
        if isinstance(item, EffectItem):
            found[item.kind].add(item.target)
    return Effects(
        global_writes=frozenset(t for t in found[EffectKind.GLOBAL_WRITE] if isinstance(t, GlobalRef)),
        captured_writes=frozenset(t for t in found[EffectKind.CAPTURED_WRITE] if isinstance(t, Var)),
        table_writes=frozenset(t for t in found[EffectKind.TABLE_WRITE] if is_origin(t)),
        array_writes=frozenset(t for t in found[EffectKind.ARRAY_WRITE] if is_origin(t)))


def is_origin(target: object) -> TypeGuard[TableOrigin]:
    return isinstance(target, (Parameter, Reached, GlobalTable, CapturedTable, FreshTable, UnknownTable))


def reached_origin(origin: TableOrigin) -> TableOrigin:
    """Where a table found in a field of one from origin comes from."""
    match origin:
        case FreshTable():
            return UNKNOWN_TABLE
        case Parameter(index):
            return Reached(index)
    return origin


def passed_origins(origins: Origins, arguments: ir.Arguments, of: Callable[[ir.Value], Origins]) -> Origins:
    """origins of a callee's tables as its caller has them, which passes arguments, whose own tables come from where
    of says."""
    result: set[TableOrigin] = set()
    for origin in origins:
        if not isinstance(origin, (Parameter, Reached)):
            result.add(origin)
        elif origin.index >= len(arguments.prefix):
            if arguments.tail is not None:
                result.add(UNKNOWN_TABLE)
        elif isinstance(origin, Parameter):
            result.update(of(arguments.prefix[origin.index]))
        else:
            # what the caller built holds tables older than it, so through its fields it is no longer fresh
            result.update(reached_origin(argument) for argument in of(arguments.prefix[origin.index]))
    return frozenset(result)


def table_origins(function: ir.Function[ir.Stage], builtins: Mapping[str, Builtin],
                  forwarded: Mapping[ir.Value, ir.Value] = MappingProxyType({})) -> dict[ir.Value, Origins]:
    """Where each value's tables can come from, as the function's own code says: a parameter, a field of one, a
    global or captured variable, a constructor of its own or a builtin call making its tables, or anywhere
    (UNKNOWN_TABLE). forwarded gives the table each read the solve forwarded (now an alias) reads."""
    origins: dict[ir.Value, Origins] = {}
    aliases: dict[LocalRef | ir.Cell, Origins] = {binding: frozenset({Parameter(i)})
                                                  for i, binding in enumerate(function.params)}

    def get(value: ir.Value) -> Origins:
        return origins.get(value, frozenset())

    def put(value: ir.Value, found: Origins) -> None:
        origins[value] = get(value) | found

    def follow(op: ir.Operation[ir.Stage]) -> None:
        match op:
            case ir.Load(result, GlobalRef() as binding):
                put(result, frozenset({GlobalTable(binding)}))
            case ir.Load(result, UpvalueRef(var)):
                put(result, frozenset({CapturedTable(var)}))
            case ir.Load(result, LocalRef(var) as binding):
                # a closure sharing the variable can have stored any table in it
                put(result, aliases.get(binding, frozenset()) | (frozenset({UNKNOWN_TABLE}) if var.boxed else frozenset()))
            case ir.Load(result, ir.Cell() as cell):
                put(result, aliases.get(cell, frozenset()))
            case ir.Store(LocalRef() | ir.Cell() as binding, value):
                aliases[binding] = aliases.get(binding, frozenset()) | get(value)
            case ir.Allocate(result, source, _):
                put(result, frozenset({FreshTable(source.expression)}))
            case ir.LoadIndex(result, owner, _, _):
                # a field of a table is put down to the table itself; a field of a fresh one could be anything
                put(result, frozenset(reached_origin(origin) for origin in get(owner)))
            case ir.Phi(result, _):
                put(result, frozenset(o for _, value in op.incoming for o in get(value)))
            case ir.Alias(result, _) if result in forwarded:
                # what a forwarded read takes is still the field of the table it reads, as the read was
                put(result, frozenset(reached_origin(origin) for origin in get(forwarded[result])))
            case ir.Alias(result, value) | ir.SetMetatable(result, value, _) | ir.IteratorState(result, _, value) | ir.Pick(result, value, 0):
                put(result, get(value))
            case ir.Call(result, ir.Builtin(name), _, source) if builtins[name].fresh:
                # as the constructor the call becomes where it folds (valueflow._folded_calls)
                put(result, frozenset({FreshTable(source.expression)}))
            case ir.Pick(result, _, _) | ir.Call(result, _, _, _) | ir.Variadic(result) | ir.Random(result, _) \
                    | ir.IteratorNext(result, _, _, _, _, _) | ir.IteratorControl(result, _, _) | ir.Compute(result, _, _) \
                    | ir.IterationStep(result):
                put(result, frozenset({UNKNOWN_TABLE}))

    operations = [op for block in function.blocks for op in block.operations]
    while True:
        before = dict(origins), dict(aliases)
        for op in operations:
            follow(op)
        if before == (origins, aliases):
            return origins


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
        case Calls.TOSTR:
            return summaries.tostr_replaced
        case Calls.ALWAYS:
            return True


def builtin_tables(builtin: Builtin) -> Effects:
    """What a builtin does to the tables it is passed, by the parameter each is passed at."""
    first = frozenset({Parameter(0)})
    return Effects(table_writes=first if builtin.writes else frozenset(),
                   array_writes=first if builtin.array_writes else frozenset())


def builtin_effects(name: str, summaries: TypeSummaries) -> Effects:
    builtin = summaries.facts[name]
    callbacks = _calls_back(name, builtin.calls, summaries)
    tables = builtin_tables(builtin)
    return Effects(table_writes=tables.table_writes, array_writes=tables.array_writes,
                   allocates=builtin.allocates, external=builtin.external, suspends=builtin.suspends,
                   callbacks=callbacks, may_error=True)
