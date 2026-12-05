"""How a shaped table keeps its fields. Each slot's kind follows from every value its key can hold, and a layout
sorts its slots by kind, so the runtime can tell a slot's kind from its index and the count of each kind, with no
table per slot. The compiler keeps the constructor's key order for everything it reasons about, and maps it to the
sorted order only where it writes C.
"""
from collections import Counter
from dataclasses import dataclass
from enum import Enum
from typing import Iterable, Mapping

from . import ir
from .builtin_facts import Builtin
from .calls import resolve
from .flow_facts import FunctionFacts
from .lattice import BOOL, FUN, NIL, NUM, STR, TAB
from .valueflow import Fn, Native, Table, ValueFlow


class SlotKind(Enum):
    # in the order the slots are laid out: widest first, so no slot needs padding to be aligned
    BOXED = 0
    # a fix32, with a bit in the table's presence bitmap saying whether it holds one or nil
    MAYBE_NUMBER = 1
    NUMBER = 2
    # handles, of which one value stands for nil; a kind each, as releasing a handle needs to know what it is
    STRING = 3
    TABLE = 4
    FUNCTION = 5
    # nil, false or true in a byte
    TRUTH = 6


def slot_kind(kinds: int) -> SlotKind:
    """The kind of a slot whose values have these kinds (lattice bits), nil among them if it can be absent."""
    if kinds == NUM:
        return SlotKind.NUMBER
    if kinds == NUM | NIL:
        return SlotKind.MAYBE_NUMBER
    for handle, kind in ((STR, SlotKind.STRING), (TAB, SlotKind.TABLE), (FUN, SlotKind.FUNCTION)):
        if kinds in (handle, handle | NIL):
            return kind
    # a slot nothing ever writes a value to holds nil alone, which a byte keeps
    if kinds and not kinds & ~(BOOL | NIL):
        return SlotKind.TRUTH
    # no kind at all is a slot only code nothing runs writes
    return SlotKind.BOXED


# bytes a slot of each unboxed kind takes
_SIZES = {SlotKind.MAYBE_NUMBER: 4, SlotKind.NUMBER: 4, SlotKind.STRING: 2, SlotKind.TABLE: 2, SlotKind.FUNCTION: 2,
          SlotKind.TRUTH: 1}


@dataclass(frozen=True)
class Placement:
    kind: SlotKind
    # a C expression: for a boxed slot its index among the table's values, for any other its offset in bytes
    offset: str
    # a maybe-number slot's bit in the presence bitmap
    bit: int


