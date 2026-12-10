"""Which values and locals of a function the code the emitter writes still reads at each point, found before it runs:
what dies there is released there. It shares liveness.solve with the colouring of a coroutine frame's locals."""
from dataclasses import dataclass
from types import MappingProxyType
from typing import AbstractSet, Iterator, Mapping, Sequence

from . import ir
from .bindings import BindingKind, Bindings, Live, is_local
from .flow_facts import operation_key
from .idioms import Idioms
from .liveness import solve
from .resolve import FunctionInfo
from .uses import Uses


@dataclass(frozen=True)
class Step:
    """What one operation reads and sets of what liveness follows, which the solve, the walk back through each block
    and the release plan all take."""
    # what it reads, with what each borrowed one was read from
    read: frozenset[Live]
    # the values it reads with their sources, and the locals it uses
    used: frozenset[Live]
    # the locals it sets, and what it gives with them
    bound: frozenset[Live]
    defined: frozenset[Live]


@dataclass(frozen=True)
class Liveness:
    info: FunctionInfo
    blocks: Mapping[int, ir.Block[ir.Lowered]]
    used: Uses
    held: Bindings
    idioms: Idioms
    # what is live on entry to each block and on leaving it
    live_in: Mapping[int, frozenset[Live]]
    live_out: Mapping[int, frozenset[Live]]
    # by block, each operation's step
    steps: Mapping[int, tuple[Step, ...]]

    def binding_uses(self, op: ir.Operation[ir.Lowered]) -> set[Live]:
        # a box is in use while anything reads it, writes through it or a closure captures it
        match op:
            case ir.Load(result, binding) if is_local(binding, self.info) and result in self.used:
                return {binding}
            case ir.Store(binding, _, False) if self.held.kind(binding) == BindingKind.BOX:
                return {binding}
            case ir.Store(binding, _, _) if operation_key(op) in self.idioms.appends:
                return {binding}
            case ir.Closure(_, captures, _):
                return {c.binding for c in captures if isinstance(c, ir.CaptureCell) and is_local(c.binding, self.info)}
        return set()

    def binding_definitions(self, op: ir.Operation[ir.Lowered]) -> set[Live]:
        if isinstance(op, ir.Store) and is_local(op.binding, self.info) \
                and (op.fresh or self.held.kind(op.binding) != BindingKind.BOX):
            return {op.binding}
        return set()

    def with_sources(self, items: AbstractSet[Live]) -> set[Live]:
        # a borrowed value is only as alive as what it was read from
        result, pending = set(items), list(items)
        while pending:
            item = pending.pop()
            for source in self.held.borrows.get(item, ()):
                if source not in result:
                    result.add(source)
                    pending.append(source)
        return result

    def phi_inputs(self, block: ir.Block[ir.Lowered]) -> set[Live]:
        inputs: set[Live] = set()
        for successor in ir.successors(block.end):
            for op in self.blocks[successor].operations:
                if isinstance(op, ir.Phi):
                    inputs |= {v for pred, v in op.incoming if pred == block.index}
        return inputs

    def block_liveness(self, block: ir.Block[ir.Lowered]) -> Iterator[tuple[set[Live], set[Live]]]:
        """What is live after each operation, and before it, in order."""
        uses_at: Sequence[AbstractSet[Live]] = self.used.by_position[block.index]
        count = len(block.operations)
        live = set(self.live_out[block.index]) | self.phi_inputs(block)
        live |= self.with_sources(uses_at[count])
        # only what each operation changes is kept, and the two sets given are changed in place by it: a set per
        # operation would grow with the operations times what is live across them, which a long block building the
        # cart's data makes too much to hold, or to copy
        changes: list[tuple[set[Live], set[Live]]] = []
        steps = self.steps[block.index]
        for i in range(count - 1, -1, -1):
            step = steps[i]
            used = step.used
            defined = {item for item in step.defined if item in live and item not in used}
            dying = {item for item in used if item not in live}
            live -= defined
            live |= dying
            changes.append((defined, dying))
        before, after = live, set(live)
        for defined, dying in reversed(changes):
            after -= dying
            after |= defined
            yield after, before
            before -= dying
            before |= defined


def liveness(function: ir.Function[ir.Lowered], info: FunctionInfo, used: Uses, held: Bindings,
             idioms: Idioms) -> Liveness:
    blocks = MappingProxyType({block.index: block for block in function.blocks})
    found = Liveness(info, blocks, used, held, idioms, MappingProxyType({}), MappingProxyType({}), MappingProxyType({}))
    use_sets: dict[int, set[Live]] = {}
    def_sets: dict[int, set[Live]] = {}
    steps: dict[int, tuple[Step, ...]] = {}
    for block in function.blocks:
        uses_at = used.by_position[block.index]
        block_used: set[Live] = set()
        defined: set[Live] = set()
        block_steps = []
        for i, op in enumerate(block.operations):
            sourced = found.with_sources(uses_at[i])
            bindings = found.binding_uses(op)
            # a borrowed value's sources are live with it, which taking them of the union takes of each part
            read = frozenset(sourced | found.with_sources(bindings))
            bound = frozenset(found.binding_definitions(op))
            block_steps.append(Step(read, frozenset(sourced | bindings), bound, frozenset(ir.results(op)) | bound))
            for item in read:
                if item not in defined:
                    block_used.add(item)
            defined |= block_steps[-1].defined
        steps[block.index] = tuple(block_steps)
        end = found.with_sources(uses_at[len(block.operations)])
        block_used |= end - defined
        use_sets[block.index], def_sets[block.index] = block_used, defined

    def phi_results(index: int) -> set[Live]:
        return {op.result for op in blocks[index].operations if isinstance(op, ir.Phi)}

    # a phi's result is defined on entry to its block, so predecessors don't keep it alive
    live_in, live_out = solve(function.blocks, use_sets, def_sets, lambda target, live: live - phi_results(target))
    return Liveness(info, blocks, used, held, idioms,
                    MappingProxyType({index: frozenset(live) for index, live in live_in.items()}),
                    MappingProxyType({index: frozenset(live) for index, live in live_out.items()}),
                    MappingProxyType(steps))
