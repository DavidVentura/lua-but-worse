from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from . import ir
from .calls import resolve as resolve_callees
from .resolve import GlobalRef, LocalRef, UpvalueRef
from .effect_facts import CapturedTable, Effects, FreshTable, GlobalTable, Origins, Parameter, Reached, TableOrigin, UNKNOWN_TABLE, builtin_effects
from .lattice import FunctionRecord
from .types import FunctionAnalyses
from .flow_facts import FunctionFacts, operation_key


if TYPE_CHECKING:
    from .table_writes import TableWrites


ITERATOR_BUILTINS = {kind: name for name, kind in ir.ITERATORS.items()}


@dataclass(frozen=True)
class EffectSummaries:
    scans: dict[int, "_FunctionEffects"] = field(default_factory=dict)

    def call(self, function: int, op: ir.Call, records: dict[int, FunctionRecord]) -> Effects:
        return self.scans[function].call_effect(op, records)


def _reached(origin: TableOrigin) -> TableOrigin:
    """Where a table found in a field of one from origin comes from."""
    match origin:
        case FreshTable():
            return UNKNOWN_TABLE
        case Parameter(index):
            return Reached(index)
    return origin


class _FunctionEffects:
    def __init__(self, function: ir.Function, analysis: FunctionFacts, summaries):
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
        self.callees = {op.result: resolve_callees(function.index, op, summaries.flow)
                        for op in operations if isinstance(op, ir.Call)}
        names = {'add', 'rnd', 'setmetatable'} | set(ITERATOR_BUILTINS.values())
        names.update(name for callees in self.callees.values() for name in callees.builtins)
        self.builtins = {name: builtin_effects(name, summaries) for name in names}
        self.calls = [op for op in operations if isinstance(op, ir.Call)]
        self.local = Effects()
        for op in operations:
            self.local = self.local.join(self.effect(op))

    def get(self, value: ir.Value) -> Origins:
        return self.origins.get(value, frozenset())

    def put(self, value: ir.Value, origins: Origins):
        self.origins[value] = self.get(value) | origins

    def follow(self, op: ir.Operation):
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

    def runs_code(self, op) -> bool:
        return self.flow.operation_facts[operation_key(op)].invokes

    def builtin(self, name: str, *arguments: ir.Value) -> Effects:
        return self.instantiate(self.builtins[name], ir.Arguments(arguments))

    def call_effect(self, op: ir.Call, functions: dict[int, FunctionRecord]) -> Effects:
        callees = self.callees[op.result]
        result = self.call_local(op)
        for function in callees.functions:
            effect = functions[function].effect
            assert effect is not None
            result = result.join(self.instantiate(effect, op.arguments))
        return result

    def call_local(self, op: ir.Call) -> Effects:
        callees = self.callees[op.result]
        result = Effects(unknown=callees.unknown, may_error=True,
                         callbacks=self.flow.operation_facts[operation_key(op)].lookup)
        for name in callees.builtins:
            result = result.join(self.instantiate(self.builtins[name], op.arguments))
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
            case ir.Compute():
                return Effects(callbacks=self.runs_code(op), may_error=True)
            case ir.ReadMemory():
                return Effects(external=True, may_error=True)
            case ir.Call():
                # the callee's own effects are added once the summaries settle
                return self.call_local(op)
            case ir.IteratorState(_, kind, table):
                return self.builtin(ITERATOR_BUILTINS[kind], table)
            case ir.IteratorNext(_, _, state, _, _, _):
                return Effects(table_reads=self.get(state), may_error=True, callbacks=self.runs_code(op))
            case ir.NumericState():
                return Effects(may_error=True)
        return Effects()


def infer_effects(lowered: dict[int, ir.Function], analyses: FunctionAnalyses) -> tuple[dict[int, FunctionRecord], EffectSummaries]:
    types = analyses.summaries
    scans = {fid: _FunctionEffects(function, analyses.body(fid), types)
             for fid, function in lowered.items()}
    current = {fid: replace(record, effect=Effects()) for fid, record in types.functions.items()}
    while True:
        found = {}
        for fid, scan in scans.items():
            effect = scan.local
            for call in scan.calls:
                effect = effect.join(scan.call_effect(call, current))
            found[fid] = replace(current[fid], effect=effect)
        for fid in current.keys() - found.keys():
            found[fid] = current[fid]
        if found == current:
            return current, EffectSummaries(scans)
        current = found


def _loop_body(function: ir.Function, header: ir.Block, loop: ir.IteratorNext) -> list[ir.Block]:
    blocks = {block.index: block for block in function.blocks}
    # pruning leaves a jump when the loop never exits or never runs its body, and nothing when no step returns;
    # the body is told apart by its first operations picking the step's values
    match header.end:
        case ir.Branch(_, yes, no, _):
            seen, pending = {header.index, no}, [yes]
        case ir.Jump(target) if any(isinstance(op, ir.IterationPick) and op.bundle == loop.result
                                    for op in blocks[target].operations):
            seen, pending = {header.index}, [target]
        case ir.Jump(_) | ir.Unreachable():
            return []
        case end:
            raise AssertionError(f"loop header ending in {end}")
    body = []
    while pending:
        index = pending.pop()
        if index in seen:
            continue
        seen.add(index)
        body.append(blocks[index])
        pending += ir.successors(blocks[index].end)
    return body


def borrowed_loops(writes: "TableWrites", function: ir.Function) -> frozenset[int]:
    # an all() loop whose body can't write the walked table's integer keys keeps every element in that table, so
    # each one can be lent to the body without counting a reference; a pairs loop walks every key, so its body
    # mustn't write any, which also leaves each entry where the loop's next step looks for it
    from .table_writes import ANY_KEY, NUMBER_KEYS, Writes

    states = {op.result: op for block in function.blocks for op in block.operations if isinstance(op, ir.IteratorState)}
    found = set()
    for header in function.blocks:
        loops = [op for op in header.operations
                 if isinstance(op, ir.IteratorNext) and op.kind in (ir.IteratorKind.ALL, ir.IteratorKind.PAIRS)]
        if not loops:
            continue
        table = writes.sites(function.index, states[loops[0].state].table)
        if not table:
            continue
        written = Writes.joined(writes.of(function.index, op)
                                for block in _loop_body(function, header, loops[0]) for op in block.operations)
        # a table the callee builds itself is new, so it isn't the one being walked
        # each written table must be one whose keys cannot overlap those being walked
        if not written.affects(table, NUMBER_KEYS if loops[0].kind == ir.IteratorKind.ALL else ANY_KEY):
            found.add(loops[0].loop)
    return frozenset(found)
