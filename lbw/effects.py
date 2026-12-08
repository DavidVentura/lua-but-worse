from dataclasses import replace
from typing import TYPE_CHECKING, Mapping

from . import ir
from .calls import Invocation, known_passed, resolve as resolve_callees
from .resolve import GlobalRef, LocalRef, UpvalueRef
from .effect_facts import (Effects, FreshTable, Key, KeyClass, Origins, Parameter, UNKNOWN_TABLE, builtin_effects,
                           from_items, passed_origins, table_origins)
from .lattice import NUM, FunctionRecord, TypeSummaries
from .loops import domains
from .types import FunctionAnalyses
from .flow_facts import FunctionFacts, operation_key
from .effect_flow import EffectFlow, EffectInputs, Running, solve_effects
from .valueflow import GLOBALS, AbstractValue, Context, Primitive, Str, Table, ValueFlow, kinds


if TYPE_CHECKING:
    from .flow_facts import OperationKey
    from .table_writes import OperationEffect, TableWrites


class EffectSummaries:
    """What each function and each call does, as effect_flow found each context of a function does it and passed
    that on to the contexts calling it, joined over the function's contexts: what the solve doesn't follow, the
    flags and the writes __newindex chains take elsewhere, is each function's own operations', which a context does
    too once it runs the function's code (its "reaches")."""

    def __init__(self, scans: dict[int, "FunctionEffects"], flow: ValueFlow, solved: EffectFlow):
        self.scans, self.flow, self.solved_flow = scans, flow, solved
        self.unfollowed = {fid: _unfollowed(scan.local) for fid, scan in scans.items()}
        # by the bits of a node, what they are: many calls share their callees' contexts
        self.items: dict[int, Effects] = {}
        self.reached: dict[int, Effects] = {}
        # one object for each call's effects alike: calls running the same callees do the same, which can touch
        # most tables
        self.calls: dict[Effects, Effects] = {}

    def operation(self, function: int, op: ir.Operation) -> Effects:
        """What op does, its callees' effects included."""
        scan = self.scans[function]
        if not isinstance(op, (ir.Call, ir.Compute)) or op.result not in scan.callees:
            return scan.effect(op)
        solved = self.solved_flow
        found = Effects.joined((scan.call_local(op), self.solved(solved.get("call effects", function, op.result)),
                                self.reaching(solved.get("call reaches", function, op.result))))
        return self.calls.setdefault(found, found)

    def record(self, function: int) -> Effects:
        solved = self.solved_flow
        return Effects.joined((self.solved(solved.get("effects", function) | solved.get("parameter effects", function)),
                               self.reaching(solved.get("reaches", function))))

    def solved(self, bits: int) -> Effects:
        found = self.items.get(bits)
        if found is None:
            found = self.items[bits] = from_items(self.solved_flow.members(bits))
        return found

    def reaching(self, bits: int) -> Effects:
        found = self.reached.get(bits)
        if found is None:
            found = self.reached[bits] = Effects.joined(
                self.unfollowed[value.function] for value in self.solved_flow.members(bits)
                if isinstance(value, Running) and value.function in self.unfollowed)
        return found


def _unfollowed(local: Effects) -> Effects:
    """What of a function's own effects the solve doesn't follow: its flags, the tables it can't name, and the
    globals its code reads once settled, which loads a direct call no longer makes."""
    unknown = frozenset({UNKNOWN_TABLE})
    return replace(local, global_writes=frozenset(), captured_reads=frozenset(),
                   captured_writes=frozenset(), table_reads=local.table_reads & unknown,
                   table_writes=local.table_writes & unknown, array_writes=local.array_writes & unknown)


