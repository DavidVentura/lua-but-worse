import operator
from collections import defaultdict, deque
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from . import ir
from .calls import Invocation, call_components, known_passed, resolve as resolve_callees
from .resolve import GlobalRef, LocalRef, UpvalueRef
from .effect_facts import CapturedTable, Effects, FreshTable, GatheredEffects, GlobalTable, Origins, Parameter, Reached, TableOrigin, UNKNOWN_TABLE, builtin_effects
from .lattice import FunctionRecord, TypeSummaries
from .loops import domains
from .types import FunctionAnalyses
from .flow_facts import FunctionFacts, operation_key


if TYPE_CHECKING:
    from .table_writes import TableWrites


@dataclass(frozen=True)
class EffectSummaries:
    scans: dict[int, "FunctionEffects"] = field(default_factory=dict)

    def call(self, function: int, op: Invocation, records: dict[int, FunctionRecord]) -> Effects:
        return self.scans[function].call_effect(op, records)


def _reached(origin: TableOrigin) -> TableOrigin:
    """Where a table found in a field of one from origin comes from."""
    match origin:
        case FreshTable():
            return UNKNOWN_TABLE
        case Parameter(index):
            return Reached(index)
    return origin


def _settled(record: FunctionRecord) -> Effects:
    assert record.effect is not None, "a call's effects are asked once every function's settled"
    return record.effect


class FunctionEffects:
    def __init__(self, function: ir.Function, analysis: FunctionFacts, summaries: TypeSummaries):
        self.flow = analysis
        self.origins: dict[ir.Value, Origins] = {}
        self.aliases: dict[LocalRef | ir.Cell, Origins] = {
            binding: frozenset({Parameter(i)}) for i, binding in enumerate(function.params)}
        operations = [op for block in function.blocks for op in block.operations]
        while True:
            before = dict(self.origins), dict(self.aliases)
            for op in operations:
                self.follow(op)
            if before == (self.origins, self.aliases):
                break
        assert summaries.flow is not None
        # an operator that may run a metamethod calls what the flow found it can, with what handler_arguments says
        self.calls: list[Invocation] = [op for op in operations if isinstance(op, ir.Call)
                                        or isinstance(op, ir.Compute) and self.runs_code(op)]
        self.callees = {op.result: resolve_callees(function.index, op, summaries.flow, analysis) for op in self.calls}
        names = {'add', 'rnd', 'setmetatable'} | {kind.builtin for kind in ir.IteratorKind}
        names.update(name for callees in self.callees.values() for name in callees.builtins)
        self.builtins = {name: builtin_effects(name, summaries) for name in names}
        # what a call does itself, and what it does with the callees' effects it was last given: both are asked again
        # at every round until the summaries settle, and by codegen for every call after
        self.local_calls: dict[ir.Value, Effects] = {}
        self.instantiated: dict[ir.Value, tuple[tuple[Effects, ...], Effects]] = {}
        self.local = Effects()
        for op in operations:
            self.local = self.local.join(self.effect(op))

    def get(self, value: ir.Value) -> Origins:
        return self.origins.get(value, frozenset())

    def put(self, value: ir.Value, origins: Origins) -> None:
        self.origins[value] = self.get(value) | origins

    def follow(self, op: ir.Operation) -> None:
        match op:
            case ir.Load(result, GlobalRef() as binding):
                self.put(result, frozenset({GlobalTable(binding)}))
            case ir.Load(result, UpvalueRef(var)):
                self.put(result, frozenset({CapturedTable(var)}))
            case ir.Load(result, LocalRef(var) as binding):
                # a closure sharing the variable can have stored any table in it
                self.put(result, self.aliases.get(binding, frozenset()) | (frozenset({UNKNOWN_TABLE}) if var.boxed else frozenset()))
            case ir.Load(result, ir.Cell() as cell):
                self.put(result, self.aliases.get(cell, frozenset()))
            case ir.Store(LocalRef() | ir.Cell() as binding, value):
                self.aliases[binding] = self.aliases.get(binding, frozenset()) | self.get(value)
            case ir.Allocate(result, source, _):
                self.put(result, frozenset({FreshTable(source.expression)}))
            case ir.LoadIndex(result, owner, _, _):
                # a field of a table is put down to the table itself; a field of a fresh one could be anything
                self.put(result, frozenset(_reached(origin) for origin in self.get(owner)))
            case ir.Phi(result, incoming):
                self.put(result, frozenset(o for _, value in incoming for o in self.get(value)))
            case ir.Alias(result, value) | ir.SetMetatable(result, value, _) | ir.IteratorState(result, _, value) | ir.Pick(result, value, 0):
                self.put(result, self.get(value))
            case ir.Pick(result, _, _) | ir.Call(result, _, _, _) | ir.Variadic(result) | ir.Random(result, _) \
                    | ir.IteratorNext(result, _, _, _, _, _) | ir.IteratorControl(result, _, _) | ir.Compute(result, _, _):
                self.put(result, frozenset({UNKNOWN_TABLE}))

    def instantiate(self, effects: Effects, arguments: ir.Arguments) -> Effects:
        def roots(origins: Origins) -> Origins:
            result: set[TableOrigin] = set()
            for origin in origins:
                if not isinstance(origin, (Parameter, Reached)):
                    result.add(origin)
                elif origin.index >= len(arguments.prefix):
                    if arguments.tail is not None:
                        result.add(UNKNOWN_TABLE)
                elif isinstance(origin, Parameter):
                    result.update(self.get(arguments.prefix[origin.index]))
                else:
                    # what the caller built holds tables older than it, so through its fields it is no longer fresh
                    result.update(_reached(argument) for argument in self.get(arguments.prefix[origin.index]))
            return frozenset(result)

        return replace(effects, table_reads=roots(effects.table_reads), table_writes=roots(effects.table_writes),
                       array_writes=roots(effects.array_writes))

    def runs_code(self, op: ir.Operation) -> bool:
        return self.flow.operation_facts[operation_key(op)].invokes

    def builtin(self, name: str, *arguments: ir.Value) -> Effects:
        return self.instantiate(self.builtins[name], ir.Arguments(arguments))

    def call_effect(self, op: Invocation, functions: dict[int, FunctionRecord]) -> Effects:
        effects = tuple(_settled(functions[function]) for function in self.callees[op.result].functions)
        made = self.instantiated.get(op.result)
        if made is not None and all(map(operator.is_, made[0], effects)):
            return made[1]
        result = Effects.joined([self.call_local(op), *(self.instantiate(effect, known_passed(op)) for effect in effects)])
        self.instantiated[op.result] = effects, result
        return result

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


