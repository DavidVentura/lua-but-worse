from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Optional, Sequence, TypeGuard, TypeVar, cast

from . import ir
from .builtin_facts import Builtin
from .known import settle
from .lattice import Body, Shapes
from .resolve import Binding, LocalRef
from .table_facts import Access, TableFacts
from .flow_facts import OperationKey, Ran, Reach, body_ran, operation_key
from .table_writes import KeyClass, OperationEffect, OperationEffects, TableWrites, Writes
from .valueflow import Context, Primitive, Table, ValueFlow


@dataclass(frozen=True)
class ExecutableCode:
    function: ir.Function[ir.Lowered]
    reach: Reach


def executable(function: ir.Function[ir.Solved], flow: ValueFlow, facts: Mapping[str, Builtin]) -> ExecutableCode:
    reached, edges = flow.reached(function.index, Body.GENERIC), flow.edges(function.index, Body.GENERIC)
    blocks = [_pruned(block, tuple(op for position, op in enumerate(block.operations) if reached.at(block, position)),
                      reached.at(block, len(block.operations)), edges)
              for block in function.blocks if reached.at(block, 0)]
    if not blocks:
        blocks = [ir.Block(function.blocks[0].index, (), ir.Unreachable())]
    blocks, calls, folded = _folded(function, blocks, flow)
    lowered, walking_calls, walked_made = walked(function, blocks, flow)
    # what walking made of what folding made runs where the operation folding replaced ran
    made = {op: [new for made_op in ops for new in walked_made.get(id(made_op), (_kept(made_op),))]
            for op, ops in folded.items()} | {op: ops for op, ops in walked_made.items() if op not in folded}
    lowered = without_unfinished_constructors(reverse_postorder(lowered))
    settled = settle(ir.Function(index=function.index, params=function.params, variadic=function.variadic,
                                 blocks=tuple(lowered), regions=function.regions, has_goto=function.has_goto,
                                 expressions=function.expressions, calls=calls | walking_calls,
                                 frame_storage=function.frame_storage, result_storage=function.result_storage),
                     flow, Body.GENERIC, facts).function
    return ExecutableCode(settled, _reach(function, flow, made))


def _reach(function: ir.Function[ir.Solved], flow: ValueFlow,
           made: Mapping[int, Sequence[ir.Operation[ir.Lowered]]]) -> Reach:
    # what lowering made in place of an operation runs where that one ran; what settle, growing constructors,
    # forwarding and storage make later keeps the operation_key of the operation it replaces
    found: dict[frozenset[tuple[int, int]], Ran] = {}
    reach: dict[Context, Ran] = {}
    for context in flow.body_contexts(function.index, Body.GENERIC):
        points = flow.context_points.get(context)
        if points is None:
            continue
        ran = found.get(points.positions)
        if ran is None:
            ran = found[points.positions] = Ran(
                frozenset(key for op in points.operations(function)
                          for key in ([operation_key(new) for new in made[id(op)]] if id(op) in made
                                      else [operation_key(op)])),
                frozenset(block.index for block in function.blocks if points.at(block, 0)),
                frozenset(block.index for block in function.blocks if points.at(block, len(block.operations))))
        reach[context] = ran
    return reach


def specialised(function: ir.Function[ir.Lowered], reach: Reach, flow: ValueFlow, facts: Mapping[str, Builtin],
                body: Body) -> ir.Function[ir.Lowered]:
    ran = body_ran(reach, flow.body_contexts(function.index, body))
    edges = flow.edges(function.index, body)
    blocks = [_pruned(block, tuple(op for op in block.operations if operation_key(op) in ran.operations),
                      block.index in ran.finished, edges)
              for block in function.blocks if block.index in ran.entered]
    if not blocks:
        blocks = [ir.Block(function.blocks[0].index, (), ir.Unreachable())]
    blocks = without_unfinished_constructors(reverse_postorder(blocks))
    # a body of known kinds can run less than the generic one storage was planned for
    return settle(replace(function, blocks=tuple(blocks), unreachable=()), flow, body, facts).function