class FunctionEffects:
    def __init__(self, function: ir.Function, analysis: FunctionFacts, summaries: TypeSummaries):
        self.flow = analysis
        self.origins = table_origins(function)
        operations = [op for block in function.blocks for op in block.operations]
        assert summaries.flow is not None
        # an operator that may run a metamethod calls what the flow found it can, with what handler_arguments says
        self.calls: list[Invocation] = [op for op in operations if isinstance(op, ir.Call)
                                        or isinstance(op, ir.Compute) and self.runs_code(op)]
        self.callees = {op.result: resolve_callees(function.index, op, summaries.flow, analysis) for op in self.calls}
        names = {'add', 'rnd', 'setmetatable'} | {kind.builtin for kind in ir.IteratorKind}
        names.update(name for callees in self.callees.values() for name in callees.builtins)
        self.builtins = {name: builtin_effects(name, summaries) for name in names}
        # what a call does itself, which its function's effects and the call's own both take
        self.local_calls: dict[ir.Value, Effects] = {}
        self.local = Effects.joined(self.effect(op) for op in operations)

    def get(self, value: ir.Value) -> Origins:
        return self.origins.get(value, frozenset())

    def instantiate(self, effects: Effects, arguments: ir.Arguments) -> Effects:
        return replace(effects, table_reads=passed_origins(effects.table_reads, arguments, self.get),
                       table_writes=passed_origins(effects.table_writes, arguments, self.get),
                       array_writes=passed_origins(effects.array_writes, arguments, self.get))

    def runs_code(self, op: ir.Operation) -> bool:
        return self.flow.operation_facts[operation_key(op)].invokes

    def builtin(self, name: str, *arguments: ir.Value) -> Effects:
        return self.instantiate(self.builtins[name], ir.Arguments(arguments))

    def call_local(self, op: Invocation) -> Effects:
        made = self.local_calls.get(op.result)
        if made is None:
            made = self.local_calls[op.result] = self.local_call(op)
        return made

    def local_call(self, op: Invocation) -> Effects:
        callees = self.callees[op.result]
        result = Effects(unknown=callees.unknown, may_error=True,
                         callbacks=isinstance(op, ir.Call) and self.flow.operation_facts[operation_key(op)].lookup)
        for name in callees.builtins:
            result = result.join(self.instantiate(self.builtins[name], known_passed(op)))
        return result

    def effect(self, op: ir.Operation) -> Effects:
        match op:
            case ir.Load(_, GlobalRef() as binding):
                return Effects(global_reads=frozenset({binding}))
            case ir.Load(_, UpvalueRef(var)) | ir.Load(_, LocalRef(var)) if var.captured:
                return Effects(captured_reads=frozenset({var}))
            case ir.Store(GlobalRef() as binding, _):
                return Effects(global_writes=frozenset({binding}))
            case ir.Store(UpvalueRef(var), _):
                return Effects(captured_writes=frozenset({var}))
            case ir.Store(LocalRef(var), _) if var.boxed:
                return Effects(captured_writes=frozenset({var}))
            case ir.LoadIndex(_, owner, _, _):
                return Effects(table_reads=self.get(owner), may_error=True, callbacks=self.runs_code(op))
            case ir.StoreIndex(owner, key, _, _):
                access = self.flow.operation_facts[operation_key(op)].local_access
                assert access is not None
                origins = self.get(owner)
                if access.redirected.sites or access.redirected.unknown:
                    origins |= frozenset({UNKNOWN_TABLE})
                return Effects(table_writes=origins,
                               array_writes=origins if self.flow.may_be_element_key(key) else frozenset(),
                               may_error=True, callbacks=access.invokes)
            case ir.Allocate() | ir.Closure():
                return Effects(allocates=True, may_error=True)
            case ir.Append(owner, _, _, _):
                return self.builtin("add", owner)
            case ir.AppendResults(owner, _, _):
                return Effects(table_writes=self.get(owner), array_writes=self.get(owner))
            case ir.Random(_, owner):
                return self.builtin("rnd", owner)
            case ir.SetMetatable(_, owner, _):
                return self.builtin("setmetatable", owner)
            case ir.Compute() if op.result in self.callees:
                # its callees' own effects are added once the summaries settle
                return self.call_local(op)
            case ir.Compute():
                return Effects(may_error=True)
            case ir.ReadMemory():
                return Effects(external=True, may_error=True)
            case ir.Call():
                # the callee's own effects are added once the summaries settle
                return self.call_local(op)
            case ir.IteratorState(_, kind, table):
                return self.builtin(kind.builtin, table)
            case ir.IteratorNext(_, _, state, _, _, _):
                return Effects(table_reads=self.get(state), may_error=True, callbacks=self.runs_code(op))
            case ir.NumericState():
                return Effects(may_error=True)
        return Effects()


def infer_effects(lowered: dict[int, ir.Function], analyses: FunctionAnalyses,
                  solved: Mapping[int, ir.Function]) -> tuple[dict[int, FunctionRecord], EffectSummaries]:
    """What each function and call of lowered does; solved is the code the solve ran, lowered's before compiling
    rewrote it."""
    types = analyses.summaries
    assert types.flow is not None
    scans = {fid: FunctionEffects(function, analyses.body(fid), types) for fid, function in lowered.items()}
    summaries = EffectSummaries(scans, types.flow, _solved_effects(lowered, solved, scans, types))
    found = {fid: replace(record, effect=summaries.record(fid) if fid in scans else Effects())
             for fid, record in types.functions.items()}
    return found, summaries