def infer_effects(lowered: dict[int, ir.Function], analyses: FunctionAnalyses) -> tuple[dict[int, FunctionRecord], EffectSummaries]:
    types = analyses.summaries
    scans = {fid: FunctionEffects(function, analyses.body(fid), types)
             for fid, function in lowered.items()}
    callers: dict[int, list[tuple[int, Invocation]]] = defaultdict(list)
    for fid, scan in scans.items():
        for call in scan.calls:
            for callee in scan.callees[call.result].functions:
                callers[callee].append((fid, call))
    # a function does what it does itself and what its callees do with what it passes them, and a callee's effects
    # reach each call of it as only what they gained since they last did: a call taking in its callees' whole
    # effects again whenever one of them grows costs the effects' size at every step, and when every call can
    # reach most functions the cart's functions are one cycle that grows a step at a time
    gathered = {fid: GatheredEffects(scan.local) for fid, scan in scans.items()}
    # what each function gained that its callers haven't taken in, callees first, so a chain of calls is settled
    # in one pass up it
    gains: dict[int, Effects] = {}
    callees = {fid: [callee for call in scan.calls for callee in scan.callees[call.result].functions]
               for fid, scan in scans.items()}
    for component in call_components(lowered, callees):
        for fid in component.members:
            gains[fid] = scans[fid].local
    pending = deque(gains)
    while pending:
        callee = pending.popleft()
        gained = gains.pop(callee)
        for caller, call in callers[callee]:
            new = gathered[caller].add(scans[caller].instantiate(gained, known_passed(call)))
            if new is None:
                continue
            if caller in gains:
                gains[caller] = gains[caller].join(new)
                continue
            gains[caller] = new
            pending.append(caller)
    found = {fid: replace(record, effect=gathered[fid].effects() if fid in gathered else Effects())
             for fid, record in types.functions.items()}
    return found, EffectSummaries(scans)


def borrowed_loops(writes: "TableWrites", function: ir.Function) -> frozenset[int]:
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
        written = Writes.joined(writes.of(function.index, op) for block in domain.body for op in block.operations)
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
