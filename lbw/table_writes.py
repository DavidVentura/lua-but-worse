"""What an operation may write to tables that already existed, by the allocation site that built them
(valueflow.Table) and by which of their keys. Two values can only be the same table if their sites meet, so a
write leaves alone what is known of tables built anywhere else, and of keys it can't be writing.

A call writes what its callee may, solved once over the whole call graph. A callee's writes to the tables it builds
during the call are left out of what the call writes: a caller can't have known anything of a table that didn't
exist yet. That holds for a recursive call too, though the callee writes the same sites as the caller: each
activation builds its own tables, so the ones the inner call builds are new objects, distinct from any its caller
built before the call. A table older than the call reaches the callee only as an argument, which the caller maps
back to its own value; through a field, a global or an upvalue, which counts as older whatever site it has; or as
what another call gave, which effects.py never counts as built by the callee.
"""
from dataclasses import dataclass, field
from enum import Enum
from typing import Iterable, Mapping, Optional

from . import ir, p8scii
from .flow_facts import operation_key
from .calls import Callees, Invocation, call_components, passed
from .effect_facts import FreshTable, Parameter
from .effects import EffectSummaries
from .resolve import GlobalRef
from .valueflow import GLOBALS, Primitive, Str, Table, ValueFlow


class KeyClass(Enum):
    # add, del and deli fill or shift a table's elements; the IR holds every number as an int (fix32), so any
    # number key is one of these
    NUMBERS = "number keys"
    STRINGS = "string keys"
    ANY = "any key"
    # which table a table's metatable is, which decides what reads that miss go on to
    METATABLE = "the metatable"


Key = bytes | int | KeyClass
Keys = frozenset[Key]
# by allocation site, the keys a write may change there
SiteKeys = Mapping[int, Keys]

NUMBER_KEYS: Keys = frozenset({KeyClass.NUMBERS})
ANY_KEY: Keys = frozenset({KeyClass.ANY})
METATABLE_KEYS: Keys = frozenset({KeyClass.METATABLE})


def overlaps(left: Keys, right: Keys) -> bool:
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


def _merged(sites: Iterable[SiteKeys]) -> dict[int, Keys]:
    found: dict[int, Keys] = {}
    # the same writes reach a function through many calls, the writes of a callee's summary at each call of it
    # say, and each is merged once
    merged: dict[int, SiteKeys] = {}
    for each in sites:
        if id(each) in merged:
            continue
        merged[id(each)] = each
        for site, keys in each.items():
            held = found.get(site)
            if held is None:
                found[site] = keys
            elif held is not keys and not keys <= held:
                found[site] = held | keys
    return found


@dataclass(frozen=True)
class Write:
    # the written table as a value of the function the operation is in, when it is one of its values
    table: Optional[ir.Value]
    sites: SiteKeys


@dataclass(frozen=True)
class Writes:
    """What one operation may write."""
    # it may run code that isn't followed, or suspend, after which any table can hold anything
    anything: bool = False
    writes: tuple[Write, ...] = ()

    def join(self, other: "Writes") -> "Writes":
        return Writes(self.anything or other.anything, self.writes + other.writes)

    @staticmethod
    def joined(many: Iterable["Writes"]) -> "Writes":
        # in one go: joining each in turn copies the writes so far every time
        many = tuple(many)
        return Writes(any(each.anything for each in many), tuple(write for each in many for write in each.writes))

    def sites(self) -> dict[int, Keys]:
        return _merged(write.sites for write in self.writes)

    def affects(self, sites: frozenset[int], keys: Keys) -> bool:
        if self.anything:
            return True
        return any(site in sites and overlaps(written, keys)
                   for write in self.writes for site, written in write.sites.items())


@dataclass(frozen=True)
class Summary:
    """What a call of one function may write to the tables that existed before it."""
    anything: bool = False
    # writes to tables that may be any the caller holds
    older: SiteKeys = field(default_factory=dict)
    # by parameter, writes to the table passed there, which the caller tells apart by what it passes
    passed: Mapping[int, SiteKeys] = field(default_factory=dict)