def write_key(value: AbstractValue) -> Key:
    """The key a write by a key holding value writes: a computed string can equal any name, and other keys aren't
    told apart from each other."""
    if isinstance(value, Str):
        return value.value
    if value == Primitive.NUMBER:
        return KeyClass.NUMBERS
    if value == Primitive.STRING:
        return KeyClass.STRINGS
    return KeyClass.ANY


def _solved_effects(lowered: dict[int, ir.Function], solved: Mapping[int, ir.Function],
                    scans: Mapping[int, "FunctionEffects"], types: TypeSummaries) -> EffectFlow:
    """What effect_flow finds each context does, from the operations it ran that the compiled code keeps: compiling
    drops the loads, picks and calls whose values nothing uses, and folds others, which do nothing then."""
    flow = types.flow
    assert flow is not None
    kept = {fid: {operation_key(op): op for block in function.blocks for op in block.operations}
            for fid, function in lowered.items()}
    # the solve's points are positions in the code it ran
    keys = {fid: {(block.index, position): operation_key(op)
                  for block in solved[fid].blocks for position, op in enumerate(block.operations)}
            for fid in lowered}
    ran: dict[Context, list[ir.Operation]] = {}
    for context, points in flow.context_points.items():
        operations = kept.get(context.function)
        if operations is None:
            continue
        at = keys[context.function]
        ran[context] = [operations[key] for point in sorted(points)
                        if (key := at.get(point)) is not None and key in operations]
    ran_keys = {(context, operation_key(op)) for context, found in ran.items() for op in found}
    calls = {key: call for key, call in flow.own_calls.items() if key in ran_keys}
    entered = {key: callees for key, callees in flow.entered.items() if key in ran_keys}
    # by the bits of a value, the sites of its tables: most values that hold tables hold the same few large sets
    found_sites: dict[frozenset[object], frozenset[int]] = {}

    def sites(function: int, value: ir.Value) -> frozenset[int]:
        held = flow.value(function, value)
        found = found_sites.get(held)
        if found is None:
            found = found_sites[held] = frozenset(flow.constructors.get(table.site, table.site)
                                                  for table in held if isinstance(table, Table))
        return found

    def written_keys(function: int, value: ir.Value) -> frozenset[Key]:
        return frozenset(write_key(found) for found in flow.value(function, value))

    def numbers(function: int, value: ir.Value) -> bool:
        return bool(kinds(flow.value(function, value)) & NUM)
    return solve_effects(EffectInputs(lowered, ran, {fid: scan.origins for fid, scan in scans.items()}, calls,
                                      entered, flow.contexts, sites, written_keys, numbers, types.facts,
                                      flow.constructors.get(GLOBALS, GLOBALS)))


def borrowed_loops(writes: "TableWrites", operations: "Mapping[OperationKey, OperationEffect]",
                   function: ir.Function) -> frozenset[int]:
    # a loop whose body can't write the keys of the walked table its steps visit keeps every element there, so each
    # one can be lent to the body without counting a reference: all() and ipairs visit its integer keys; pairs
    # walks every key, so its body mustn't write any, which also leaves each entry where the next step looks for it
    from .table_writes import ANY_KEY, NUMBER_KEYS, Writes

    visited = {ir.Visit.ELEMENTS: NUMBER_KEYS, ir.Visit.SEQUENCE: NUMBER_KEYS, ir.Visit.ENTRIES: ANY_KEY}
    found = set()
    for domain in domains(function):
        if domain.source is None:
            continue
        table = writes.sites(function.index, domain.source)
        if not table:
            continue
        written = Writes.joined(operations[operation_key(op)].writes for block in domain.body for op in block.operations)
        scan = writes.scans[function.index]
        walked = scan.get(domain.source)
        if walked and all(isinstance(origin, Parameter) for origin in walked):
            # a table this call builds didn't exist when its parameters were passed, so it isn't a parameter's
            written = Writes(written.anything, tuple(
                write for write in written.writes if write.table is None or not scan.get(write.table)
                or not all(isinstance(origin, FreshTable) for origin in scan.get(write.table))))
        # a table the callee builds itself is new, so it isn't the one being walked
        # each written table must be one whose keys cannot overlap those being walked
        if not written.affects(table, visited[domain.visit]):
            found.add(domain.loop)
    return frozenset(found)