def _pruned(block: ir.Block[ir.Stage], operations: tuple[ir.Operation[ir.Stage], ...], finished: bool,
            edges: frozenset[tuple[int, int]]) -> ir.Block[ir.Stage]:
    operations = tuple(replace(op, incoming=tuple((source, value) for source, value in op.incoming
                                                 if (source, block.index) in edges))
                       if isinstance(op, ir.Phi) else op for op in operations)
    end = block.end
    if not finished:
        end = ir.Unreachable()
    elif isinstance(end, ir.Branch):
        targets = tuple(target for target in ir.successors(end) if (block.index, target) in edges)
        if not targets:
            end = ir.Unreachable()
        elif len(set(targets)) == 1:
            end = ir.Jump(targets[0])
    return replace(block, operations=operations, end=end)


def _folded(function: ir.Function[ir.Solved], blocks: list[ir.Block[ir.Solved]], flow: ValueFlow) \
        -> tuple[list[ir.Block[ir.Solved]], dict[int, ir.Invocation], dict[int, list[ir.Operation[ir.Solved]]]]:
    """The blocks with each builtin call the flow folded the same everywhere it ran made what it gave
    (ValueFlow.folded_calls): its results picked are those values, passed on as arguments they are those
    arguments, and appended to a constructor they are stored in it. Also gives the calls by source without those,
    and by id what each operation it replaced became."""
    folded = {result: call for (fid, result), call in flow.folded_calls.items() if fid == function.index}
    if not folded:
        return blocks, dict(function.calls), {}

    def spread(arguments: ir.Arguments) -> ir.Arguments:
        if arguments.tail is None or arguments.tail not in folded:
            return arguments
        return ir.Arguments(arguments.prefix + folded[arguments.tail].results)

    made: dict[int, list[ir.Operation[ir.Solved]]] = {}
    allocations = {op.result: op for block in blocks for op in block.operations if isinstance(op, ir.Allocate)}
    for block in blocks:
        for op in block.operations:
            if isinstance(op, ir.Call) and op.result in folded:
                made[id(op)] = list(folded[op.result].operations)
            elif isinstance(op, ir.AppendResults) and op.bundle in folded:
                made[id(op)] = list(folded[op.bundle].appended)
                allocation = allocations[op.owner]
                made[id(allocation)] = [ir.spread_allocation(allocation, op.start, len(folded[op.bundle].results))]
            elif isinstance(op, ir.Pick) and op.bundle in folded:
                results = folded[op.bundle].results
                # a result folding made as the value picking it is there already
                made[id(op)] = [] if op.index < len(results) and results[op.index] == op.result \
                    else [ir.Alias(op.result, results[op.index])] if op.index < len(results) \
                    else [ir.Constant(op.result, None)]
            elif isinstance(op, (ir.Call, ir.Append)) and op.arguments is not None and op.arguments.tail in folded:
                made[id(op)] = [replace(op, arguments=spread(op.arguments))]
    rewritten = [ir.Block(block.index, tuple(new for op in block.operations for new in made.get(id(op), (op,))),
                          ir.Return(spread(block.end.values), block.end.source)
                          if isinstance(block.end, ir.Return) else block.end)
                 for block in blocks]
    calls = {source: ir.Invocation(call.result, call.target, spread(call.arguments))
             for source, call in function.calls.items() if call.result not in folded}
    return rewritten, calls, made


def _kept(op: ir.Operation[ir.Solved]) -> ir.Operation[ir.Lowered]:
    # lowering keeps the very operation where it changes nothing, so what the solve found of it by its first result
    # or by its id (flow_facts.operation_key) still holds
    return cast(ir.Operation[ir.Lowered], op)


