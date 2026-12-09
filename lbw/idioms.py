"""The shapes of code the emitter writes as one, found before it runs: runs of tables built from the cart's data,
strings built a piece at a time, tonum of a join, a constructor's stores, and definitions of globals nothing reads.
Each operation another one does the work of is folded into it and writes no code of its own."""
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import AbstractSet, Mapping, Optional, TypeGuard

from . import ir
from .definitions import Definitions, Position
from .flow_facts import FunctionFacts, OperationKey, operation_key
from .lattice import ANY, NUM, STR
from .resolve import Binding, FunctionInfo, GlobalRef, LocalRef
from .results import ResultCount


@dataclass(frozen=True)
class DataRun:
    """Folded tables built once (ir.Construction.DATA), one after another, built from the cart's data where the first
    of them is."""
    # each after the tables it holds
    tables: tuple[ir.FoldedAllocate[ir.Lowered], ...]
    # the tables they hold that the run doesn't make: tables built before it
    inputs: tuple[ir.Value, ...]


@dataclass(frozen=True)
class ConstructorStore:
    """A store of a constructor's value into the table it builds, at its slot (ir.StoreIndex.slot)."""
    owner: ir.Value
    slot: int


@dataclass(frozen=True)
class Idioms:
    # operations whose work another one does, which write no code of their own
    folded: frozenset[OperationKey]
    # each run of ir.Construction.DATA tables, by its first FoldedAllocate, which builds them all: the others are
    # folded into it
    data_runs: Mapping[OperationKey, DataRun]
    # `s = s .. parts` on a string local, by its store, which appends the parts to the local's bytes
    appends: Mapping[OperationKey, tuple[ir.Value, ...]]
    # of the parts appended, those that are chr of a number, appended as that number's byte
    chr_bytes: Mapping[ir.Value, ir.Value]
    # tonum(a .. b), by its call, which reads the number from the parts' bytes
    joined_numbers: Mapping[OperationKey, tuple[ir.Value, ...]]
    # a constructor's stores, and where each constructor's last store is, which builds its table
    constructors: Mapping[OperationKey, ConstructorStore]
    constructor_ends: Mapping[ir.Value, Position]
    # by constructor, the value each of its slots is stored, in slot order
    constructor_values: Mapping[ir.Value, tuple[ir.Value, ...]]


def _built_from_data(op: ir.Operation[ir.Lowered]) -> TypeGuard[ir.FoldedAllocate[ir.Lowered]]:
    return isinstance(op, ir.FoldedAllocate) and op.construction == ir.Construction.DATA


def operation_inputs(op: ir.Operation[ir.Lowered], idioms: Idioms, walks: AbstractSet[ir.Value]) -> list[ir.Value]:
    """The values the code written for an operation reads, given what is written as one (Idioms) and the loops that
    walk their table themselves (walks.walk_steps)."""
    key = operation_key(op)
    if key in idioms.folded:
        return []
    if key in idioms.data_runs:
        return list(idioms.data_runs[key].inputs)
    match op:
        case ir.FoldedAllocate(held=held):
            return list(held)
        case ir.Load() | ir.Constant() | ir.Variadic() | ir.Line() | ir.Allocate():
            return []
        case ir.Store(_, value):
            if key in idioms.appends:
                return [idioms.chr_bytes.get(part, part) for part in idioms.appends[key]]
            return [value]
        case ir.LoadIndex(_, owner, index, _):
            return [owner, index]
        case ir.StoreIndex(owner, index, value, _):
            if key in idioms.constructors:
                return [index, value]
            return [owner, index, value]
        case ir.Compute(_, _, operands):
            return list(operands)
        case ir.ReadMemory(_, address, _):
            return [address]
        case ir.Phi():
            return []
        case ir.Alias(_, value):
            return [value]
        case ir.Append(owner, value, position, arguments):
            inputs = [owner, value] + ([position] if position is not None else [])
            return inputs + [v for v in (arguments.values() if arguments is not None else ()) if v not in inputs]
        case ir.AppendResults(owner, _, bundle):
            return [owner, bundle]
        case ir.Random(_, owner):
            return [owner]
        case ir.SetMetatable(_, owner, metatable):
            return [owner, metatable]
        case ir.Pick(_, bundle, _):
            return [bundle]
        case ir.Closure(_, captures, _):
            return [c.value for c in captures if isinstance(c, ir.CaptureValue)]
        case ir.Retain(values):
            return list(values)
        case ir.Call(_, target, arguments, _):
            if key in idioms.joined_numbers:
                return list(idioms.joined_numbers[key])
            inputs = list(arguments.values())
            if isinstance(target, ir.Indirect):
                inputs.insert(0, target.value)
            return inputs
        case ir.IteratorState(_, _, table, called):
            return [table] if called is None else [called, table]
        case ir.IteratorControl(_, _, state):
            return [state]
        case ir.IteratorNext(_, kind, state, control, _, _):
            # a loop over the table itself keeps its own place in it rather than reading the control value
            return [state] if kind == ir.IteratorKind.ALL or state in walks else [state, control]
        case ir.NumericState(_, start, stop, step):
            return [start, stop, step]
        case ir.NumericNext(state, _, _):
            return [state]
        case ir.CallsSelf(_, function):
            return [function]
    raise AssertionError(op)