class TableWrites:
    def __init__(self, functions: dict[int, ir.Function], effects: EffectSummaries, flow: ValueFlow):
        self.functions, self.scans, self.flow = functions, effects.scans, flow
        self.held: dict[tuple[int, ir.Value], frozenset[int]] = {}
        # one object for each write of the same keys to the same sites, and for each part of a summary a call passes
        # the same tables to, kept with the summary's, which _merged then takes in once however many calls write it
        self.uniform: dict[tuple[frozenset[int], Keys], SiteKeys] = {}
        self.passed: dict[tuple[int, frozenset[int]], tuple[SiteKeys, SiteKeys]] = {}
        self.summaries = {fid: Summary() for fid in functions}
        own: dict[int, Writes] = {}
        calls: dict[int, list[Invocation]] = {}
        for fid, function in functions.items():
            operations = [op for block in function.blocks for op in block.operations]
            scan = self.scans[fid]
            calls[fid] = [op for op in scan.calls if scan.callees[op.result].functions]
            calling = {op.result for op in calls[fid]}
            own[fid] = Writes.joined(self.of(fid, op) for op in operations
                                     if not (isinstance(op, (ir.Call, ir.Compute)) and op.result in calling))
        # summaries only grow, from nothing written, until each function's agrees with its calls': the functions
        # calling each other together, after those they call, which are settled by then
        callees = {fid: [callee for call in fid_calls for callee in self.scans[fid].callees[call.result].functions]
                   for fid, fid_calls in calls.items()}
        for component in call_components(functions, callees):
            while True:
                changed = False
                for fid in component.members:
                    found = self.summarize(fid, own[fid], (self.of(fid, call) for call in calls[fid]))
                    changed |= found != self.summaries[fid]
                    self.summaries[fid] = found
                if not changed or not component.recursive:
                    break

    def sites(self, fid: int, value: ir.Value) -> frozenset[int]:
        """The allocation sites of the tables the value can be."""
        found = self.held.get((fid, value))
        if found is None:
            found = self.held[fid, value] = frozenset(
                held.site for held in self.flow.value(fid, value) if isinstance(held, Table))
        return found

    def keys(self, fid: int, key: ir.Value) -> Keys:
        constant = self.functions[fid].constants.get(key)
        if isinstance(constant, (bytes, int)) and not isinstance(constant, bool):
            return frozenset({constant})
        found: set[Key] = set()
        for held in self.flow.value(fid, key):
            if isinstance(held, Str):
                found.add(held.value)
            elif held == Primitive.NUMBER:
                found.add(KeyClass.NUMBERS)
            elif held == Primitive.STRING:
                found.add(KeyClass.STRINGS)
            else:
                # a computed string can equal any name, and other keys aren't told apart from each other
                return ANY_KEY
        return frozenset(found)

    def written(self, fid: int, table: ir.Value, keys: Keys) -> Write:
        return Write(table, self.to_sites(self.sites(fid, table), keys))

    def to_sites(self, sites: frozenset[int], keys: Keys) -> SiteKeys:
        found = self.uniform.get((sites, keys))
        if found is None:
            found = self.uniform[sites, keys] = {site: keys for site in sites}
        return found

    def of(self, fid: int, op) -> Writes:
        """What an operation of the function may write, with the tables it passes to calls as its own values."""
        scan = self.scans[fid]
        match op:
            case ir.StoreIndex(owner, key, _, _):
                access = scan.flow.operation_facts[operation_key(op)].sites_access
                assert access is not None
                keys = self.keys(fid, key)
                redirected = Write(None, self.to_sites(access.redirected.sites, keys))
                return Writes(anything=access.invokes or access.redirected.unknown,
                              writes=(self.written(fid, owner, keys), redirected))
            case ir.Append(owner, _, _, _) | ir.AppendResults(owner, _, _):
                return Writes(writes=(self.written(fid, owner, NUMBER_KEYS),))
            case ir.Call(_, _, arguments, _):
                callees = scan.callees[op.result]
                return Writes(anything=scan.flow.operation_facts[operation_key(op)].lookup).join(self.through(fid, callees, arguments))
            case ir.Compute(result) if result in scan.callees:
                return self.through(fid, scan.callees[result], passed(op))
            case ir.Store(GlobalRef(name), _):
                # the globals are the global table's fields, which a read through an __index chain can find
                return Writes(writes=(Write(None, self.to_sites(frozenset({GLOBALS}), frozenset({p8scii.encode(name)}))),))
            case ir.SetMetatable(_, owner, _):
                # setmetatable changes no field, but what the table's reads find past its own fields
                return Writes(anything=scan.runs_code(op), writes=(self.written(fid, owner, METATABLE_KEYS),))
        return Writes(anything=scan.runs_code(op))

    def through(self, fid: int, callees: Callees, arguments: ir.Arguments) -> Writes:
        found = Writes(anything=callees.unknown)
        for function in callees.functions:
            found = found.join(self.instantiate(fid, self.summaries[function], arguments))
        for name in callees.builtins:
            found = found.join(self.builtin(fid, name, arguments))
        return found

    def builtin(self, fid: int, name: str, arguments: ir.Arguments) -> Writes:
        effects = self.scans[fid].builtins[name]
        found = Writes(anything=effects.invalidates_all_bindings)
        for origin in effects.table_writes:
            assert isinstance(origin, Parameter), origin
            if origin.index >= len(arguments.prefix):
                # a table among a call's results could be any the cart holds
                return Writes(anything=True)
            if name == "rawset":
                # rawset writes the one key its second argument names
                keys = self.keys(fid, arguments.prefix[1]) if len(arguments.prefix) > 1 else ANY_KEY
            else:
                keys = NUMBER_KEYS if origin in effects.array_writes else ANY_KEY
            found = found.join(Writes(writes=(self.written(fid, arguments.prefix[origin.index], keys),)))
        return found

    def instantiate(self, fid: int, summary: Summary, arguments: ir.Arguments) -> Writes:
        """What a call with these arguments may write, given what its callee may."""
        writes = [Write(None, summary.older)]
        for index, sites in summary.passed.items():
            if index < len(arguments.prefix):
                argument = arguments.prefix[index]
                # the table written is the one passed, which can only have been built where the argument's are
                held = self.sites(fid, argument)
                found = self.passed.get((id(sites), held))
                if found is None:
                    found = self.passed[id(sites), held] = (
                        sites, {site: keys for site, keys in sites.items() if site in held})
                writes.append(Write(argument, found[1]))
            elif arguments.tail is not None:
                writes.append(Write(None, sites))
            # a parameter nothing is passed to is nil, which no write goes through
        return Writes(anything=summary.anything, writes=tuple(writes))

    def summarize(self, fid: int, own: Writes, calls: Iterable[Writes]) -> Summary:
        scan = self.scans[fid]
        everything = Writes.joined((own, *calls))
        older: list[SiteKeys] = []
        passed: dict[int, list[SiteKeys]] = {}
        for write in everything.writes:
            origins = scan.get(write.table) if write.table is not None else frozenset()
            if not origins or not all(isinstance(origin, (Parameter, FreshTable)) for origin in origins):
                older.append(write.sites)
                continue
            # the tables a call builds didn't exist before it, so nothing known can be one of them; a parameter's
            # table is exactly the one passed, as effects.py gives what is read from its fields an origin of its own
            for origin in origins:
                if isinstance(origin, Parameter):
                    passed.setdefault(origin.index, []).append(write.sites)
        return Summary(everything.anything, _merged(older),
                       {index: _merged(sites) for index, sites in passed.items()})