def walked(function: ir.Function[ir.Solved], blocks: list[ir.Block[ir.Solved]],
           flow: ValueFlow) -> tuple[list[ir.Block[ir.Lowered]], dict[int, ir.Invocation],
                                     dict[int, list[ir.Operation[ir.Lowered]]]]:
    """The blocks with each generic for made the loop value-flow found it to be (ValueFlow.walk): a builtin's loop
    walking its table, or the call of its function at each step. A loop all(), pairs() or ipairs() start walks the
    call's first argument without the call being made, and the values it gave are then the loop's own. What goes
    comes after the last call of its block, the loop's builtin that always returns, so the operations after it keep
    the points the flow reached them at. A call that is foreach's loop is that loop, and the call its body makes
    is then the one of its source; any other call keeps none of its loop. Also gives those calls by source, and by
    id, what each operation it replaced became."""
    fid = function.index
    starts = {op.result: op for block in blocks for op in block.operations if isinstance(op, ir.IterationStart)}
    if not starts:
        return [ir.Block(block.index, tuple(map(_kept, block.operations)), block.end) for block in blocks], {}, {}
    walks = {value: flow.walk(fid, start.loop) for value, start in starts.items()}
    definitions = {result: op for block in blocks for op in block.operations for result in ir.results(op)}
    uses: dict[ir.Value, int] = {}
    for block in blocks:
        for op in list(block.operations) + [block.end]:
            for value in ir.operands(op):
                uses[value] = uses.get(value, 0) + 1
    made: dict[int, list[ir.Operation[ir.Lowered]]] = {}

    def nil_called(value: ir.Value) -> Optional[ir.Value]:
        return value if Primitive.NIL in flow.value(fid, value) else None

    def becomes(op: ir.Operation[ir.Solved], *operations: ir.Operation[ir.Lowered]) -> None:
        made[id(op)] = list(operations)

    lowered = {block.index: block for block in function.blocks}
    by_index = {block.index: block for block in blocks}
    # where a call is no loop, the operations after it in its block, and its loop's blocks, are gone
    ends: dict[int, ir.Jump] = {}
    gone: set[int] = set()
    walking_calls: dict[int, ir.Invocation] = {}
    for value, start in starts.items():
        if start.origin != ir.IterationOrigin.CALL:
            continue
        kind = walks[value]
        assert start.call is not None and start.argument is not None, "a call's loop starts from it and its first argument"
        call = definitions[start.call]
        assert isinstance(call, ir.Call)
        block = next(block for block in blocks if start in block.operations)
        assert isinstance(block.end, ir.Jump), "a call's loop starts where its block ends"
        header = lowered[block.end.target]
        assert isinstance(header.end, ir.Branch)
        if kind is not None:
            # foreach gives nothing, which the statement's call still picks its first of
            becomes(call, ir.Constant(call.result, None))
            called = nil_called(call.target.value) if isinstance(call.target, ir.Indirect) else None
            becomes(start, ir.IteratorState(start.result, kind, start.argument, called))
            body = by_index.get(header.end.yes)
            if body is not None:
                each = next(op for op in body.operations if isinstance(op, ir.Call))
                walking_calls[start.loop] = ir.Invocation(each.result, each.target, each.arguments)
            continue
        for op in block.operations[block.operations.index(call) + 1:]:
            becomes(op)
        ends[block.index] = ir.Jump(header.end.no)
        gone.update((header.index, header.end.yes))
        assert not any(isinstance(op, ir.Phi) for op in by_index[header.end.no].operations)

    for value, start in starts.items():
        if start.origin == ir.IterationOrigin.CALL:
            continue
        kind = walks[value]
        argument = definitions.get(start.argument) if start.argument is not None else None
        # the call's first argument picked from the trailing call it was given, for the loop alone to walk
        if isinstance(argument, ir.Pick) and uses[argument.result] == 1 and not (kind is not None and kind.called):
            becomes(argument)
        if kind is None:
            becomes(start)
            continue
        if not kind.called:
            becomes(start, ir.IteratorState(start.result, kind, start.invariant, nil_called(start.function)))
            continue
        assert start.call is not None and start.argument is not None
        call = definitions[start.call]
        assert isinstance(call, ir.Call)
        called = nil_called(call.target.value) if isinstance(call.target, ir.Indirect) else None
        becomes(call)
        for picked in (start.function, start.invariant):
            assert isinstance(definitions[picked], ir.Pick) and uses[picked] == 1, "a loop's own value used elsewhere"
            becomes(definitions[picked])
        becomes(definitions[start.control], ir.IteratorState(start.result, kind, start.argument, called))
        if kind.metamethod is not None:
            becomes(start, ir.IteratorControl(start.control, kind, start.result))
        else:
            becomes(start, ir.Constant(start.control, None))
    for block in blocks:
        for op in block.operations:
            if isinstance(op, ir.IterationStep) and block.index not in gone:
                start, kind = starts[op.start], walks[op.start]
                if kind is None:
                    becomes(op, ir.step_call(start, op))
                else:
                    becomes(op, ir.IteratorNext(op.result, kind, start.result, op.control,
                                                kind == ir.IteratorKind.ALL and op.may_equal, op.loop))
    return [ir.Block(block.index, tuple(new for op in block.operations for new in made.get(id(op), (_kept(op),))),
                     ends.get(block.index, block.end))
            for block in blocks if block.index not in gone], walking_calls, made