def end_inputs(end: ir.Terminator) -> list[ir.Value]:
    match end:
        case ir.Branch(value, _, _, _):
            return [value]
        case ir.Return(values, _):
            return list(values.values())
    return []


def _use_counts(function: ir.Function[ir.Lowered], idioms: Idioms, walks: AbstractSet[ir.Value]) -> dict[ir.Value, int]:
    counts: dict[ir.Value, int] = {}
    for block in function.blocks:
        used = [v for op in block.operations for v in operation_inputs(op, idioms, walks)]
        used += [v for op in block.operations if isinstance(op, ir.Phi) for _, v in op.incoming]
        for value in used + end_inputs(block.end):
            counts[value] = counts.get(value, 0) + 1
    return counts


def _constructors(function: ir.Function[ir.Lowered]) \
        -> tuple[Mapping[OperationKey, ConstructorStore], Mapping[ir.Value, Position],
                 Mapping[ir.Value, tuple[ir.Value, ...]]]:
    found: dict[OperationKey, ConstructorStore] = {}
    ends: dict[ir.Value, Position] = {}
    values: dict[ir.Value, tuple[ir.Value, ...]] = {}
    # a field value with and/or adds blocks, so a constructor's stores can span them
    pending: dict[ir.Value, list[Optional[ir.Value]]] = {}
    for block in function.blocks:
        for i, op in enumerate(block.operations):
            if isinstance(op, ir.Allocate) and not isinstance(op, ir.FoldedAllocate) and (op.keys or op.positional):
                pending[op.result] = [None] * (len(op.keys) or op.fields)
            elif isinstance(op, ir.StoreIndex) and op.slot is not None:
                found[operation_key(op)] = ConstructorStore(op.owner, op.slot)
                stored = pending[op.owner]
                assert stored[op.slot] is None, "each slot of a constructor is stored once"
                stored[op.slot] = op.value
                # finished at its last slot's store rather than once none is missing: a cart's data can be a
                # constructor of thousands, which looking through on every store would make quadratic
                if op.slot == len(stored) - 1:
                    del pending[op.owner]
                    ends[op.owner] = Position(block.index, i)
                    built = tuple(value for value in stored if value is not None)
                    assert len(built) == len(stored), "a constructor's slots are all stored by its last store"
                    values[op.owner] = built
    assert not pending, "a constructor's stores never finish"
    return MappingProxyType(found), MappingProxyType(ends), MappingProxyType(values)


