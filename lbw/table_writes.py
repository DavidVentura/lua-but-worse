"""What an operation may write to tables that already existed, by the allocation site that built them
(valueflow.Table) and by which of their keys. Two values can only be the same table if their sites meet, so a
write leaves alone what is known of tables built anywhere else, and of keys it can't be writing.

A call writes what its callee may, as effect_flow found what each context of the callee writes after the solve and
passed that on to the contexts calling it. A callee's writes to the tables it builds
during the call are left out of what the call writes: a caller can't have known anything of a table that didn't
exist yet. That holds for a recursive call too, though the callee writes the same sites as the caller: each
activation builds its own tables, so the ones the inner call builds are new objects, distinct from any its caller
built before the call. A table older than the call reaches the callee only as an argument, which the caller maps
back to its own value; through a field, a global or an upvalue, which counts as older whatever site it has; or as
what another call gave, which effects.py never counts as built by the callee.
"""
from dataclasses import dataclass, field
from typing import Iterable, Mapping, Optional

from . import ir, p8scii
from .flow_facts import OperationKey, operation_key
from .calls import Callees, Invocation, known_passed
from .effect_facts import Key as Key, KeyClass as KeyClass, Parameter, WriteItem
from .effect_facts import Effects, folded_keys
from .effects import EffectSummaries
from .resolve import GlobalRef
from .effect_flow import Running
from .valueflow import GLOBALS, Num, Primitive, Str, Table, ValueFlow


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
                # most writes' keys hold or are held by the others', which a new union would only copy
                found[site] = keys if held <= keys else held | keys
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
    def __init__(self, functions: dict[int, ir.Function[ir.Lowered]], effects: EffectSummaries, flow: ValueFlow):
        self.functions, self.scans, self.flow, self.solved_flow = functions, effects.scans, flow, effects.solved_flow
        self.held: dict[tuple[int, ir.Value], frozenset[int]] = {}
        # one object for each write of the same keys to the same sites, and for each set of writes effect_flow found,
        # which _merged then takes in once however many calls write it
        self.uniform: dict[tuple[frozenset[int], Keys], SiteKeys] = {}
        self.decoded: dict[int, SiteKeys] = {}
        # by the bits of the functions a call's callees run, what their operations write that the solve doesn't follow
        self.reached: dict[int, tuple[bool, SiteKeys]] = {}
        self.unfollowed = {fid: self.not_followed(fid, function) for fid, function in functions.items()}
        self.summaries = {fid: self.summarize(fid) for fid in functions}

    def not_followed(self, fid: int, function: ir.Function[ir.Lowered]) -> tuple[bool, SiteKeys]:
        """What a function's own operations may write that the solve doesn't follow: anything, when one runs code it
        doesn't, and the tables along __newindex chains a write goes on to."""
        scan = self.scans[fid]
        anything = False
        redirected: list[SiteKeys] = []
        for op in (op for block in function.blocks for op in block.operations):
            match op:
                case ir.StoreIndex(_, key, _, _):
                    access = scan.flow.operation_facts[operation_key(op)].sites_access
                    assert access is not None
                    anything |= access.invokes or access.redirected.unknown
                    redirected.append(self.to_sites(access.redirected.sites, self.keys(fid, key)))
                case ir.Call() | ir.Compute() if op.result in scan.callees:
                    callees = scan.callees[op.result]
                    anything |= isinstance(op, ir.Call) and scan.flow.operation_facts[operation_key(op)].lookup
                    anything |= callees.unknown or self.builtins(fid, callees, op).anything
                case _:
                    anything |= scan.runs_code(op)
        return anything, _merged(redirected)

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
            elif held == Primitive.NUMBER or isinstance(held, Num):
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

    def solved(self, bits: int) -> SiteKeys:
        """The writes effect_flow's write items of bits are."""
        found = self.decoded.get(bits)
        if found is not None:
            return found
        by_site: dict[int, set[Key]] = {}
        for item in self.solved_flow.members(bits):
            assert isinstance(item, WriteItem)
            by_site.setdefault(item.site, set()).add(item.key)
        found = self.decoded[bits] = {site: ANY_KEY if KeyClass.ANY in keys else frozenset(keys)
                                      for site, keys in by_site.items()}
        return found

    def reaching(self, bits: int) -> tuple[bool, SiteKeys]:
        """What the operations of the functions of bits write that the solve doesn't follow."""
        found = self.reached.get(bits)
        if found is None:
            functions = [self.unfollowed[value.function] for value in self.solved_flow.members(bits)
                         if isinstance(value, Running) and value.function in self.unfollowed]
            found = self.reached[bits] = (any(anything for anything, _ in functions),
                                          _merged(sites for _, sites in functions))
        return found

    def operation(self, fid: int, op: ir.Operation[ir.Lowered]) -> Writes:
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
            case ir.FoldedAllocate(result, contents=contents) if not op.fields and len(contents):
                # as a constructor's stores without slots
                return Writes(writes=(self.written(fid, result, folded_keys(contents)),))
            case ir.Append(owner, _, _, _) | ir.AppendResults(owner, _, _):
                return Writes(writes=(self.written(fid, owner, NUMBER_KEYS),))
            case ir.Call():
                callees = scan.callees[op.result]
                return Writes(anything=scan.flow.operation_facts[operation_key(op)].lookup).join(self.through(fid, callees, op))
            case ir.Compute(result) if result in scan.callees:
                return self.through(fid, scan.callees[result], op)
            case ir.Store(GlobalRef(name), _):
                # the globals are the global table's fields, which a read through an __index chain can find
                return Writes(writes=(Write(None, self.to_sites(frozenset({GLOBALS}), frozenset({p8scii.encode(name)}))),))
            case ir.SetMetatable(_, owner, _):
                # setmetatable changes no field, but what the table's reads find past its own fields
                return Writes(anything=scan.runs_code(op), writes=(self.written(fid, owner, METATABLE_KEYS),))
        return Writes(anything=scan.runs_code(op))

    def through(self, fid: int, callees: Callees, op: Invocation[ir.Lowered]) -> Writes:
        """What a call writes through what it calls: its builtins, and what effect_flow found its functions write."""
        found = self.builtins(fid, callees, op)
        if not callees.functions:
            return found.join(Writes(anything=callees.unknown))
        anything, unfollowed = self.reaching(self.solved_flow.get("call reaches", fid, op.result))
        writes = [Write(None, self.solved(self.solved_flow.get("call older writes", fid, op.result))),
                  Write(None, unfollowed)]
        for index, argument in enumerate(known_passed(op).prefix):
            writes.append(Write(argument, self.solved(self.solved_flow.get("written", fid, ("call", op.result, index)))))
        return found.join(Writes(callees.unknown or anything, tuple(writes)))

    def builtins(self, fid: int, callees: Callees, op: Invocation[ir.Lowered]) -> Writes:
        return Writes.joined(self.builtin(fid, name, known_passed(op)) for name in callees.builtins)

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

    def summarize(self, fid: int) -> Summary:
        """What a call of the function may write to the tables that existed before it, as effect_flow found each of
        its contexts writes them, joined."""
        anything, unfollowed = self.reaching(self.solved_flow.get("reaches", fid))
        older = _merged((self.solved(self.solved_flow.get("older writes", fid)), unfollowed))
        passed = {index: sites for index in range(len(self.functions[fid].params))
                  if (sites := _beyond(self.solved(self.solved_flow.get("passed writes", fid, index)), older))}
        return Summary(anything, older, passed)


