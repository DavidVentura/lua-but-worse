"""How a function holds each of its locals, and what each value it reads without a reference of its own borrows
from, found before the emitter runs."""
from dataclasses import dataclass
from enum import Enum, auto
from types import MappingProxyType
from typing import AbstractSet, Mapping, Optional, Sequence, TypeGuard

from . import ir
from .definitions import Definitions
from .flow_facts import FunctionFacts, operation_key
from .idioms import Idioms
from .lattice import ANY, NUM, SCALAR, only
from .liveness import color_locals
from .resolve import Binding, FunctionInfo, LocalRef, Var

# what liveness follows: values, and the bindings a frame holds references in
Live = ir.Value | Binding | ir.Cell


class BindingKind(Enum):
    SLOT = auto()       # an owned slot of the frame
    NUM = auto()        # a C number, of a local only ever a number
    SCALAR = auto()     # an rt_value never holding a reference
    BOX = auto()        # a box a closure shares
    BUILDER = auto()    # a string built a piece at a time (idioms appends)
    PARAM = auto()      # the caller's argument, borrowed for the whole call
    ELEMENT = auto()    # a loop variable lending what its loop's step gave


@dataclass(frozen=True)
class Bindings:
    # by local or cell of the function, how it is held: a parameter none is given is the caller's argument, else a
    # slot when reassigned
    kinds: Mapping[LocalRef | ir.Cell, BindingKind]
    # what each borrowed value or element local was read from, which it is only as alive as
    borrows: Mapping[Live, tuple[Live, ...]]
    # the calls a generic for makes of its iterator at its own statement, by that statement's expression
    loop_steps: frozenset[int]
    # in a coroutine frame, the shared field of each number or scalar local whose life never overlaps the others'
    colors: Mapping[Var, str]

    def kind(self, item: Live) -> Optional[BindingKind]:
        """How a local of the function is held; nothing for anything else."""
        return self.kinds.get(item) if isinstance(item, (LocalRef, ir.Cell)) else None


def is_local(binding: Binding | ir.Cell, info: FunctionInfo) -> TypeGuard[LocalRef | ir.Cell]:
    return isinstance(binding, ir.Cell) or isinstance(binding, LocalRef) and binding.var.func is info


def _is_loop_step(op: ir.Call[ir.Lowered], defined: Definitions) -> bool:
    # the call a generic for makes reads its control variable from the loop's cell
    control = op.arguments.prefix[1] if len(op.arguments.prefix) == 2 else None
    source = defined.operation(control) if control is not None else None
    return isinstance(source, ir.Load) and isinstance(source.binding, ir.Cell)


def _value_borrows(function: ir.Function[ir.Lowered], info: FunctionInfo,
                   walks: AbstractSet[ir.Value]) -> dict[Live, tuple[Live, ...]]:
    borrows: dict[Live, tuple[Live, ...]] = {}
    for block in function.blocks:
        for op in block.operations:
            match op:
                case ir.Load(result, binding) if is_local(binding, info):
                    borrows[result] = (binding,)
                case ir.LoadIndex(result, owner, _, ir.IndexMode.LUA):
                    borrows[result] = (owner,)
                case ir.Alias(result, value):
                    borrows[result] = (value,)
                case ir.Pick(result, bundle, _):
                    borrows[result] = (bundle,)
                case ir.IteratorNext(result, ir.IteratorKind.ALL, state, _, _, _):
                    borrows[result] = (state,)
                case ir.IteratorNext(result, _, state, _, _, _) if state in walks:
                    borrows[result] = (state,)
    return borrows


def _borrowed_element(binding: LocalRef, stores: Sequence[ir.Store[ir.Lowered]], defined: Definitions,
                      loop_steps: AbstractSet[int]) -> bool:
    # a loop variable lends what the iterator gave until its next step overwrites it
    if binding.var.reassigned or len(stores) != 1:
        return False
    source = defined.operation(stores[0].value)
    if not isinstance(source, ir.Pick):
        return False
    step = defined.operation(source.bundle)
    return isinstance(step, ir.IteratorNext) or isinstance(step, ir.Call) and step.source.expression in loop_steps


def bindings(function: ir.Function[ir.Lowered], facts: FunctionFacts, info: FunctionInfo, defined: Definitions,
             idioms: Idioms, walks: AbstractSet[ir.Value], coroutine_body: bool, resumable: bool) -> Bindings:
    borrows = _value_borrows(function, info, walks)
    # generic for loops call their iterator at their own statement: those calls are loop steps too
    loop_steps = frozenset(op.source.expression for block in function.blocks for op in block.operations
                           if isinstance(op, ir.Call) and isinstance(op.target, (ir.Indirect, ir.Builtin))
                           and _is_loop_step(op, defined))
    kinds: dict[LocalRef | ir.Cell, BindingKind] = {}
    stored: dict[LocalRef | ir.Cell, list[ir.Store[ir.Lowered]]] = {}
    for block in function.blocks + function.unreachable:
        for op in block.operations:
            if isinstance(op, ir.Store) and is_local(op.binding, info):
                stored.setdefault(op.binding, []).append(op)
    params = {binding.var: i for i, binding in enumerate(function.params)}
    for binding in set(stored) | set(function.params):
        if isinstance(binding, ir.Cell):
            kinds[binding] = BindingKind.SLOT
            continue
        var = binding.var
        t = facts.var_types.get(id(var), ANY)
        if var.boxed:
            kinds[binding] = BindingKind.BOX
        elif any(operation_key(op) in idioms.appends for op in stored.get(binding, ())):
            kinds[binding] = BindingKind.BUILDER
        elif t == NUM:
            kinds[binding] = BindingKind.NUM
        elif only(t, SCALAR):
            kinds[binding] = BindingKind.SCALAR
        elif var in params and not var.reassigned and not coroutine_body:
            # a coroutine's arguments are held only by the coresume that starts it, and its frame outlives that
            kinds[binding] = BindingKind.PARAM
        elif _borrowed_element(binding, stored.get(binding, ()), defined, loop_steps):
            borrows[binding] = (stored[binding][0].value,)
            kinds[binding] = BindingKind.ELEMENT
        else:
            kinds[binding] = BindingKind.SLOT
    colors: dict[Var, str] = {}
    if resumable:
        # in a coroutine frame, locals whose lives never overlap share a field
        for kind, prefix in ((BindingKind.NUM, "n"), (BindingKind.SCALAR, "s")):
            variables = frozenset(b.var for b, k in kinds.items() if k == kind and isinstance(b, LocalRef))
            for var, color in color_locals(function, variables).items():
                colors[var] = f"{prefix}{color}"
    return Bindings(MappingProxyType(kinds), MappingProxyType(borrows), loop_steps, MappingProxyType(colors))