def _unread_definitions(function: ir.Function[ir.Lowered], defined: Definitions,
                        unread_globals: AbstractSet[str]) -> frozenset[OperationKey]:
    found = set()
    for block in function.blocks:
        for op in block.operations:
            if isinstance(op, ir.Store) and isinstance(op.binding, GlobalRef) and op.binding.name in unread_globals:
                assert isinstance(defined[op.value].operation, ir.Closure), "an unread global is only defined"
                # a definition nothing reads: its closure then has no use either, so neither is made
                found.add(operation_key(op))
    return frozenset(found)


def _data_runs(function: ir.Function[ir.Lowered], defined: Definitions) \
        -> tuple[Mapping[OperationKey, DataRun], frozenset[OperationKey]]:
    """Each run of ir.Construction.DATA tables, by its first FoldedAllocate, and the others, which it builds."""
    runs: dict[OperationKey, DataRun] = {}
    folded: set[OperationKey] = set()
    for block in function.blocks:
        start = 0
        while start < len(block.operations):
            if not _built_from_data(block.operations[start]):
                start += 1
                continue
            end = start
            while end + 1 < len(block.operations) and _built_from_data(block.operations[end + 1]):
                end += 1
            tables = [op for op in block.operations[start:end + 1] if isinstance(op, ir.FoldedAllocate)]
            made = {table.result for table in tables}
            inputs = list(dict.fromkeys(value for table in tables for value in table.held if value not in made))
            for value in inputs:
                defined_in, defined_at = defined[value].position
                assert defined_in != block.index or defined_at < start, "a folded table holds what comes after it"
            runs[operation_key(tables[0])] = DataRun(tuple(tables), tuple(inputs))
            folded |= {operation_key(table) for table in tables[1:]}
            start = end + 1
    return MappingProxyType(runs), frozenset(folded)


class _Appends:
    """`s = s .. parts` on a string local appends the parts to the local's bytes at the store, so building a string
    a piece at a time doesn't make a string of every prefix; a chr only such a part uses appends its byte."""

    def __init__(self, function: ir.Function[ir.Lowered], facts: FunctionFacts, info: FunctionInfo,
                 defined: Definitions, counts: Mapping[ir.Value, int]):
        self.function, self.facts, self.info, self.defined, self.counts = function, facts, info, defined, counts
        self.appends: dict[OperationKey, tuple[ir.Value, ...]] = {}
        self.chr_bytes: dict[ir.Value, ir.Value] = {}
        self.folded: set[OperationKey] = set()

    def find(self) -> None:
        counts = self.counts
        for block in self.function.blocks:
            for position, store in enumerate(block.operations):
                if not isinstance(store, ir.Store) or not self.builds_string(store.binding):
                    continue
                found = self.defined.get(store.value)
                if found is None or counts.get(store.value) != 1:
                    continue
                at, compute = found.position.block, found.operation
                if at != block.index or not isinstance(compute, ir.Compute) or compute.operator != ir.Operator.CONCATENATE:
                    continue
                if self.facts.operation_facts[operation_key(compute)].invokes:
                    continue
                head = self.defined.get(compute.inputs[0])
                if head is None or head.position.block != block.index or counts.get(compute.inputs[0]) != 1:
                    continue
                if not isinstance(head.operation, ir.Load) or head.operation.binding != store.binding:
                    continue
                # the append happens at the store, so the local must hold what the head read until then
                between = block.operations[head.position.at + 1:position]
                if any(isinstance(op, ir.Store) and op.binding == store.binding for op in between):
                    continue
                parts = self.parts(compute.inputs[1:], block.index)
                self.appends[operation_key(store)] = parts
                self.folded.add(operation_key(compute))
                for part in parts:
                    self.chr_byte(part)

    def parts(self, inputs: tuple[ir.Value, ...], block: int) -> tuple[ir.Value, ...]:
        # `s ..= a .. b` is `s = s .. (a .. b)`: joining strings and numbers is associative, so the inner join's
        # parts are appended in its place
        parts = []
        for value in inputs:
            found = self.defined.get(value)
            inner = found.operation if found is not None and found.position.block == block else None
            if not isinstance(inner, ir.Compute) or inner.operator != ir.Operator.CONCATENATE \
                    or self.counts.get(value) != 1 or self.facts.operation_facts[operation_key(inner)].invokes:
                parts.append(value)
                continue
            self.folded.add(operation_key(inner))
            parts += self.parts(inner.inputs, block)
        return tuple(parts)

    def chr_byte(self, part: ir.Value) -> None:
        pick = self.defined.operation(part)
        if not isinstance(pick, ir.Pick) or pick.index != 0 or self.counts.get(part) != 1:
            return
        call = self.defined.operation(pick.bundle)
        if not isinstance(call, ir.Call) or call.target != ir.Builtin("chr") or self.counts.get(pick.bundle) != 1:
            return
        # the code is either its one argument or the one result of a call in the tail
        if self.facts.argument_count(call.arguments) != ResultCount(1) or self.facts.arguments(call.arguments, 1) != [NUM]:
            return
        self.chr_bytes[part] = call.arguments.values()[0]
        self.folded |= {operation_key(pick), operation_key(call)}

    def builds_string(self, binding: Binding | ir.Cell) -> bool:
        if not isinstance(binding, LocalRef) or binding.var.func is not self.info:
            return False
        if binding.var.boxed or binding in self.function.params:
            return False
        return self.facts.var_types.get(id(binding.var), ANY) == STR