def _beyond(sites: SiteKeys, older: SiteKeys) -> dict[int, Keys]:
    """The writes of sites that older's don't make already: a write through a parameter whose table can also be one
    its callers hold is one to those, whatever is passed (TableWrites.written_through)."""
    found: dict[int, Keys] = {}
    for site, keys in sites.items():
        held = older.get(site, frozenset())
        if KeyClass.ANY in held:
            continue
        left = keys - held
        if left:
            found[site] = left
    return found


@dataclass(frozen=True)
class OperationEffect:
    """What one operation does, its callees included, as effect_flow found each context running it does it, joined."""
    effects: Effects
    writes: Writes


OperationEffects = Mapping[int, Mapping[OperationKey, OperationEffect]]


def operation_effects(functions: Mapping[int, ir.Function[ir.Lowered]], effects: EffectSummaries,
                      writes: TableWrites) -> OperationEffects:
    """What each operation of functions does, by function and operation_key, which codegen reads of it."""
    # most operations do nothing to anything else, which one object says for all of them
    nothing = OperationEffect(Effects(), Writes())

    def projected(fid: int, op: ir.Operation[ir.Lowered]) -> OperationEffect:
        found = OperationEffect(effects.operation(fid, op), writes.operation(fid, op))
        return nothing if found == nothing else found
    return {fid: {operation_key(op): projected(fid, op) for block in function.blocks for op in block.operations}
            for fid, function in functions.items()}