def without_unfinished_constructors(blocks: list[ir.Block[ir.Lowered]]) -> list[ir.Block[ir.Lowered]]:
    """The blocks without the constructors whose last store never runs: a field value that always fails leaves a
    table nothing but the constructor's own stores ever sees. A folded table is built with what it holds."""
    needed = {op.result: len(op.keys) or op.fields for block in blocks for op in block.operations
              if isinstance(op, ir.Allocate) and not isinstance(op, ir.FoldedAllocate) and (op.keys or op.positional)}
    finished = {op.owner for block in blocks for op in block.operations
                if isinstance(op, ir.StoreIndex) and op.slot is not None and op.slot == needed[op.owner] - 1}
    unfinished = needed.keys() - finished
    if not unfinished:
        return blocks
    kept = [replace(block, operations=tuple(
        op for op in block.operations
        if not (isinstance(op, ir.Allocate) and op.result in unfinished)
        and not (isinstance(op, ir.StoreIndex) and op.slot is not None and op.owner in unfinished)))
        for block in blocks]
    assert not any(value in unfinished for block in kept for op in block.operations for value in ir.operands(op)), \
        "an unfinished constructor's table is used by more than its own stores"
    return kept


def reverse_postorder(blocks: list[ir.Block[ir.Lowered]]) -> list[ir.Block[ir.Lowered]]:
    """The blocks with each after every block that dominates it. Code is emitted in this order, and once paths
    that never run are gone, a block can be dominated by one the lowering made after it: the arm of an `if` whose
    other arm always fails dominates the code after the `if`."""
    by_index = {block.index: block for block in blocks}
    order = []
    visited = {blocks[0].index}
    stack = [(blocks[0].index, iter(ir.successors(blocks[0].end)))]
    while stack:
        index, successors = stack[-1]
        successor = next((s for s in successors if s not in visited), None)
        if successor is None:
            stack.pop()
            order.append(by_index[index])
            continue
        visited.add(successor)
        stack.append((successor, iter(ir.successors(by_index[successor].end))))
    assert len(order) == len(blocks), "a block that runs is reached from the entry"
    return order[::-1]


Field = tuple[ir.Value, bytes | int, ir.IndexMode]
Fields = dict[Field, ir.Value]
Locals = dict[LocalRef | ir.Cell, ir.Value]
Known = tuple[Fields, Locals, dict[ir.Value, ir.Value]]