@dataclass(frozen=True)
class Layout:
    # in slot order
    keys: tuple[bytes, ...]
    kinds: tuple[SlotKind, ...]
    # the slot of each key, by its index in the constructor's keys
    slots: tuple[int, ...]

    def count(self, kind: SlotKind) -> int:
        return Counter(self.kinds)[kind]

    def typed(self) -> bool:
        return any(kind != SlotKind.BOXED for kind in self.kinds)

    def unboxed_from(self, kind: SlotKind) -> int:
        """Where the slots of an unboxed kind start, in bytes from the end of the boxed ones: the presence bitmap
        comes first, a word for each 32 maybe-number slots."""
        start = 4 * -(-self.count(SlotKind.MAYBE_NUMBER) // 32)
        for earlier in SlotKind:
            if earlier == kind:
                return start
            if earlier != SlotKind.BOXED:
                start += _SIZES[earlier] * self.count(earlier)
        raise AssertionError(kind)

    def bytes_c(self, kind: SlotKind) -> str:
        """The offset where an unboxed kind's slots start, or with TRUTH past its slots the size of the values."""
        boxed = self.count(SlotKind.BOXED)
        extra = self.unboxed_from(kind) + (self.count(SlotKind.TRUTH) if kind == SlotKind.TRUTH else 0)
        return f"{boxed} * sizeof(rt_value) + {extra}" if boxed else str(extra)

    def place(self, slot: int) -> Placement:
        kind = self.kinds[slot]
        nth = slot - self.kinds.index(kind)
        if kind == SlotKind.BOXED:
            return Placement(kind, str(slot), 0)
        boxed = self.count(SlotKind.BOXED)
        extra = self.unboxed_from(kind) + _SIZES[kind] * nth
        return Placement(kind, f"{boxed} * sizeof(rt_value) + {extra}" if boxed else str(extra), nth)


def arrange(keys: tuple[bytes, ...], kinds: tuple[SlotKind, ...]) -> Layout:
    """The constructor's keys, with each one's slot kind, sorted into slots; keys of one kind keep their order."""
    order = sorted(range(len(keys)), key=lambda i: kinds[i].value)
    slots = [0] * len(keys)
    for slot, i in enumerate(order):
        slots[i] = slot
    return Layout(tuple(keys[i] for i in order), tuple(kinds[i] for i in order), tuple(slots))


def arrangements(shape_keys: dict[int, tuple[bytes, ...]], contents: dict[int, tuple[int, ...]],
                 boxed: frozenset[int] | None) -> dict[tuple[bytes, ...], Layout]:
    """Each set of constructor keys arranged into slots. Constructors with the same keys share a layout, so one
    shaped access serves them all: each slot holds what that key holds at any of them, and all of them stay
    boxed if any of their sites must (boxed_sites)."""
    joined: dict[tuple[bytes, ...], list[int]] = {}
    for site, keys in shape_keys.items():
        kinds = joined.setdefault(keys, [0] * len(keys))
        for i, held in enumerate(contents[site]):
            kinds[i] |= held
    kept = {keys for site, keys in shape_keys.items() if boxed is None or site in boxed}
    return {keys: arrange(keys, tuple(SlotKind.BOXED if keys in kept else slot_kind(held) for held in kinds))
            for keys, kinds in joined.items()}


def boxed_sites(bodies: Iterable[tuple[int, ir.Function, FunctionFacts]], flow: ValueFlow,
                builtins: Mapping[str, Builtin]) -> frozenset[int] | None:
    """The constructor sites whose tables the runtime can read or write without the compiler's layout, which keep
    their slots boxed so it finds rt_values there; None when such an access can reach a table built anywhere.
    A table that can be built in a frame's storage is kept as rt_values too, so its site is among them: one built
    where the caller says is, if any call passes a frame's."""
    bodies = list(bodies)
    framing = {op.target.function for _, function, _ in bodies for block in function.blocks for op in block.operations
               if isinstance(op, ir.Call) and isinstance(op.target, ir.Direct)
               and not isinstance(op.result_storage, ir.HeapStorage)}
    sites: set[int] = set()
    metatables: set[int] = set()
    for fid, function, facts in bodies:
        for block in function.blocks:
            for op in block.operations:
                if isinstance(op, ir.Allocate) and (isinstance(op.storage, ir.FrameStorage)
                                                    or isinstance(op.storage, ir.CallerStorage) and fid in framing):
                    sites.add(op.source.expression)
                generic, metatable = _generic_operands(fid, op, facts, flow, builtins)
                for value in generic + metatable:
                    shapes = facts.shape(value)
                    if shapes.unknown:
                        return None
                    sites |= shapes.sites
                    if value in metatable:
                        metatables |= shapes.sites
    # what a __pairs gives the loop to walk, the flow takes to be the table pairs was given, so it can't tell which
    # tables the runtime walks then
    if any(isinstance(value, (Fn, Native)) for site in metatables
           for value in flow.field(site, b"__pairs") | flow.string_writes(site)):
        return None
    # the runtime looks keys up by name in the tables a metatable's __index and __newindex hold
    for site in metatables:
        for name in (b"__index", b"__newindex"):
            held = flow.field(site, name) | flow.string_writes(site)
            sites |= {value.site for value in held if isinstance(value, Table)}
    return frozenset(sites)


def _generic_operands(fid: int, op, facts: FunctionFacts, flow: ValueFlow,
                      builtins: Mapping[str, Builtin]) -> tuple[tuple[ir.Value, ...], tuple[ir.Value, ...]]:
    """The operands of op whose tables the runtime reaches into by itself, and those it makes metatables of."""
    match op:
        case ir.LoadIndex(_, owner, key, mode):
            return (() if mode != ir.IndexMode.RAW and facts.shaped_field(owner, key) is not None else (owner,)), ()
        case ir.StoreIndex(owner, key, _, mode, slot):
            shaped = slot is not None or mode != ir.IndexMode.RAW and facts.shaped_field(owner, key) is not None
            return (() if shaped else (owner,)), ()
        case ir.SetMetatable(_, owner, metatable):
            return (owner,), (metatable,)
        case ir.IteratorState(_, _, table):
            return (table,), ()
        case ir.IteratorNext(_, _, state):
            # a __pairs can give another table to walk than the one pairs was given
            return (state,), ()
        case ir.Append(owner) | ir.AppendResults(owner):
            return (owner,), ()
        case ir.Call(_, target, arguments):
            values = arguments.prefix + ((arguments.tail,) if arguments.tail is not None else ())
            callees = resolve(fid, op, flow)
            if callees.unknown:
                return values, values
            # a builtin's facts say what it does with the table in its first argument; the others it only keeps,
            # compares or hands back, but setmetatable's second is the metatable
            first = any(builtins[name].reads or builtins[name].writes or builtins[name].array_writes
                        for name in callees.builtins)
            generic = values[:1] if first or isinstance(target, ir.Method) else ()
            return generic, values[1:2] if "setmetatable" in callees.builtins else ()
    return (), ()