def _joined_numbers(function: ir.Function[ir.Lowered], facts: FunctionFacts, defined: Definitions,
                    counts: Mapping[ir.Value, int]) -> tuple[Mapping[OperationKey, tuple[ir.Value, ...]], frozenset[OperationKey]]:
    """tonum(a .. b) reads the number from the parts' bytes at the call, so the string they join into, which
    nothing else sees, is never made."""
    joined: dict[OperationKey, tuple[ir.Value, ...]] = {}
    folded: set[OperationKey] = set()
    for block in function.blocks:
        for position, call in enumerate(block.operations):
            if not isinstance(call, ir.Call) or call.target != ir.Builtin("tonum"):
                continue
            if call.arguments.tail is not None or len(call.arguments.prefix) != 1:
                continue
            parts = call.arguments.prefix[0]
            found = defined.get(parts)
            if found is None or counts.get(parts) != 1:
                continue
            (at, index), compute = found.position, found.operation
            if at != block.index or not isinstance(compute, ir.Compute) or compute.operator != ir.Operator.CONCATENATE:
                continue
            if facts.operation_facts[operation_key(compute)].invokes:
                continue
            # the parts are read at the call, so nothing between may change what they hold
            if not all(isinstance(op, (ir.Line, ir.Constant)) for op in block.operations[index + 1:position]):
                continue
            joined[operation_key(call)] = compute.inputs
            folded.add(operation_key(compute))
    return MappingProxyType(joined), frozenset(folded)


def idioms(function: ir.Function[ir.Lowered], facts: FunctionFacts, info: FunctionInfo, defined: Definitions,
           walks: AbstractSet[ir.Value], unread_globals: AbstractSet[str]) -> Idioms:
    """What of the function is written as one, each found with the uses those found before it leave: appends see
    the data runs, and joined numbers see the appends."""
    constructors, constructor_ends, constructor_values = _constructors(function)
    data_runs, run_folded = _data_runs(function, defined)
    found = Idioms(_unread_definitions(function, defined, unread_globals) | run_folded, data_runs, MappingProxyType({}),
                   MappingProxyType({}), MappingProxyType({}), constructors, constructor_ends,
                   constructor_values)
    appends = _Appends(function, facts, info, defined, _use_counts(function, found, walks))
    appends.find()
    found = replace(found, folded=found.folded | appends.folded, appends=MappingProxyType(appends.appends),
                    chr_bytes=MappingProxyType(appends.chr_bytes))
    joined, joined_folded = _joined_numbers(function, facts, defined, _use_counts(function, found, walks))
    return replace(found, folded=found.folded | joined_folded, joined_numbers=joined)