class _Forwarding:
    def __init__(self, fid: int, function: ir.Function[ir.Lowered], writes: TableWrites,
                 operations: Mapping[OperationKey, OperationEffect],
                 flow: ValueFlow):
        self.fid, self.function, self.flow, self.writes, self.operations = fid, function, flow, writes, operations
        self.constants = {op.result: op.value for block in function.blocks for op in block.operations
                          if isinstance(op, ir.Constant) and isinstance(op.value, (bytes, int))
                          and not isinstance(op.value, bool)}
        self.tables = TableFacts(flow)
        self.plain_owners: dict[tuple[ir.Value, ir.IndexMode], bool] = {}
        # every field any state has known, by the allocation sites of its owner and its key, so a write finds the
        # fields it may change without going through every field known, of its table or any other
        self.at_site: dict[int, dict[bytes | int, set[Field]]] = {}

    @staticmethod
    def tracked(binding: Binding | ir.Cell) -> TypeGuard[LocalRef | ir.Cell]:
        # a closure sharing a boxed local can change it whenever code runs
        return isinstance(binding, ir.Cell) or isinstance(binding, LocalRef) and not binding.var.boxed

    def plain(self, owner: ir.Value, mode: ir.IndexMode) -> bool:
        """Whether every table the value can be accesses its own fields, and it's never a string. Anything
        else it can be fails to index, so once a read or write of it went through, it was one of those tables."""
        if (owner, mode) not in self.plain_owners:
            values = self.flow.value(self.fid, owner)
            # a string's field is a piece of it, which the runtime lends from a ring that later reads overwrite
            self.plain_owners[owner, mode] = self.tables.plain(values, mode)
        return self.plain_owners[owner, mode]

    def field(self, owner: ir.Value, key: ir.Value, mode: ir.IndexMode, same: dict[ir.Value, ir.Value]) -> Optional[Field]:
        constant = self.constants.get(key)
        if constant is None or not self.plain(owner, mode):
            return None
        if mode == ir.IndexMode.RAW and self.plain(owner, ir.IndexMode.LUA):
            mode = ir.IndexMode.LUA
        return same.get(owner, owner), constant, mode

    def present(self, owner: ir.Value, key: ir.Value, same: dict[ir.Value, ir.Value], fields: Fields) -> Optional[ir.Value]:
        """What a read of a table whose metatables can redirect it gives, where the table itself holds the key: the
        value it was last given here, which isn't nil, so __index isn't asked."""
        constant = self.constants.get(key)
        if constant is None or self.plain(owner, ir.IndexMode.LUA) or not self.plain(owner, ir.IndexMode.RAW):
            return None
        stored = fields.get((same.get(owner, owner), constant, ir.IndexMode.RAW))
        if stored is None or Primitive.NIL in self.flow.value(self.fid, stored):
            return None
        return stored

    def landing(self, owner: ir.Value, key: ir.Value, same: dict[ir.Value, ir.Value]) -> Optional[Field]:
        """The field a write of a table whose metatables have __index stores to, where none of them has a __newindex
        that could take it: the table's own, as a raw write's."""
        constant = self.constants.get(key)
        if constant is None or self.plain(owner, ir.IndexMode.LUA) or not self.plain(owner, ir.IndexMode.RAW):
            return None
        sites = frozenset(value.site for value in self.flow.value(self.fid, owner) if isinstance(value, Table))
        writing = self.tables.indexing(Shapes(sites), ir.IndexMode.LUA, constant if isinstance(constant, bytes) else None,
                                       Access.WRITE)
        if writing.invokes or writing.redirected.unknown or writing.redirected.sites:
            return None
        return same.get(owner, owner), constant, ir.IndexMode.RAW

    def written(self, op: ir.Operation[ir.Lowered]) -> Writes:
        return self.operations[operation_key(op)].writes

    def kept(self, fields: Fields, writes: Writes) -> None:
        """Forgets the known fields the writes may change."""
        # a long run of operations writing nothing known mustn't copy every field known at each
        for write in writes.writes:
            # a call can write to tables of hundreds of sites, of which few have fields known
            if len(self.at_site) < len(write.sites):
                written = ((site, write.sites[site]) for site in self.at_site if site in write.sites)
            else:
                written = ((site, keys) for site, keys in write.sites.items() if site in self.at_site)
            for site, keys in written:
                by_key = self.at_site[site]
                # a known field's key is a constant, which only these classes of keys overlap
                if KeyClass.ANY in keys:
                    changed = list(by_key)
                else:
                    changed = [key for key in keys if not isinstance(key, KeyClass)]
                    if KeyClass.NUMBERS in keys:
                        changed += [key for key in by_key if isinstance(key, int)]
                    if KeyClass.STRINGS in keys:
                        changed += [key for key in by_key if isinstance(key, bytes)]
                for key in changed:
                    for field in by_key.get(key, ()):
                        fields.pop(field, None)

    def known(self, fields: Fields, field: Field, value: ir.Value) -> None:
        for site in self.writes.sites(self.fid, field[0]):
            self.at_site.setdefault(site, {}).setdefault(field[1], set()).add(field)
        fields[field] = value

    @staticmethod
    def mentioned(known: Known) -> set[ir.Value]:
        """The values a state mentions. In a block run from it, an operation's results can only be among what's known
        already when it runs again, which means they were in what the block started from: it defines nothing twice,
        and uses nothing before defining it."""
        fields, locals_, same = known
        found = {value for (owner, _, _), value in fields.items() for value in (owner, value)}
        found.update(locals_.values())
        found.update(same.keys())
        found.update(same.values())
        return found

    def step(self, op: ir.Operation[ir.Lowered], known: Known, mentioned: set[ir.Value]) -> Optional[ir.Alias[ir.Lowered]]:
        """Steps the state over the operation, changing it in place: a block runs on a copy of its own, as copying
        every field known at each operation of a long block would take time growing with its square. `mentioned` is
        what the state the block started from mentions."""
        fields, locals_, same = known
        # in a loop an operation defines its results again, so what was known of their last values no longer holds
        defined = set(ir.results(op))
        if not mentioned.isdisjoint(defined):
            for field in [field for field, value in fields.items() if field[0] in defined or value in defined]:
                del fields[field]
            for local in [local for local, value in locals_.items() if value in defined]:
                del locals_[local]
            for value in [value for value, origin in same.items() if value in defined or origin in defined]:
                del same[value]
        match op:
            case ir.Load(result, binding) if self.tracked(binding):
                if binding in locals_:
                    same[result] = locals_[binding]
                else:
                    locals_[binding] = result
                return None
            case ir.Store(binding, value, _) if self.tracked(binding):
                locals_[binding] = same.get(value, value)
                return None
            case ir.Alias(result, value) | ir.SetMetatable(result, value, _) | ir.Pick(result, value, 0):
                same[result] = same.get(value, value)
                return None
            case ir.LoadIndex(result, owner, key, ir.IndexMode.LUA) if (stored := self.present(owner, key, same, fields)) is not None:
                return ir.Alias(result, stored)
            case ir.LoadIndex(result, owner, key, mode) if (read := self.field(owner, key, mode, same)) is not None:
                if read in fields:
                    return ir.Alias(result, fields[read])
                self.known(fields, read, result)
                return None
            case ir.StoreIndex(owner, key, value, mode) if (stored_field := self.field(owner, key, mode, same)) is not None:
                # a write by one key changes no other key, of this table or any other; the owner's metatables
                # cannot redirect this write, so __newindex can't run here
                self.kept(fields, self.written(op))
                self.known(fields, stored_field, value)
                return None
            case ir.StoreIndex(owner, key, value, ir.IndexMode.LUA) if (landed := self.landing(owner, key, same)) is not None:
                self.kept(fields, self.written(op))
                self.known(fields, landed, value)
                return None
        writes = self.written(op)
        if writes.anything:
            fields.clear()
            return None
        self.kept(fields, writes)
        return None

    def run(self) -> dict[tuple[int, int], ir.Value]:
        # every operation of the lowered code is one some context ran (executable)
        blocks = {block.index: block for block in self.function.blocks}
        entry = self.function.blocks[0].index
        # the executable blocks end only where the flow went, and a call that is no loop goes on past what the
        # flow saw as its loop's blocks
        successors = {index: set(ir.successors(block.end)) for index, block in blocks.items()}
        predecessors: dict[int, set[int]] = {index: set() for index in blocks}
        for source, targets in successors.items():
            for target in targets:
                predecessors[target].add(source)
        ins: dict[int, Known] = {}
        outs: dict[int, Known] = {}
        queue = deque([entry])
        pending = {entry}
        while queue:
            index = queue.popleft()
            pending.remove(index)
            incoming = [outs[p] for p in predecessors[index] if p in outs]
            if index == entry:
                incoming.append(({}, {}, {}))
            if not incoming:
                continue
            known = self.meet(incoming)
            if index in ins:
                known = self.meet([ins[index], known])
            if ins.get(index) == known and index in outs:
                continue
            ins[index] = known
            mentioned = self.mentioned(known)
            known = self.copy(known)
            for op in blocks[index].operations:
                self.step(op, known, mentioned)
            if outs.get(index) == known:
                continue
            outs[index] = known
            for target in successors[index] - pending:
                queue.append(target)
                pending.add(target)
        replacements: dict[tuple[int, int], ir.Value] = {}
        for index, known in ins.items():
            mentioned = self.mentioned(known)
            known = self.copy(known)
            for position, op in enumerate(blocks[index].operations):
                alias = self.step(op, known, mentioned)
                if alias is not None:
                    replacements[index, position] = alias.value
        return replacements

    @staticmethod
    def copy(known: Known) -> Known:
        fields, locals_, same = known
        return dict(fields), dict(locals_), dict(same)

    @staticmethod
    def meet(states: list[Known]) -> Known:
        return (_common([fields for fields, _, _ in states]), _common([locals_ for _, locals_, _ in states]),
                _common([same for _, _, same in states]))


K = TypeVar("K")


def _common(maps: list[dict[K, ir.Value]]) -> dict[K, ir.Value]:
    """What every one of maps holds alike."""
    first, *rest = maps
    return {item: value for item, value in first.items() if all(other.get(item) == value for other in rest)}


def forwarding(functions: dict[int, ir.Function[ir.Lowered]], writes: TableWrites, operations: OperationEffects,
               flow: ValueFlow) -> Mapping[int, Mapping[tuple[int, int], ir.Value]]:
    return MappingProxyType({fid: MappingProxyType(_Forwarding(fid, function, writes, operations[fid], flow).run())
                             for fid, function in functions.items()})
