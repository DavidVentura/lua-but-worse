from dataclasses import dataclass, field, replace
from typing import Callable, Optional

from . import ir
from .resolve import FunctionInfo, GlobalRef, LocalRef, Resolution, UpvalueRef
from .effect_facts import CapturedTable, Effects, FreshTable, GlobalTable, Origins, Parameter, Reached, TableOrigin, UNKNOWN_TABLE, builtin_effects, runs_code
from .storage import Allocation, FunctionStorage
from .lattice import Body
from .types import TypeAnalysis
from .lattice import TypeSummaries


ITERATOR_BUILTINS = {kind: name for name, kind in ir.ITERATORS.items()}


@dataclass(frozen=True)
class EffectSummaries:
    functions: dict[int, Effects]
    scans: dict[int, "_FunctionEffects"] = field(default_factory=dict)


def _reached(origin: TableOrigin) -> TableOrigin:
    """Where a table found in a field of one from origin comes from."""
    match origin:
        case FreshTable():
            return UNKNOWN_TABLE
        case Parameter(index):
            return Reached(index)
    return origin


class _FunctionEffects:
    def __init__(self, function: ir.Function, analysis: TypeAnalysis):
        self.flow = analysis.flow
        self.summaries = analysis.summaries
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
        self.calls = [op for op in operations if isinstance(op, ir.Call) and isinstance(op.target, ir.Direct)]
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
            case ir.Alias(result, value) | ir.SetMetatable(result, value, _) | ir.IteratorState(result, _, value):
                self.put(result, self.get(value))
            case ir.Pick(result, _, _) | ir.Call(result, _, _, _) | ir.Variadic(result) | ir.Random(result, _) \
                    | ir.IteratorNext(result, _, _, _, _, _) | ir.IteratorControl(result, _, _) | ir.Compute(result, _, _, _):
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
        return runs_code(op, self.summaries, self.flow.invokes)

    def builtin(self, name: str, *arguments: ir.Value) -> Effects:
        return self.instantiate(builtin_effects(name, self.summaries), ir.Arguments(arguments))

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
                return Effects(table_writes=self.get(owner),
                               array_writes=self.get(owner) if self.flow.may_be_element_key(key) else frozenset(),
                               may_error=True, callbacks=self.runs_code(op))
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
            case ir.Call(_, ir.Direct(), _, _):
                # the callee's own effects are added once the summaries settle
                return Effects(may_error=True)
            case ir.Call(_, ir.Builtin(name), arguments, _):
                return self.instantiate(builtin_effects(name, self.summaries), arguments).join(Effects(may_error=True))
            case ir.Call(_, ir.Indirect() | ir.Method(), _, _):
                return Effects(unknown=True, may_error=True)
            case ir.IteratorState(_, kind, table):
                return self.builtin(ITERATOR_BUILTINS[kind], table)
            case ir.IteratorNext(_, _, state, _, _, _):
                return Effects(table_reads=self.get(state), may_error=True, callbacks=self.runs_code(op))
            case ir.NumericState():
                return Effects(may_error=True)
        return Effects()


def infer_effects(res: Resolution, lowered: dict[int, ir.Function], known_globals: dict[str, FunctionInfo],
                  is_builtin: Callable[[str], bool], types: TypeSummaries) -> EffectSummaries:
    types = replace(types, effects=None)
    scans = {fid: _FunctionEffects(function, TypeAnalysis(res, is_builtin, types, known_globals).analyze(
        function, types.parameters(fid, Body.GENERIC))) for fid, function in lowered.items()}
    current = EffectSummaries({fid: Effects() for fid in lowered}, scans)
    while True:
        found = {}
        for fid, scan in scans.items():
            effect = scan.local
            for call in scan.calls:
                effect = effect.join(scan.instantiate(current.functions[call.target.function], call.arguments))
            found[fid] = effect
        if found == current.functions:
            return current
        current = EffectSummaries(found, scans)


def _loop_body(function: ir.Function, header: ir.Block) -> list[ir.Block]:
    blocks = {block.index: block for block in function.blocks}
    assert isinstance(header.end, ir.Branch)
    seen, pending = {header.index, header.end.no}, [header.end.yes]
    body = []
    while pending:
        index = pending.pop()
        if index in seen:
            continue
        seen.add(index)
        body.append(blocks[index])
        pending += ir.successors(blocks[index].end)
    return body


def borrowed_loops(effects: EffectSummaries, function: ir.Function, storage: FunctionStorage,
                   summaries: TypeSummaries) -> frozenset[int]:
    # an all() loop whose body can't write the walked table's integer keys keeps every element in that table, so
    # each one can be lent to the body without counting a reference
    scan = effects.scans[function.index]
    states = {op.result: op for block in function.blocks for op in block.operations if isinstance(op, ir.IteratorState)}
    found = set()
    for header in function.blocks:
        loops = [op for op in header.operations if isinstance(op, ir.IteratorNext) and op.kind == ir.IteratorKind.ALL]
        if not loops:
            continue
        table = storage.values.get(states[loops[0].state].table, frozenset())
        effect = Effects()
        written: list[Optional[ir.Value]] = []
        for block in _loop_body(function, header):
            for op in block.operations:
                effect = effect.join(scan.effect(op))
                match op:
                    case ir.StoreIndex(owner, key, _, _) if scan.flow.may_be_element_key(key):
                        written.append(owner)
                    case ir.Append(owner, _, _, _) | ir.AppendResults(owner, _, _):
                        written.append(owner)
                    case ir.Call(_, ir.Direct(callee) | ir.Builtin(callee) as target, arguments, _):
                        own = effects.functions[callee] if isinstance(target, ir.Direct) \
                            else builtin_effects(callee, summaries)
                        effect = effect.join(scan.instantiate(own, arguments))
                        for origin in own.array_writes:
                            # a table the callee builds itself is new, so it isn't the one being walked
                            if isinstance(origin, FreshTable):
                                continue
                            written.append(arguments.prefix[origin.index]
                                           if isinstance(origin, Parameter) and origin.index < len(arguments.prefix)
                                           else None)
        if effect.invalidates_all_bindings:
            continue
        # each written table must be one this function built and kept to itself, and not the one being walked
        if all(w is not None and storage.values.get(w) and all(
                isinstance(o, Allocation) and o not in storage.retained and o not in table
                for o in storage.values[w]) for w in written):
            found.add(loops[0].loop)
    return frozenset(found)
