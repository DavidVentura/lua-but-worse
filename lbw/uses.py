"""Where the code the emitter writes reads each value of a function, and how each call's or the varargs' results are
taken: by picks, or all at once by the one operation they trail."""
from dataclasses import dataclass
from types import MappingProxyType
from typing import AbstractSet, Mapping, Optional

from . import ir
from .definitions import Position
from .flow_facts import operation_key
from .idioms import Idioms, end_inputs, operation_inputs

# operations that do nothing but give a value, so none is written for a value nothing uses
UNUSED_SKIPPED = (ir.Load, ir.Pick, ir.Alias, ir.Closure, ir.Constant)

# what a block runs: its operations, then its end
Node = ir.Operation[ir.Lowered] | ir.Terminator


@dataclass(frozen=True)
class Uses:
    # where the code written reads each value, a block's end being at the index past its operations; a value no
    # code reads has none
    at: Mapping[ir.Value, tuple[Position, ...]]
    # where what holds each value is read too: an alias or a pick reads the value it is of
    storage: Mapping[ir.Value, frozenset[Position]]
    # by block, the values read at each of its positions, its end last
    by_position: Mapping[int, tuple[frozenset[ir.Value], ...]]

    def __contains__(self, value: ir.Value) -> bool:
        return value in self.at


@dataclass(frozen=True)
class Bundle:
    picks: int                          # how many leading results are picked
    consumer: Optional[Node]            # the operation taking every result as its trailing arguments
    fixed: int                          # how many values that consumer puts before them
    # by index, how many picks of that result something reads
    pick_counts: Mapping[int, int]


def value_uses(function: ir.Function[ir.Lowered], idioms: Idioms, walks: AbstractSet[ir.Value]) -> Uses:
    blocks = {block.index: block for block in function.blocks}
    found: dict[ir.Value, list[Position]] = {}
    for block in function.blocks:
        for i, op in enumerate(block.operations):
            where = Position(block.index, i)
            if operation_key(op) in idioms.folded:
                continue
            if isinstance(op, ir.StoreIndex) and operation_key(op) in idioms.constructors:
                where = idioms.constructor_ends[idioms.constructors[operation_key(op)].owner]
                # the table only exists once its last store builds it: a table nothing reads after that dies
                # there, not at its Allocate
                if where == (block.index, i):
                    found.setdefault(op.owner, []).append(where)
            for value in operation_inputs(op, idioms, walks):
                found.setdefault(value, []).append(where)
            if isinstance(op, ir.Phi):
                for predecessor, value in op.incoming:
                    if predecessor in blocks:
                        found.setdefault(value, []).append(Position(predecessor, len(blocks[predecessor].operations)))
        for value in end_inputs(block.end):
            found.setdefault(value, []).append(Position(block.index, len(block.operations)))
    # a read whose result nothing uses writes no code, so what it reads isn't used there either: a statement's
    # call is picked from by picks nothing reads, which would keep its result alive past the call
    reads = [(Position(block.index, i), op) for block in function.blocks for i, op in enumerate(block.operations)
             if isinstance(op, UNUSED_SKIPPED) and operation_key(op) not in idioms.folded]
    dropped: set[Position] = set()
    changed = True
    while changed:
        changed = False
        for where, op in reads:
            if op.result in found or where in dropped:
                continue
            dropped.add(where)
            for value in operation_inputs(op, idioms, walks):
                found[value].remove(where)
                if not found[value]:
                    del found[value]
                    changed = True
    by_position: dict[int, list[set[ir.Value]]] = {block.index: [set() for _ in range(len(block.operations) + 1)]
                                                   for block in function.blocks}
    for value, positions in found.items():
        for b, p in positions:
            by_position[b][p].add(value)
    return Uses(MappingProxyType({value: tuple(positions) for value, positions in found.items()}),
                _storage_uses(function, found),
                MappingProxyType({b: tuple(map(frozenset, sets)) for b, sets in by_position.items()}))


def _storage_uses(function: ir.Function[ir.Lowered],
                  found: Mapping[ir.Value, list[Position]]) -> Mapping[ir.Value, frozenset[Position]]:
    aliases = {}
    for block in function.blocks:
        for op in block.operations:
            if isinstance(op, ir.Alias):
                aliases[op.result] = op.value
            elif isinstance(op, ir.Pick):
                aliases[op.result] = op.bundle
    storage = {value: set(positions) for value, positions in found.items()}
    for value, positions in found.items():
        seen = {value}
        while value in aliases:
            value = aliases[value]
            assert value not in seen, "cyclic storage aliases"
            seen.add(value)
            storage.setdefault(value, set()).update(positions)
    return MappingProxyType({value: frozenset(positions) for value, positions in storage.items()})


def _trailing_arguments(op: Node) -> list[ir.Arguments]:
    match op:
        case ir.Call(_, _, arguments, _):
            return [arguments]
        case ir.Return(values, _):
            return [values]
        case ir.Append(_, _, _, arguments) if arguments is not None:
            return [arguments]
    return []


def result_bundles(function: ir.Function[ir.Lowered], used: Uses) -> Mapping[ir.Value, Bundle]:
    """Of each call's, the varargs' and each loop step's results, how many are picked and what takes them all."""
    made = {op.result for block in function.blocks for op in block.operations
            if isinstance(op, (ir.Call, ir.Variadic, ir.IteratorNext))}
    picks: dict[ir.Value, int] = {}
    counts: dict[ir.Value, dict[int, int]] = {}
    consumers: dict[ir.Value, tuple[Node, int]] = {}
    for block in function.blocks:
        for node in (*block.operations, block.end):
            if isinstance(node, ir.Pick) and node.bundle in made and node.result in used:
                picks[node.bundle] = max(picks.get(node.bundle, 0), node.index + 1)
                counted = counts.setdefault(node.bundle, {})
                counted[node.index] = counted.get(node.index, 0) + 1
            for arguments in _trailing_arguments(node):
                if arguments.tail is not None and arguments.tail in made:
                    assert arguments.tail not in consumers, "results expanded twice"
                    consumers[arguments.tail] = (node, len(arguments.prefix))
            if isinstance(node, ir.AppendResults):
                consumers[node.bundle] = (node, 0)
    found = {}
    for bundle in made:
        consumer, fixed = consumers.get(bundle, (None, 0))
        found[bundle] = Bundle(picks.get(bundle, 0), consumer, fixed, MappingProxyType(counts.get(bundle, {})))
    return MappingProxyType(found)
