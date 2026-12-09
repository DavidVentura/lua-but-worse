"""What a table built in a frame's storage can come to hold, which decides whether it counts references.

Nothing finds such a table when its frame returns: the compiler proved it dies before then, and each reference to it
is released where the code stops needing it. A table that holds something to release when it dies (a counted value,
a buffer its parts took from the pool, a metatable) has to know when its last reference goes, so it counts them.
One that can hold nothing of the kind needs no count at all, and its releases are tag tests that do nothing.
"""
from enum import Enum
from typing import TYPE_CHECKING, Callable, Mapping, Optional

from . import ir
from .bindings import BindingKind
from .resolve import LocalRef, UpvalueRef
from .flow_facts import operation_key
from .table_writes import Keys, OperationEffects, Writes, overlaps
from .valueflow import AbstractValue, Primitive, Str, ValueFlow

if TYPE_CHECKING:
    from .effects import FunctionEffects


class FrameTable(Enum):
    """rt_frame_table"""
    PLAIN = "RT_FRAME_PLAIN"
    COUNTED = "RT_FRAME_COUNTED"


def frame_table(flow: ValueFlow, site: int, layout_keys: Optional[frozenset[bytes]], lent: frozenset[bytes],
                releases_nothing: Callable[[AbstractValue], bool], keeps_sizes: bool) -> FrameTable:
    """How a table of site, built in a frame's storage with its layout's keys or, for a constructor of positional
    values, its elements there, counts references: PLAIN when nothing can make it hold anything to release. The
    lent keys hold what the table doesn't own, which it never releases. A table keeping Lua's sizes (rt_keep_sizes)
    can have holes, past which its elements are in a hash part."""
    if not all(releases_nothing(value) for value in flow.metatable(site)):
        return FrameTable.COUNTED
    keys = flow.table_keys(site)
    if layout_keys is None:
        # elements past those it was built with take an array from the pool, and any other key a hash part
        if keys - {Primitive.NUMBER} or flow.resized(site) or keeps_sizes:
            return FrameTable.COUNTED
        held = flow.elements(site)
    else:
        if any(not isinstance(key, Str) or key.value not in layout_keys for key in keys):
            return FrameTable.COUNTED
        held = frozenset().union(*(flow.field(site, key.value) for key in keys if key.value not in lent))
    if all(releases_nothing(value) for value in held):
        return FrameTable.PLAIN
    return FrameTable.COUNTED


def takes_arena(function: ir.Function[ir.Lowered]) -> bool:
    """Whether a function's tables in frame storage, or any it builds as it goes, come from the frame arena."""
    if function.frame_storage:
        return True
    return any(isinstance(op, ir.Allocate) and isinstance(op.storage, ir.ArenaStorage)
               or isinstance(op, (ir.Call, ir.Compute)) and isinstance(op.result_storage, ir.ArenaStorage)
               for block in function.blocks for op in block.operations)


def calling_into_arena(emitted: dict[int, list[ir.Function[ir.Lowered]]],
                       scans: Mapping[int, "FunctionEffects"]) -> frozenset[int]:
    """The functions some call of which can take from the frame arena: a call of a function that takes from it or
    calls into it, or of code the flow can't name, as a builtin calling back or a metamethod can be."""
    callees: dict[int, set[int]] = {}
    unnamed: set[int] = set()
    for fid, plans in emitted.items():
        scan = scans[fid]
        callees[fid] = set()
        for op in (op for block in plans[0].blocks for op in block.operations):
            called = scan.callees.get(op.result) if isinstance(op, (ir.Call, ir.Compute)) else None
            if called is None:
                if scan.runs_code(op):
                    unnamed.add(fid)
                continue
            if called.unknown or any(scan.builtins[name].callbacks for name in called.builtins):
                unnamed.add(fid)
            callees[fid] |= called.functions
    touching = {fid for fid, plans in emitted.items() if any(takes_arena(plan) for plan in plans)} | unnamed
    while True:
        grown = {fid for fid, called in callees.items() if fid not in touching and called & touching}
        if not grown:
            break
        touching |= grown
    return frozenset(fid for fid, called in callees.items() if fid in unnamed or called & touching)


def written_after_building(functions: Mapping[int, ir.Function[ir.Lowered]],
                           operations: OperationEffects) -> Optional[dict[int, Keys]]:
    """By allocation site, the keys anything but the constructor that builds a table may write to it, or None when
    some code the flow can't follow may write any table."""
    found: list[Writes] = []
    for fid, function in functions.items():
        for op in (op for block in function.blocks for op in block.operations):
            if isinstance(op, ir.StoreIndex) and op.slot is not None:
                continue
            written = operations[fid][operation_key(op)].writes
            if written.anything:
                return None
            found.append(written)
    return Writes.joined(found).sites()


def whole_call(definitions: Callable[[ir.Value], Optional[ir.Operation[ir.Lowered]]],
               kind_of: Callable[[LocalRef], Optional[BindingKind]],
               value: ir.Value) -> bool:
    """Whether the value is one the frame doesn't own and that something else keeps alive for the whole call: a
    parameter the backend borrows from the caller, or an upvalue never assigned, which the closure holds."""
    op = definitions(value)
    while isinstance(op, ir.Alias):
        op = definitions(op.value)
    if not isinstance(op, ir.Load):
        return False
    match op.binding:
        case LocalRef():
            return kind_of(op.binding) == BindingKind.PARAM
        case UpvalueRef(var):
            return not var.reassigned
    return False


def lendable(written: Optional[dict[int, Keys]], site: int, key: bytes) -> bool:
    """Whether the value a constructor of site gives key stays there as long as the table does."""
    return written is not None and not overlaps(written.get(site, frozenset()), frozenset({key}))


def own_frame_sites(plans: Mapping[int, list[ir.Function[ir.Lowered]]]) -> dict[int, ir.Allocate[ir.Lowered]]:
    """The constructor sites every plan of every function builds in that frame's own storage, by their constructor:
    never on the heap, nor where a caller says, which can be the heap."""
    found: dict[int, ir.Allocate[ir.Lowered]] = {}
    elsewhere: set[int] = set()
    for functions in plans.values():
        for op in (op for function in functions for block in function.blocks for op in block.operations):
            if not isinstance(op, ir.Allocate):
                continue
            if isinstance(op.storage, (ir.FrameStorage, ir.ArenaStorage)):
                found[op.source.expression] = op
            else:
                elsewhere.add(op.source.expression)
    return {site: op for site, op in found.items() if site not in elsewhere}
