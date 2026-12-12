"""Whole-cart value flow: the abstract values every IR value, variable, parameter, result, table field and element
can hold, solved once over the whole cart.

A cart is closed: every value it handles comes from a literal, a table constructor, a function definition, a
builtin or an operator. So what a value can be is a set of those sources, and such sets are bounded by the cart,
which lets the solve settle without widening anything to "could be anything". Calls through values reach the
functions their callee can hold, fields belong to the tables of the constructor that built them, and metatables
are followed like any other field.

The solve follows executable control-flow edges and keeps ordinary local assignments and call contexts distinct.
Shared captures, globals and allocation-site heap values are joined across reached operations.
"""
from __future__ import annotations

import heapq
import itertools
import operator
import random
import zlib
from collections import Counter, defaultdict, deque
from collections.abc import Iterator as Iterating, Set
from dataclasses import dataclass, field
from enum import Enum, auto
from functools import partial, reduce
from typing import TYPE_CHECKING, Callable, Iterable, Mapping, Optional, Sequence, TypeVar, cast, final

from . import ir, p8scii
from .fix32 import ARITHMETIC as FIX32_ARITHMETIC, BITWISE as FIX32_BITWISE, COMPARISON as FIX32_COMPARISON, Fix32, \
    bitwise_not, negate, reads_as_number
from .evaluate import Evaluation, Folded, FoldedTable
from .builtin_facts import NUMERIC, Builtin, Calls
from .results import ResultCount, VARYING
from .effect_facts import EscapedTables as EscapedTables, Key as WriteKey, KeyClass
from .effect_flow import EffectFlow, EffectGraph, OwnCall
from .forwarding import FieldForwarding, ForwardedRead, Forwarding
from .lattice import ANY, ARITHMETIC, BITWISE, BOOL, COMPARISON, FALSE, FUN, METAMETHODS, NIL, NONE, \
    NUM, STR, TAB, THREAD, TRUE, Body, Contents, FunctionRecord, Parameters, Shapes, TypeSummaries, operator_metamethods
from .bounds import Bound, Condition, Range, access_bounds
from .absence import Absence, Observed, MISSING_ALL
from .correlation import Arm, Narrowed, Origin, Parameter, Unset, arm_narrowings
from .demand import relevance
from .heap import node_lasts
from .nodes import (AccessHandlers, AtPosition, BatchFamily, Batched, Beyond, BundleKey, ClonedNode, Const, Context, CoroutineBody,
                    Coroutines, Elem, EntryMode, EscapedGroup, EscapedLookup, Family1, Field, Fields, IndexHandlers, Iteration,
                    Keys, Lengths, Lookup, LoopWalks,
                    Meta, Method, NewindexHandlers, NodeId, NodeKey, Nodes, OpKey, Operator, Others, Param, Position,
                    Resized, Scattered, Strings, Unpositioned, V, Variable)
from .resolve import EnvRef, FunctionInfo, GlobalRef, HeaderRef, LocalRef, Resolution, UpvalueRef, Var
from .lexer import GLYPH_GLOBALS, GLYPH_KEYS
from .unrolling import AtEntry, Counted, Environment, LoopShape, Outside, Walked, loop_shapes

if TYPE_CHECKING:
    from .folding import Folder
    from .types import _StartOrder


class Primitive(Enum):
    NIL = "nil"
    FALSE = "false"
    TRUE = "true"
    NUMBER = "number"
    # a string that isn't one of the cart's constants: computed, or given by the console
    STRING = "string"

    # each member is the one object equal to it, so its hash only tells it from the others. Enum's own hashes the
    # member's name, which like object's (its address) changes from one process to the next, and so would the order
    # sets of values are walked in; and it runs more Python code each time a set of values is built
    def __init__(self, value: str) -> None:
        self.hashed = zlib.crc32(value.encode())

    def __hash__(self) -> int:
        return self.hashed


@dataclass(frozen=True)
class Str:
    """One of the cart's constant strings, which as a key names one field."""
    value: bytes


@dataclass(frozen=True)
class Num:
    """One number, by its fix32 bits. A set holds one of them at most: two numbers meeting, or one meeting
    Primitive.NUMBER, are Primitive.NUMBER (_Solver.add_bits), a flat lattice over each number, so a loop counting
    up settles once its variable holds two."""
    bits: int


@dataclass(frozen=True)
class Table:
    """The tables one constructor builds, or one builtin call (split, pack); GLOBALS is the global table."""
    site: int


@dataclass(frozen=True)
class Length:
    """A length the tables of a site can have when built, or None for one that isn't known."""
    n: Optional[int]


@dataclass(frozen=True)
class ArrayFacts:
    """What decides whether a read of an element finds one in every table of a site, as the solve finds it and as the
    backend asks of the solved flow."""
    # nothing writes number keys to its tables after they're built, nor does a builtin change their elements
    fixed: bool
    # their metatables can give a __len
    measured: bool
    # an element can be nil
    holes: bool
    lengths: frozenset[Length]

    def within(self, bound: Range) -> bool:
        """Whether a read the bound holds for finds an element: the tables have no holes and are built at lengths
        the bound is within, which nothing changes."""
        if not self.fixed or self.measured or self.holes:
            return False
        return all(bound.within(length.n) for length in self.lengths)


@dataclass(frozen=True)
class Fn:
    """The closures of one of the cart's functions, by FunctionInfo.index."""
    function: int


@dataclass(frozen=True)
class Native:
    """A builtin handed around as a value."""
    name: str


@dataclass(frozen=True)
class Iterator:
    """What one all() call gives outside a for-in: a function walking its table's elements."""
    site: int


@dataclass(frozen=True)
class EmptyIterator:
    """What pairs or ipairs (kind) gives for nil: a function of each builtin's own, the same one every time, which
    gives nothing whatever it is called with."""
    kind: ir.IteratorKind

    def __post_init__(self) -> None:
        assert self.kind in (ir.IteratorKind.PAIRS, ir.IteratorKind.IPAIRS), self.kind


@dataclass(frozen=True)
class Coroutine:
    """The coroutines one cocreate call makes."""
    site: int


@final
@dataclass(frozen=True)
class Escaped:
    """Every escaped value of one lattice kind (TAB, FUN, STR or THREAD), held as one bit: the values of that kind the
    cart stores into the global table under a key the solve can't name, which any read of a global by any name can
    give. A node passed them by edges that let all of the kind through holds all of them, now and as more escape, so
    it holds this instead of each of them, and only the node they escape into (_Solver.top_root) holds each by
    itself. Never in a published set: bits_held gives each escaped value in its place."""
    kind: int


# the sites of some tables a node gained together, or every escaped table
Batch = frozenset[int] | EscapedTables


@dataclass(frozen=True)
class FieldLoad:
    owner: ir.Value
    name: bytes


@dataclass(frozen=True)
class ExplicitRoot:
    function: int
    arguments: tuple[frozenset[AbstractValue], ...]
    mode: EntryMode
    count: ResultCount

    def __post_init__(self):
        if any(not argument for argument in self.arguments):
            raise ValueError("a root argument must have at least one possible value")
        if self.count.value is None and len(self.arguments) != REST + 1:
            raise ValueError("varying root arguments must describe every tracked position")
        if self.count.value is not None and len(self.arguments) != self.count.value:
            raise ValueError("root argument count does not match its values")


AbstractValue = Primitive | Num | Str | Table | Fn | Native | Iterator | EmptyIterator | Coroutine


class EveryGlobal(Enum):
    """What an operation that can read the global table by any key reads of the globals."""
    EVERY = "every global"


class Reach(Enum):
    """What an operation reaching a value records it as: a call's callee, or a metamethod an operator or access
    runs."""
    CALLEES = "callees"
    HANDLED = "handled"


@dataclass(eq=False)
class Reached:
    """What an operation can reach, in any context: what its contexts reach apart, and once any of them is merged
    (megamorphic), all the merged call reaches. That part is one set every merged operation shares rather than a copy
    of its own, as the merged call can reach most of a cart's functions and runs most of its dynamic calls."""
    apart: set[AbstractValue] = field(default_factory=set)
    merged: Set[AbstractValue] = frozenset()

    def __iter__(self) -> Iterating[AbstractValue]:
        yield from self.merged
        yield from (value for value in self.apart if value not in self.merged)

    def __len__(self) -> int:
        return len(self.merged) + sum(1 for value in self.apart if value not in self.merged)


class Flow(Enum):
    """Which way values go between a read or write along a chain and what it does along every merged chain."""
    INTO = "into"
    OUT = "out"


class Sizing(Enum):
    """How a write with number keys changes the length of the tables it writes, but for a bounded one's: one
    building a table keeps it, any other may resize it."""
    KEPT = "kept"
    RESIZES = "resizes"


class NumberStore(Enum):
    """Where a write with number keys puts its element: at the end of the tables (t[#t+1]), or anywhere."""
    AT_END = "at end"
    ANYWHERE = "anywhere"


# the globals an operation can read through the global table, held as a value
GlobalReads = frozenset[str] | EveryGlobal

GLOBALS = 0
NIL_VALUE = frozenset({Primitive.NIL})
NUMBER = frozenset({Primitive.NUMBER})
BOOLEAN = frozenset({Primitive.FALSE, Primitive.TRUE})
STRING = frozenset({Primitive.STRING})
# the lattice kinds whose values can escape (Escaped), and the node they escape into: what writes store into the
# global table under a computed string key, which every read of a global takes
ESCAPING_KINDS = (TAB, FUN, STR, THREAD)
ESCAPING_MASK = TAB | FUN | STR | THREAD
ESCAPED_INTO = Strings(GLOBALS)
# what of anything no node holds as escaped values: every number, string, nil and boolean
UNESCAPED_ANYTHING = NIL_VALUE | NUMBER | BOOLEAN | STRING
# the kind of each type of value of those kinds, but for Primitive.STRING
_ESCAPING = {Table: TAB, Fn: FUN, Native: FUN, Iterator: FUN, EmptyIterator: FUN, Str: STR, Coroutine: THREAD}
# calls whose callee can be more functions than this are merged with each other (_Solver.megamorphic)
MEGAMORPHIC = 64
# how many times a node gains values between two searches for cycles, for each edge the last one went over
CYCLE_SEARCH_WORK = 32
# likewise for the metamethods an operator or access calls: the tables it reaches answer a name with a class's
# function or a few, and many more is the cart's functions written into metatables by keys no constant names, which
# each of the cart's accesses calling each of would multiply
METAMETHODS_MEGAMORPHIC = 8
# a folded table with more pieces than this is held as its shape, its length and the kinds of what it holds, rather
# than a constant for each piece: lowering still builds it of its constants, which the fixpoint has no use for; a
# call folding to more results than this keeps their count and kinds and stays a call
FOLDED_PIECES = 64
# how many texts a concatenation of operands holding only constants gives before it gives any string: carts build
# records from tables of many constant texts, each concatenated with a constant naming the fields, and texts
# concatenated by a loop that no concatenation's own texts tell apart (concat_at_rest) stop here
CONCATENATED_TEXTS = 256
EMPTY_TEXT = Str(b"")
# the tables, functions and strings a call's key can name before the call runs in a context of its call site: as
# its arguments gain values one at a time, each key it passes through on the way is a context of its own, and the
# calls passing many are the ones a context per key would follow over and over
KEY_VALUES = 8
# how many contexts keyed by facts deep a key names the tables they make by their own site: one keyed by such a table
# is one deeper than the context that made it
KEY_DEPTH = 2
# coroutines one cocreate makes, one per context it runs in, before the rest share one (_Solver.builtin)
COROUTINE_CONTEXTS = 16
# the loops whose runs are solved apart (_Solver.enter_loop): those walking a table by its positions
UNROLLED_WALKS = frozenset({ir.IteratorKind.ALL, ir.IteratorKind.IPAIRS, ir.IteratorKind.INEXT})
# the families of nodes _finish takes facts from, but for the bundles of values and results
_PUBLISHED = frozenset({V, Field, Lookup, EscapedLookup, Param, Variable, Method, Operator, LoopWalks, Coroutines,
                        IndexHandlers, NewindexHandlers, Elem, Strings, Others, Keys, Meta, Lengths, Resized, Scattered,
                        CoroutineBody})
# the key of the call every megamorphic call is merged into
MERGED = ("megamorphic",)
# how the keys of the calls builtins make start: what they compare by __eq, the coroutines they start, the calls
# of a builtin a builtin makes, and the __pairs and __ipairs pairs and ipairs call
BUILTIN_CALLS = ("eq", "start", "native", "custom")
# sets of at least this many values are decoded once while the cache holds them
DECODE_CACHED = 32
DECODE_CACHE = 4096
# the first values of a multiple-value bundle are told apart, and the ones after them are merged
POSITIONS = 8
REST = POSITIONS
# what console builtins give: they never hand a cart a table or a function
CONSOLE_KINDS = NIL | BOOL | NUM | STR

# Keys that are neither strings nor numbers (tables, booleans, functions) are told apart by no table layout, so
# reads and writes with any of them share one node per table, and the keys themselves are gathered beside it.
OTHER_KEYS = "other keys"

_KIND = {Primitive.NIL: NIL, Primitive.FALSE: FALSE, Primitive.TRUE: TRUE, Primitive.NUMBER: NUM,
         Primitive.STRING: STR}


@dataclass(frozen=True)
class Positions:
    """The positions (POSITION_KEYS) a read or write of elements is at: a constant key's one, or every key a loop's
    variable visits within a constant bound."""
    keys: tuple[int, ...]


# a key as reads and writes of a table's layout tell it apart (_layout_key, _number_key)
Keyed = AbstractValue | Positions


# integer keys from 0 to this are each a position of their own, which a table holds what is written at apart from its
# other elements: a read of one finds what writes at it put there, and what writes at keys not known did. Past it a
# key is any number's, as past FOLDED_PIECES a folded table's pieces are
POSITION_KEYS = FOLDED_PIECES


def _position(k: AbstractValue) -> Optional[int]:
    """The position a number key is, if it is one."""
    if type(k) is not Num:
        return None
    signed = (k.bits + (1 << 31)) % (1 << 32) - (1 << 31)
    if signed & 0xFFFF or not 0 <= signed >> 16 <= POSITION_KEYS:
        return None
    return signed >> 16


def _number_layout(k: Num) -> Positions | Primitive:
    position = _position(k)
    return Primitive.NUMBER if position is None else Positions((position,))


def _numbered(k: object) -> bool:
    """Whether a key as a layout tells it apart (_layout_key) is an element's."""
    return k == Primitive.NUMBER or type(k) is Positions


def _layout_key(k: Keyed):
    """How a table's layout tells apart key k: by itself if a constant string or any number or string, and a number
    by its position, or as any number."""
    if isinstance(k, Num):
        return _number_layout(k)
    return k if isinstance(k, (Str, Positions)) or k in (Primitive.NUMBER, Primitive.STRING) else OTHER_KEYS


def _number_key(k: AbstractValue) -> Keyed:
    """A key as a write tells it apart: every number is an element's, by its position or at any."""
    return _number_layout(k) if isinstance(k, Num) else k


def _functions(value: AbstractValue) -> bool:
    """What a metamethod's value must be for pico-8 to call it."""
    return isinstance(value, (Fn, Native, Iterator, EmptyIterator))


def _callable(value: AbstractValue) -> bool:
    return isinstance(value, (Fn, Native, Iterator, EmptyIterator, Table))


def kind(value: AbstractValue) -> int:
    """The lattice kind of an abstract value (lattice.py), which is what generated code can tell apart."""
    match value:
        case Primitive():
            return _KIND[value]
        case Num():
            return NUM
        case Str():
            return STR
        case Table():
            return TAB
        case Fn() | Native() | Iterator() | EmptyIterator():
            return FUN
        case Coroutine():
            return THREAD
    raise AssertionError(value)


def _lattice_kind(value: object) -> int:
    """kind of a value that has one, and 0 for the values sets hold beside them (lengths, walks)."""
    match value:
        case Primitive():
            return _KIND[value]
        case Num():
            return NUM
        case Str():
            return STR
        case Table():
            return TAB
        case Fn() | Native() | Iterator() | EmptyIterator():
            return FUN
        case Coroutine():
            return THREAD
    return 0


# the lattice kind of the values of each type but Primitive, whose members each have their own (_KIND)
_TYPE_KIND: dict[type, int] = {Num: NUM, Str: STR, Table: TAB, Fn: FUN, Native: FUN, Iterator: FUN, EmptyIterator: FUN,
                               Coroutine: THREAD}


def kinds(values: Iterable[AbstractValue]) -> int:
    """The lattice kinds of values, found by their types: the sets the solve gives can hold thousands of values of a
    few types, which held escaped values every read of a global gives."""
    held = values if isinstance(values, (frozenset, set)) else frozenset(values)
    result = 0
    for found in set(map(type, held)):
        if found is Primitive:
            for primitive, primitive_kind in _KIND.items():
                if primitive in held:
                    result |= primitive_kind
            continue
        result |= _TYPE_KIND[found]
    return result


@dataclass(frozen=True)
class MetatableTest:
    """A branch on getmetatable(variable) == compared, the node of what it's compared with, or on ~= when equal is
    False."""
    compared: NodeId
    equal: bool


@dataclass(frozen=True)
class Narrowing:
    """What a branch lets a variable hold after it: values of the kinds in mask that pass every metatable test."""
    mask: int
    tests: tuple[MetatableTest, ...] = ()

    def __and__(self, other: Narrowing) -> Narrowing:
        return Narrowing(self.mask & other.mask, self.tests + other.tests)


def loop_free_blocks(function: ir.Function[ir.Stage]) -> frozenset[int]:
    """The blocks of a function that no path leads back to once they have run."""
    blocks = {block.index: block for block in function.blocks}
    found = set()
    for block in function.blocks:
        seen, pending = set(), list(ir.successors(block.end))
        while pending:
            index = pending.pop()
            if index not in seen:
                seen.add(index)
                pending.extend(ir.successors(blocks[index].end))
        if block.index not in seen:
            found.add(block.index)
    return frozenset(found)


# what can run between the # of t[#t] = v or t[#t+1] = v and its store without changing t: the value's own making
_LENGTH_STORE_QUIET = (ir.Constant, ir.Load, ir.Alias, ir.Allocate, ir.Closure, ir.Line)


def length_stores(function: ir.Function[ir.Solved]) -> frozenset[int]:
    """id() of the stores t[#t] = v and t[#t+1] = v whose v is made without anything that can change t, so the key
    is the last of t or just past it when written, and neither a value nor a nil there leaves a hole. The table is
    the same value, or read from one variable nothing assigns in between."""
    found: set[int] = set()
    one = 1 << 16

    def length_at(at: dict, value: ir.Value) -> Optional[tuple[int, ir.Compute[ir.Solved]]]:
        q, measured = at.get(value, (None, None))
        return (q, measured) if isinstance(measured, ir.Compute) and measured.operator == ir.Operator.LENGTH else None

    for block in function.blocks:
        operations = block.operations
        at = {op.result: (i, op) for i, op in enumerate(operations) if isinstance(getattr(op, "result", None), ir.Value)}
        for p, op in enumerate(operations):
            if not isinstance(op, ir.StoreIndex) or op.slot is not None:
                continue
            length, plus = length_at(at, op.key), None
            if length is None:
                _, plus = at.get(op.key, (None, None))
                if not isinstance(plus, ir.Compute) or plus.operator != ir.Operator.ADD:
                    continue
                length = next((length_at(at, v) for v, other in (plus.inputs, plus.inputs[::-1])
                               if function.constants.get(other) == one and length_at(at, v) is not None), None)
            if length is None:
                continue
            q, measured = length
            start = q
            if measured.inputs[0] != op.owner:
                _, measured_load = at.get(measured.inputs[0], (None, None))
                owner_at, owner_load = at.get(op.owner, (None, None))
                if not isinstance(measured_load, ir.Load) or not isinstance(owner_load, ir.Load) \
                        or measured_load.binding != owner_load.binding:
                    continue
                start = min(q, owner_at)
            fresh: set[ir.Value] = set()
            quiet = True
            for between in operations[start + 1:p]:
                if between is plus or between is measured or isinstance(between, _LENGTH_STORE_QUIET):
                    if isinstance(between, ir.Allocate):
                        fresh.add(between.result)
                    continue
                # a constructor filling the table it just made
                if isinstance(between, (ir.StoreIndex, ir.AppendResults)) and between.owner in fresh:
                    continue
                quiet = False
                break
            if quiet:
                found.add(id(op))
    return frozenset(found)


def trailing_elements(function: ir.Function[ir.Solved]) -> frozenset[int]:
    """id() of the stores of the last element of constructors of only positional values: a nil there makes no hole,
    as the table ends before it."""
    last = {op.result: op.fields - 1 for block in function.blocks for op in block.operations
            if isinstance(op, ir.Allocate) and op.positional}
    return frozenset(id(op) for block in function.blocks for op in block.operations
                     if isinstance(op, ir.StoreIndex) and op.slot is not None and last.get(op.owner) == op.slot)


def loop_free_allocations(function: ir.Function[ir.Stage]) -> list[ir.Allocate[ir.Stage]]:
    """The constructors of a function that no path leads back to once they have run."""
    loop_free = loop_free_blocks(function)
    return [op for block in function.blocks if block.index in loop_free for op in block.operations
            if isinstance(op, ir.Allocate)]


def primitives(t: int) -> frozenset:
    """The abstract values of the scalar and string kinds in t."""
    assert t & (TAB | FUN | THREAD) == 0, t
    found = {primitive for primitive, bit in _KIND.items() if t & bit}
    return frozenset(found)


def splits(text: AbstractValue) -> bool:
    """Whether split makes a table of text: pico-8 gives nothing for anything but text or a number."""
    return text in (Primitive.NUMBER, Primitive.STRING) or isinstance(text, (Num, Str))


def walks_characters(iterated: AbstractValue) -> bool:
    """Whether all() and foreach walk what they're given by its characters: pico-8 steps through 1 to #s reading
    s[i], so a string gives each of its characters as a string of one."""
    return iterated == Primitive.STRING or isinstance(iterated, Str)


@dataclass(frozen=True)
class Walking:
    """What a generic for was found to be in one context at some point of the solve: the loop of the builtin that
    starts it or is its step, or None for one calling its function at each step. A loop found to be more than one,
    in one context or across them, calls its function."""
    kind: Optional[ir.IteratorKind]


CALLING = Walking(None)
_CALLED_WALKS = {kind.builtin: kind for kind in ir.IteratorKind if kind.called}
_STEP_WALKS = {kind.builtin: kind for kind in ir.IteratorKind if not kind.called}


@dataclass(frozen=True)
class CallsMade:
    """How a call was made in one context: the values it called each on its own (_Solver.dispatch), and whether it
    was merged with the other megamorphic calls, which then made the rest of its calls."""
    apart: frozenset[AbstractValue]
    merged: bool


def call_walks(made: CallsMade) -> frozenset[Walking]:
    """The loops a call whose results nothing reads is (IterationOrigin.CALL), one for each value it calls on its own:
    foreach's, or the call alone; merged, it is the merged call alone, as that makes its calls of foreach. Calling
    anything else errors before any loop starts, so it is none."""
    walks = {Walking(ir.EACH_WALKS.get(value.name) if isinstance(value, Native) else None)
             for value in made.apart if _callable(value)}
    if made.merged:
        walks.add(CALLING)
    return frozenset(walks)


def walks_of(callee: Optional[CallsMade], function: CallsMade, control: frozenset[AbstractValue],
             starts_first: bool) -> frozenset[Walking]:
    """The loops a generic for is, one for each value it can be: callee, how the call its expressions are the results
    of was made, or None when they aren't one call's; function, how a call of the first of those values would be
    made, and control, what the third can be. starts_first is whether the control value is the constant 0, the key
    before inext's first. Each value adds its own loop, so a value gained later adds to the loops rather than
    changing what one already found: a builtin the call makes on its own is its loop, and anything else called gives
    the function and control the loop steps with, each function a builtin's step from where that builtin starts and
    a call of it from anywhere else. A call merged with the megamorphic calls makes its calls through the merged
    call, so it is no builtin's loop, as the walks' calls are each the builtin's own. What can't be called is no
    loop, as calling it errors."""
    walks: set[Walking] = set()
    stepped = callee is None or callee.merged
    for value in filter(_callable, callee.apart if callee is not None else frozenset()):
        kind = _CALLED_WALKS.get(value.name) if isinstance(value, Native) else None
        if kind is None:
            stepped = True
        else:
            walks.add(Walking(kind))
    # a function stepped with from no control value yet has nowhere to start
    if not stepped or not control:
        return frozenset(walks)
    if function.merged:
        walks.add(CALLING)
    for value in filter(_callable, function.apart):
        kind = _STEP_WALKS.get(value.name) if isinstance(value, Native) else None
        if kind is None:
            walks.add(CALLING)
            continue
        # next and inext start from the first key given nil, and inext from 0 too
        first = kind == ir.IteratorKind.INEXT and starts_first
        if first or Primitive.NIL in control:
            walks.add(Walking(kind))
        if not first and control - NIL_VALUE:
            walks.add(CALLING)
    return frozenset(walks)


def raw_equality(left: frozenset, right: frozenset, single_sites: set[int]) -> frozenset:
    """What comparing a value of left with one of right without __eq can give: TRUE where some pair can be the same
    value, FALSE where some pair can differ. Values of different sources differ, but for a computed string being a
    constant one, and for builtins, which can be the same function under two names."""
    def strings(values: frozenset) -> bool:
        return any(isinstance(value, Str) for value in values)

    def numbers(values: frozenset) -> bool:
        return any(isinstance(value, Num) for value in values)

    def natives(values: frozenset) -> bool:
        return any(isinstance(value, Native) for value in values)
    outcomes = set()
    if left & right or Primitive.STRING in left and (Primitive.STRING in right or strings(right)) \
            or Primitive.STRING in right and strings(left) or natives(left) and natives(right) \
            or Primitive.NUMBER in left and (Primitive.NUMBER in right or numbers(right)) \
            or Primitive.NUMBER in right and numbers(left):
        outcomes.add(Primitive.TRUE)
    if len(left) > 1 or len(right) > 1 or left != right or not _one_object(next(iter(left)), single_sites):
        outcomes.add(Primitive.FALSE)
    return frozenset(outcomes)


def _one_object(value: AbstractValue, single_sites: set[int]) -> bool:
    """Whether everything the value stands for is one Lua value, which is then always equal to itself."""
    # a builtin stands for what behaves as it does: pairs gives a function stepping as next does, which isn't next
    return value in (Primitive.NIL, Primitive.FALSE, Primitive.TRUE) or isinstance(value, (Num, Str, EmptyIterator)) \
        or isinstance(value, Table) and value.site in single_sites


_CONSTANT_PRIMITIVES: dict[AbstractValue, Folded] = {Primitive.NIL: None, Primitive.FALSE: False, Primitive.TRUE: True}


def _nested(table: FoldedTable) -> bool:
    """Whether a table the evaluator gave holds another."""
    return any(isinstance(item, FoldedTable) for item in table.array) \
        or any(isinstance(item, FoldedTable) for pair in table.hash for item in pair)


def one_constant(values: frozenset[AbstractValue]) -> Optional[AbstractValue]:
    """The constant values holds if it holds one and nothing else."""
    if len(values) != 1:
        return None
    (value,) = values
    if isinstance(value, (Num, Str)) or value in _CONSTANT_PRIMITIVES:
        return value
    return None


def folded(value: AbstractValue) -> Folded:
    """A constant (one_constant) as the evaluator takes it."""
    match value:
        case Num(bits):
            return bits
        case Str(text):
            return text
    return _CONSTANT_PRIMITIVES[value]


def folded_operator(operator: str, operands: tuple[AbstractValue, ...]) -> Optional[AbstractValue]:
    """What an arithmetic, bitwise or comparison operator gives constant operands, as pico-8 works it out, or None
    where that isn't a constant the solve can name: a division by zero is left to the runtime, as lowering leaves
    it."""
    if operator == "-" and len(operands) == 1:
        (operand,) = operands
        return Num(negate(Fix32(operand.bits)).bits) if isinstance(operand, Num) else None
    if operator == "~":
        (operand,) = operands
        return Num(bitwise_not(Fix32(operand.bits)).bits) if isinstance(operand, Num) else None
    if operator == "#":
        (operand,) = operands
        return Num(Fix32.wrapping(len(operand.value) << 16).bits) if isinstance(operand, Str) else None
    left, right = operands
    if isinstance(left, Num) and isinstance(right, Num):
        if operator in FIX32_ARITHMETIC and not (operator in ("/", "%", "\\") and right.bits == 0):
            return Num(FIX32_ARITHMETIC[operator](Fix32(left.bits), Fix32(right.bits)).bits)
        if operator in FIX32_BITWISE:
            return Num(FIX32_BITWISE[operator](Fix32(left.bits), Fix32(right.bits)).bits)
        if operator in FIX32_COMPARISON:
            return Primitive.TRUE if FIX32_COMPARISON[operator](Fix32(left.bits), Fix32(right.bits)) else Primitive.FALSE
        return None
    if isinstance(left, Str) and isinstance(right, Str) and operator in ("<", "<=", ">", ">="):
        order = {"<": left.value < right.value, "<=": left.value <= right.value, ">": left.value > right.value,
                 ">=": left.value >= right.value}
        return Primitive.TRUE if order[operator] else Primitive.FALSE
    return None


def constant(value: bytes | int | bool | None) -> AbstractValue:
    if value is None:
        return Primitive.NIL
    if isinstance(value, bool):
        return Primitive.TRUE if value else Primitive.FALSE
    if isinstance(value, int):
        return Num(value)
    return Str(value)


def write_key(value: AbstractValue) -> WriteKey:
    """The key a write by a key holding value writes: a computed string can equal any name, and other keys aren't
    told apart from each other. A key the solve finds is one number writes under that number, as one the code holds
    as a constant does: a key that can be several numbers holds any number, which a write under it covers."""
    if isinstance(value, Str):
        return value.value
    if isinstance(value, Num):
        return value.bits
    if value == Primitive.NUMBER:
        return KeyClass.NUMBERS
    if value == Primitive.STRING:
        return KeyClass.STRINGS
    return KeyClass.ANY


@dataclass(frozen=True)
class CartNames:
    """The cart names (as the cart writes them, "#name" or "name.p8") its load() and reload() calls can be given."""
    names: frozenset[bytes]
    # some call can be given a name that isn't one of the cart's constant strings
    unknown: bool


@dataclass(frozen=True)
class AccessChain:
    """Where the chains of __index or __newindex tables of an access's tables take it: whether it can call a function
    along them, and the tables past its own it can go on to."""
    invokes: bool
    redirected: frozenset[int]


NO_CHAIN = AccessChain(False, frozenset())


_Held = TypeVar("_Held")


class SiteSet(Enum):
    ELEMENTS = "elem"
    STRINGS = "strings"
    OTHERS = "others"
    KEYS = "keys"
    METATABLES = "meta"
    LENGTHS = "lengths"
    RESIZED = "resized"
    SCATTERED = "scattered"
    BODIES = "body"


# what the passes after the solve read, each set as a bitset over ValueFlow.values: _finish takes them out of the
# solver's graph, so how the solver keys and arranges its nodes is its own
@dataclass
class SolvedSets:
    context_values: dict[tuple[Context, ir.Value], int] = field(default_factory=dict)
    function_values: dict[tuple[int, ir.Value], int] = field(default_factory=dict)
    bundle_positions: dict[tuple[Context, ir.Value, int], int] = field(default_factory=dict)
    parameters: dict[tuple[Context, int], int] = field(default_factory=dict)
    context_results: dict[tuple[Context, int], int] = field(default_factory=dict)
    function_results: dict[tuple[int, int], int] = field(default_factory=dict)
    # by id of the variable
    variables: dict[int, int] = field(default_factory=dict)
    methods: dict[tuple[int, ir.Value], int] = field(default_factory=dict)
    operators: dict[tuple[int, ir.Value], int] = field(default_factory=dict)
    walks: dict[tuple[int, int], int] = field(default_factory=dict)
    coroutine_contexts: set[Context] = field(default_factory=set)
    # by metamethod (__index or __newindex), then the access: what it is ("load", "store" or "call"), its context,
    # and its result or id(operation)
    access_handlers: dict[tuple[bytes, str, Context, object], int] = field(default_factory=dict)
    fields: dict[tuple[int, bytes], int] = field(default_factory=dict)
    lookups: dict[tuple[int, Keyed | str, ir.IndexMode], int] = field(default_factory=dict)
    # what reading a constant name from any escaped table gives, which the lookups of the escaped tables' own sites
    # hold only of the reads that name them (_EscapedReads)
    escaped_lookups: dict[tuple[Keyed | str, ir.IndexMode], int] = field(default_factory=dict)
    site_sets: dict[tuple[SiteSet, int], int] = field(default_factory=dict)
    return_counts: dict[Context, ResultCount] = field(default_factory=dict)
    call_counts: dict[tuple[Context, ir.Value], ResultCount] = field(default_factory=dict)


@dataclass(frozen=True)
class Escapes:
    """What escaped (Escaped), for finding what holds the escaped values of a kind rather than each, and why."""
    # by lattice kind, the bits of its escaped values
    values: Mapping[int, int] = field(default_factory=dict)
    # the writes storing into the global table under a computed string key, by function and source line
    sources: frozenset[tuple[int, int]] = frozenset()
    # by published family (SolvedSets' field) and key, the kinds some of whose escaped values its node held
    held: Mapping[tuple[str, object], int] = field(default_factory=dict)


@dataclass
class ValueFlow:
    """The solved sets, by what holds them."""
    # sets are decoded only when asked for, as most never are
    sets: SolvedSets
    values: list
    # FunctionInfo.index of the functions some call reaches through a value: by an indirect or method call, as a
    # metamethod, from a builtin that calls back, or from the engine
    through_values: frozenset[int]
    # by site, what code can find missing of its tables (absence.py); a site not here can miss anything
    absence: Mapping[int, Observed]
    # the globals assigned before anything but the main chunk reads them
    initialized: frozenset[str]
    # FunctionInfo.index of the functions some call reaches, the main chunk aside
    invoked: frozenset[int]
    # the carts load() and reload() can name: what a game made of several carts needs installed beside it
    cart_names: "CartNames"
    contexts: frozenset[Context]
    executable_edges: frozenset[tuple[Context, int, int]]
    points: frozenset[tuple[Context, int, int]]
    bundles: frozenset[tuple[Context, ir.Value]]
    # sites whose tables are built at a known length with no holes, unless an element can be nil
    dense_sites: frozenset[int] = frozenset()
    # constructors with keys other than positional ones and constant strings, which can give a table holes as it's
    # built
    keyed_sites: frozenset[int] = frozenset()
    # by the site of a builtin's tables, the call or builtin it is the site of (_Solver.builtin_site), with each
    # context as its function: as the solve numbers them in the order it meets them, this is what names them
    builtin_sites: dict[int, tuple[object, ...]] = field(default_factory=dict)
    # by each call and operator of a context that passes its own callees arguments, what it passes and calls, and
    # the contexts it entered: what the effects found after the solve (effect_flow) follow calls over
    own_calls: dict[tuple[Context, ir.Value], OwnCall] = field(default_factory=dict)
    entered: dict[tuple[Context, ir.Value], frozenset[Context]] = field(default_factory=dict)
    # by the site of a context's table, its constructor's
    constructors: dict[int, int] = field(default_factory=dict)
    # the builtin calls folded the same in every context that reached them, by function and result, as what each
    # becomes (controlflow.executable)
    folded_calls: dict[tuple[int, ir.Value], "FoldedCall"] = field(default_factory=dict)
    # the texts the solve gave as constants which the cart's code still makes as it runs: a concatenation or builtin
    # call that folds in each context but runs in one body for all, or gives its pieces in a table the builtin builds
    made_texts: frozenset[bytes] = frozenset()
    # what each context and each call does, its callees included (effect_flow.EffectGraph)
    effect_flow: EffectFlow = field(default_factory=lambda: EffectFlow([], {}))
    # by function and read, each read the solve found takes an earlier access's value (forwarding.py)
    forwarded: Mapping[int, Mapping[ir.Value, ForwardedRead]] = field(default_factory=dict)
    escapes: Escapes = field(default_factory=Escapes)

    def __post_init__(self):
        # sites whose tables nothing can find without a metatable
        self.metatabled = frozenset(site for site, observed in self.absence.items() if not observed.unmetatabled)
        # sets joined over contexts or sites can hold several numbers, which together are any number
        self.num_bits = sum(1 << index for index, value in enumerate(self.values) if isinstance(value, Num))
        self.number_bit = next((1 << index for index, value in enumerate(self.values) if value == Primitive.NUMBER), 0)
        self.decoded: dict[tuple, frozenset] = {}
        # by bitset, what each large set decodes to: when every value reaches every table, most of what holds values
        # holds the same few large sets
        self.decoded_bits: dict[int, frozenset] = {}
        self.handler_sets: dict[tuple[frozenset[int], tuple[str, ...]], frozenset] = {}
        self.site_handler_sets: dict[tuple[int, str], frozenset] = {}
        self.metatables_handler_sets: dict[tuple[int, str], frozenset[AbstractValue]] = {}
        # each set of handlers once: most sites' metatables hold the same handlers, which a copy for each site and
        # name would hold again
        self.handler_values: dict[frozenset[AbstractValue], frozenset[AbstractValue]] = {}
        self.set_contents: dict[frozenset[AbstractValue], Contents] = {}
        self.set_called: dict[frozenset[AbstractValue], Called] = {}
        self.chains: dict[int, AccessChain] = {}
        # several passes ask the per-function queries for every function, so they must not scan the whole cart
        by_function: dict[int, list[Context]] = defaultdict(list)
        for context in self.contexts:
            by_function[context.function].append(context)
        self.function_contexts = {function: tuple(contexts) for function, contexts in by_function.items()}
        points: dict[Context, list[tuple[int, int]]] = defaultdict(list)
        for context, block, position in self.points:
            points[context].append((block, position))
        self.context_points: dict[Context, ir.Points[ir.Solved]] = {
            context: ir.Points(frozenset(found)) for context, found in points.items()}
        edges: dict[Context, list[tuple[int, int]]] = defaultdict(list)
        for context, source, target in self.executable_edges:
            edges[context].append((source, target))
        self.context_edges = {context: frozenset(found) for context, found in edges.items()}
        self.bodies: dict[tuple[int, Body], frozenset[Context]] = {}

    def _held(self, family: str, sets: Mapping[_Held, int], key: _Held) -> frozenset:
        found = self.decoded.get((family, key))
        if found is None:
            found = self.decoded[family, key] = self._decode(sets.get(key, 0))
        return found

    def _decode(self, bits: int) -> frozenset:
        numbers = bits & (self.num_bits | self.number_bit)
        if numbers & (numbers - 1):
            bits = bits & ~self.num_bits | self.number_bit
        if bits.bit_count() < DECODE_CACHED:
            return self._decode_bits(bits)
        found = self.decoded_bits.get(bits)
        if found is None:
            found = self.decoded_bits[bits] = self._decode_bits(bits)
        return found

    def _decode_bits(self, bits: int) -> frozenset:
        values = []
        while bits:
            low = bits & -bits
            values.append(self.values[low.bit_length() - 1])
            bits ^= low
        return frozenset(values)

    def contents(self, values: frozenset[AbstractValue]) -> Contents:
        """The kinds of values, a set the flow gave, and the sites of the tables among them. When every value can
        reach every table, most of what holds values holds one of a few large sets, decoded once each (_decode),
        whose contents are found once each rather than for every value holding them."""
        if len(values) < DECODE_CACHED:
            return _contents(values)
        found = self.set_contents.get(values)
        if found is None:
            found = self.set_contents[values] = _contents(values)
        return found

    def table_sites(self, values: frozenset[AbstractValue]) -> frozenset[int]:
        """The sites of the tables among values, a set the flow gave, found once for each large set as contents is."""
        if len(values) < DECODE_CACHED:
            return frozenset(value.site for value in values if isinstance(value, Table))
        return self.contents(values).shapes.sites

    def kinds(self, values: frozenset[AbstractValue]) -> int:
        """The kinds of values, a set the flow gave, found once for each large set as contents is."""
        if len(values) < DECODE_CACHED:
            return kinds(values)
        return self.contents(values).types

    def called(self, values: frozenset[AbstractValue]) -> "Called":
        """The cart's functions and the builtins among values, a set the flow gave, found once for each large set as
        contents is."""
        if len(values) < DECODE_CACHED:
            return _called(values)
        found = self.set_called.get(values)
        if found is None:
            found = self.set_called[values] = _called(values)
        return found

    def value(self, function: int, value: ir.Value) -> frozenset:
        return self._held("value", self.sets.function_values, (function, value))

    def context_value(self, context: Context, value: ir.Value) -> frozenset:
        return self._held("context value", self.sets.context_values, (context, value))

    def context_bundle(self, context: Context, value: ir.Value, position: int) -> frozenset:
        if position < 0:
            raise ValueError("bundle position must be nonnegative")
        if (context, value) in self.bundles:
            return self._held("bundle", self.sets.bundle_positions, (context, value, min(position, REST)))
        values = self.context_value(context, value)
        return values if position == 0 else NIL_VALUE if values else frozenset()

    def body_bundle(self, function: int, body: Body, value: ir.Value, position: int) -> frozenset:
        if position < 0:
            raise ValueError("bundle position must be nonnegative")
        # the contexts' sets joined as bits, then decoded once: a function can have many contexts
        bits, nil = 0, False
        positions, values = self.sets.bundle_positions, self.sets.context_values
        for context in self.body_contexts(function, body):
            if (context, value) in self.bundles:
                bits |= positions.get((context, value, min(position, REST)), 0)
            elif position == 0:
                bits |= values.get((context, value), 0)
            elif values.get((context, value), 0):
                nil = True
        found = self._decode(bits)
        return found | NIL_VALUE if nil else found

    def body_contexts(self, function: int, body: Body) -> frozenset[Context]:
        found = self.bodies.get((function, body))
        if found is None:
            found = self.bodies[function, body] = frozenset(
                context for context in self.function_contexts.get(function, ())
                if body == Body.GENERIC or context.entry == EntryMode.DIRECT)
        return found

    def reached(self, function: int, body: Body) -> ir.Points[ir.Solved]:
        return ir.Points(frozenset().union(*(self.context_points[context].positions
                                             for context in self.body_contexts(function, body)
                                             if context in self.context_points)))

    def edges(self, function: int, body: Body) -> frozenset[tuple[int, int]]:
        return frozenset().union(*(self.context_edges.get(context, ()) for context in self.body_contexts(function, body)))

    def context_parameter(self, context: Context, index: int) -> frozenset:
        return self._held("parameter", self.sets.parameters, (context, index))

    def body_value(self, function: int, body: Body, value: ir.Value) -> frozenset:
        # settling, projecting, ownership and storage each ask it of the same values
        found = self.decoded.get(("body value", (function, body, value)))
        if found is not None:
            return found
        bits = 0
        values = self.sets.context_values
        for context in self.body_contexts(function, body):
            bits |= values.get((context, value), 0)
        found = self.decoded["body value", (function, body, value)] = self._decode(bits)
        return found

    def return_count(self, function: int, body: Body) -> Optional[ResultCount]:
        returned = self.sets.return_counts
        counts = [returned[context] for context in self.body_contexts(function, body) if context in returned]
        if not counts:
            return None
        count = counts[0]
        for other in counts[1:]:
            count = count.join(other)
        return count

    def context_count(self, context: Context) -> Optional[ResultCount]:
        return self.sets.return_counts.get(context)

    def call_count(self, context: Context, value: ir.Value) -> Optional[ResultCount]:
        return self.sets.call_counts.get((context, value))

    def context_result(self, context: Context, position: int) -> frozenset:
        return self._held("context result", self.sets.context_results, (context, min(position, REST)))

    def variable(self, var: Var) -> frozenset:
        return self._held("variable", self.sets.variables, id(var))

    def parameter(self, function: FunctionInfo, index: int) -> frozenset:
        return self.variable(function.params[index])

    def result(self, function: int, position: int) -> frozenset:
        return self._held("result", self.sets.function_results, (function, min(position, REST)))

    def field(self, site: int, name: bytes) -> frozenset:
        return self._held("field", self.sets.fields, (site, name))

    def lookup(self, site: int, k: Keyed | str, mode: ir.IndexMode) -> frozenset:
        return self._held("lookup", self.sets.lookups, (site, k, mode))

    def escaped_lookup(self, k: Keyed | str, mode: ir.IndexMode) -> frozenset[AbstractValue]:
        return self._held("escaped lookup", self.sets.escaped_lookups, (k, mode))

    def method(self, function: int, call: ir.Value) -> frozenset:
        """What a method call can find to call."""
        return self._held("method", self.sets.methods, (function, call))

    def operator(self, function: int, operation: ir.Value) -> frozenset:
        """What an operator can find to call as its metamethod, at any step of a chain of concatenations."""
        return self._held("operator", self.sets.operators, (function, operation))

    def elements(self, site: int) -> frozenset:
        return self.site_set(SiteSet.ELEMENTS, site)

    def site_set(self, family: SiteSet, site: int) -> frozenset:
        return self._held(family.value, self.sets.site_sets, (family, site))

    def walk(self, function: int, loop: int) -> Optional[ir.IteratorKind]:
        """The loop a generic for of the function is in every context: the builtin's that starts it or is its step,
        or None for one calling its function at each step."""
        found = self.walks(function, loop)
        if len(found) != 1:
            return None
        (walk,) = found
        return walk.kind

    def walks(self, function: int, loop: int) -> frozenset:
        return self._held("walks", self.sets.walks, (function, loop))

    def coroutine_functions(self) -> frozenset[int]:
        """FunctionInfo.index of the functions that may run while a coroutine does: its body, and what it calls by
        any means, a metamethod or a builtin calling back included."""
        return frozenset(context.function for context in self.contexts if context in self.sets.coroutine_contexts)

    def coroutine_bodies(self) -> frozenset[int]:
        """FunctionInfo.index of the functions a reached cocreate can be given."""
        return frozenset(v.function for family, site in self.sets.site_sets if family is SiteSet.BODIES
                         for v in self.site_set(family, site) if isinstance(v, Fn))

    def metatable(self, site: int) -> frozenset:
        return self.site_set(SiteSet.METATABLES, site)

    def string_writes(self, site: int) -> frozenset:
        return self.site_set(SiteSet.STRINGS, site)

    def protected(self, site: int) -> bool:
        """Whether a metatable that site's tables can have may hold __metatable, which getmetatable gives in its
        place and which keeps setmetatable from replacing it."""
        return any(isinstance(meta, Table) and bool((self.field(meta.site, b"__metatable")
                                                     | self.string_writes(meta.site)) - NIL_VALUE)
                   for meta in self.metatable(site))

    def other_writes(self, site: int) -> frozenset:
        """What writes with a key that is neither a number nor a string put in site's tables."""
        return self.site_set(SiteSet.OTHERS, site)

    def table_keys(self, site: int) -> frozenset:
        """The keys writes can put in site's tables: each constant string, and the kinds of the others."""
        return self.site_set(SiteSet.KEYS, site)

    def resized(self, site: int) -> bool:
        """Whether anything writes number keys to site's tables after they're built, or a builtin changes their
        elements."""
        return bool(self.sets.site_sets.get((SiteSet.RESIZED, site), 0))

    def keeps_sizes(self, site: int) -> bool:
        """Whether site's tables must keep the sizes Lua gives their parts, as # finds a border from them: those that
        can have a hole, which a table gets from a write past #t+1 or of nil before #t, a keyed constructor, or a
        write at #t or #t+1 whose # a __len gives. A table that never has one has a single border, the end of its
        elements."""
        return site in self.keyed_sites or self.scattered(site) or bool(self.site_handlers(site, "__len"))

    def scattered(self, site: int) -> bool:
        """Whether a write can leave a hole in site's tables: one of a key no bound keeps within their elements but
        for #t+1, one of nil but at #t, #t+1 or a positional constructor's last element, an add at a position, or a
        builtin writing elements other than del and deli."""
        return bool(self.sets.site_sets.get((SiteSet.SCATTERED, site), 0))

    def access_chain(self, function: int, body: Body, op: ir.Operation[ir.Stage]) -> AccessChain:
        """Where the chains of the tables a read, write or method call reads its method with goes on along take it,
        in the contexts of the body: the solve follows a table's chain for a constant string key only where the
        table can miss it."""
        access: tuple[str, ir.Value | int]
        match op:
            case ir.LoadIndex(result):
                name, access = b"__index", ("load", result)
            case ir.StoreIndex():
                name, access = b"__newindex", ("store", id(op))
            case ir.Call(result, ir.Method()):
                name, access = b"__index", ("call", result)
            case _:
                raise AssertionError(op)
        bits = 0
        published = self.sets.access_handlers
        for context in self.body_contexts(function, body):
            bits |= published.get((name, access[0], context, access[1]), 0)
        if not bits:
            return NO_CHAIN
        # the handlers of most accesses are the same few sets, when every table can be another's metatable
        found = self.chains.get(bits)
        if found is None:
            handlers = self._decode(bits)
            found = self.chains[bits] = AccessChain(any(map(_functions, handlers)), frozenset(
                handler.site for handler in handlers if isinstance(handler, Table)))
        return found

    def chain_cycles(self, chain: AccessChain) -> bool:
        """Whether a read's chain of __index tables can come back round, which fails the read once it has gone
        round often enough: whether the tables it goes on to past its own, each going on to those of them its
        metatables hold under __index, can reach one they came from."""
        # tables are taken off while nothing among those left goes on to them, as Kahn's sort does: what's left at
        # the end is on a cycle or goes on to one
        onward = {site: frozenset(handler.site for handler in self.site_handlers(site, "__index")
                                  if isinstance(handler, Table) and handler.site in chain.redirected)
                  for site in chain.redirected}
        reaching = {site: 0 for site in onward}
        for targets in onward.values():
            for target in targets:
                reaching[target] += 1
        free = [site for site, count in reaching.items() if not count]
        left = len(onward)
        while free:
            site = free.pop()
            left -= 1
            for target in onward[site]:
                reaching[target] -= 1
                if not reaching[target]:
                    free.append(target)
        return left > 0

    def handlers(self, sites: frozenset[int], names: tuple[str, ...]) -> frozenset:
        """What the metatables of sites' tables hold under any of names."""
        # every operation of the cart's tables asks, mostly of the same tables
        key = (sites, names)
        found = self.handler_sets.get(key)
        if found is None:
            found = self.handler_sets[key] = self.joined(self.site_handlers(site, name)
                                                         for site in sites for name in names)
        return found

    def site_handlers(self, site: int, name: str) -> frozenset:
        key = (site, name)
        found = self.site_handler_sets.get(key)
        if found is None:
            found = self.site_handler_sets[key] = self.metatables_handlers(
                self.sets.site_sets.get((SiteSet.METATABLES, site), 0), name)
        return found

    def metatables_handlers(self, metatables: int, name: str) -> frozenset[AbstractValue]:
        """What the metatables of the bits metatables hold under name, found once for every site whose tables can
        have the same metatables: those of every table that can have any escaped table as its metatable."""
        key = (metatables, name)
        found = self.metatables_handler_sets.get(key)
        if found is None:
            k = name.encode('latin1')
            found = self.metatables_handler_sets[key] = self.joined(
                held for meta in self._decode(metatables) if isinstance(meta, Table)
                for held in (self.field(meta.site, k), self.string_writes(meta.site)))
        return found

    def joined(self, parts: Iterable[frozenset[AbstractValue]]) -> frozenset[AbstractValue]:
        """The union of parts, as one set for every union of the same values. The parts are mostly the same sets,
        each holding every escaped value of its kinds, so each is joined once."""
        distinct = list({id(part): part for part in parts}.values())
        found = distinct[0] if len(distinct) == 1 else frozenset().union(*distinct)
        return self.handler_values.setdefault(found, found)

    def absent(self, site: int, name: bytes) -> bool:
        """Whether a read can find name missing in site's tables."""
        return self.absence.get(site, MISSING_ALL).absent(name)

    def fixed_handlers(self, sites: Iterable[int], name: bytes) -> Optional[tuple[frozenset, bool]]:
        """What the metatables of these sites' tables hold under name, when nothing can take it away: each of those
        metatables holds something there from when it is built, which nothing replaces with nil or by a key the
        flow can't name; and whether every table surely has a metatable. None if any metatable may not hold it."""
        found: set[AbstractValue] = set()
        always = True
        for site in sites:
            metatables = self.metatable(site)
            if site not in self.metatabled or not metatables or Primitive.NIL in metatables:
                always = False
            for meta in metatables:
                if meta == Primitive.NIL:
                    continue
                if not isinstance(meta, Table) or self.absent(meta.site, name) \
                        or self.string_writes(meta.site):
                    return None
                found |= self.field(meta.site, name)
        if not found or Primitive.NIL in found:
            return None
        return frozenset(found), always

    def metamethod(self, sites: Iterable[int], name: bytes) -> Optional[int]:
        """FunctionInfo.index of the one cart function every table of these sites runs as its metatable's name: each
        table surely has a metatable, and each of those surely holds that function there. None if any may not."""
        fixed = self.fixed_handlers(sites, name)
        if fixed is None or not fixed[1] or len(fixed[0]) != 1:
            return None
        handler = next(iter(fixed[0]))
        return handler.function if isinstance(handler, Fn) else None

    def escaped(self, escaping: int) -> frozenset[AbstractValue]:
        """The escaped values of a lattice kind (Escaped)."""
        return self._decode(self.escapes.values[escaping])

    def global_(self, name: str) -> frozenset:
        return self.field(GLOBALS, p8scii.encode(name))

    def tostr_replaced(self) -> bool:
        """Whether the global tostr, which print, printh and stop turn their argument into text with, can hold
        anything but the builtin: stored there by its name, as the _ENV table refuses a store by a computed key into
        the global of a builtin the compiled cart calls, which tostr is until the cart names it."""
        return bool(self.global_("tostr") - {Native("tostr")})

    def within(self, site: int, bound: Range) -> bool:
        """Whether a read the bound holds for finds an element in every table of site (_Solver.within)."""
        if site not in self.dense_sites:
            return False
        return ArrayFacts(not self.resized(site), bool(self.site_handlers(site, "__len")),
                          Primitive.NIL in self.elements(site), self.site_set(SiteSet.LENGTHS, site)).within(bound)


@dataclass(frozen=True)
class _Without:
    """A watcher passing on what its node gains but the excluded values, as bits: one decoding them into values to
    take those out and encoding the rest again for its target costs as much as the values it passes on, at every
    step, and the reads of what a cart's every table can hold pass on very many."""
    target: NodeId
    excluded: int


@final
@dataclass(frozen=True)
class _Kinds:
    """A watcher passing on what its node gains of some lattice kinds, as bits: a test of a value's type, or what a call
    can call of what its callee holds. The escaped values of those kinds go on as the one bit standing for them."""
    target: NodeId
    kinds: int


@final
@dataclass(frozen=True)
class _Within:
    """A watcher passing on what its node gains that other holds too. Two of them, one on each node, give target
    what both nodes hold: the tables of a chain that answer a name with a function, say, without a node or an edge
    for each table of each chain."""
    target: NodeId
    other: NodeId


@final
@dataclass(frozen=True)
class _Meet:
    """A watcher passing on what its node gains that other holds too, as the lattice has it: a number one holds is in
    the other's Primitive.NUMBER, a string in its Primitive.STRING. Two of them, one on each node, give target what
    both nodes hold."""
    target: NodeId
    other: NodeId


@dataclass(frozen=True)
class BuiltinMade:
    """A table, iterator or coroutine a builtin call makes, by the call as the source has it: what a context's key
    names of them, which the contexts the call runs in each make their own of."""
    made: type
    call: tuple[object, ...]


def _fact_context(key: tuple[object, ...]) -> Optional["Context"]:
    """The context keyed by facts an operation's key runs in, if it runs in one."""
    for part in key:
        if isinstance(part, Context):
            return part.root if part.site[0] == "facts" else None
        if type(part) is tuple:
            found = _fact_context(part)
            if found is not None:
                return found
    return None


def _syntactic(key: tuple[object, ...]) -> tuple[object, ...]:
    """A call's key as the source has it, each context of the caller as its function."""
    return tuple(part.function if isinstance(part, Context) else _syntactic(part) if type(part) is tuple else part
                 for part in key)


@dataclass(frozen=True)
class _OwnCall:
    """What a call or an operator of a context passes what it calls, and what its code calls there, of which only
    those are its own callees whose effects are its own: a builtin it calls can call others with the same key."""
    arguments: ir.Arguments
    # the node of the values it calls. None for a call of a function or builtin.
    callees: Optional[NodeId]
    # the builtin a call of one calls
    builtin: Optional[str]
    # an operator's call of its metamethods, by the step of a concatenation's chain (compute_operands)
    step: int


# a value as a context's key names it (_Solver.key_value)
KeyValue = AbstractValue | BuiltinMade
# what a context is keyed by: how many arguments its calls pass, and the source values each argument the function
# inspects holds
Key = tuple[ResultCount, tuple[frozenset[KeyValue], ...]]


@dataclass
class _Admitted:
    """The values whose source value (_Solver.key_value) is among values, as bits: those found so far to be, among
    those looked at so far. A position not keyed takes every value."""
    values: Optional[frozenset[KeyValue]]
    passed: int = 0
    known: int = 0
    # a context no call is keyed by any more takes nothing more: what it found is all its calls' contexts find too
    retired: bool = False


@final
@dataclass(frozen=True)
class _Admit:
    """A watcher passing on what its node gains that admitted takes: a call's argument into a context keyed by what
    that argument held, which takes from it only what its key names."""
    target: NodeId
    admitted: _Admitted


@dataclass
class _Relabelled:
    """What a context of a factory hands back to one call site, with each table the context made as that call site's
    clone of it: the bits passed on as they are, and those of each made table, among those looked at so far."""
    context: "Context"
    site: tuple[object, ...]
    plain: int = 0
    known: int = 0
    clones: dict[int, int] = field(default_factory=dict)


@final
@dataclass(frozen=True)
class _Relabel:
    """A watcher passing on what a context's result gains to a call site's result, as relabelled names it there."""
    target: NodeId
    relabelled: _Relabelled


@final
@dataclass(frozen=True)
class _Sites:
    """A watcher told the sites of the tables its node gains, as they come in together, and the escaped tables as one
    batch once it gains their bit: whatever it does with a batch is what it does with each of its tables."""
    react: Callable[[Batch], None]


@final
@dataclass(frozen=True)
class _Nil:
    """A watcher told each time its node gains nil, which no escaped value is, so it never follows them."""
    react: Callable[[], None]


@final
@dataclass(frozen=True)
class _Bits:
    """A watcher told what its node gains as bits, for one that asks only something the bits answer without
    decoding them: whether nil is among them, or the sites of the tables among them."""
    react: Callable[[int], None]


@final
@dataclass(frozen=True)
class _Tops:
    """A watcher told what its node gains as bits, the bit of a kind's escaped values (Escaped) as it is rather than
    the values: for a reaction that does the same for each of them in every call it reacts for, which is then done
    once for all those calls rather than for each."""
    react: Callable[[int], None]


@dataclass
class _KeyPart:
    """The source values one argument of a call holds, as its key takes them, kept up as the argument gains values."""
    values: set[KeyValue] = field(default_factory=set)

    def gain(self, values: Iterable[KeyValue]) -> bool:
        """Whether the part grew."""
        before = len(self.values)
        self.values.update(values)
        return len(self.values) != before


@dataclass
class _KeyedCall:
    """A call of a cart function by the operation of key, which runs in the context keyed by the source values its
    arguments hold at the positions the function inspects (demand.py), entered anew once those grow."""
    key: tuple[object, ...]
    callee: "Fn"
    entry: EntryMode
    args: list[NodeId]
    bundle: tuple[object, ...]
    relevant: tuple[int, ...]
    parts: tuple[_KeyPart, ...]
    count: Optional[ResultCount] = None
    entered: Optional[Key] = None
    by_site: bool = False
    # the calls of each context of the caller at this call site, by key, with where their results go
    callers: list[tuple[tuple[object, ...], tuple[object, ...]]] = field(default_factory=list)
    entered_contexts: list["Context"] = field(default_factory=list)


class EntryPart(Enum):
    """Which of a table's entries a generic for's step gives as its first two values."""
    KEY = auto()
    VALUE = auto()


@dataclass(frozen=True)
class _EntryPick:
    step: ir.Value
    part: EntryPart


class CopiedName(Enum):
    """How a copy writes what the walked tables hold under a name."""
    BY_NAME = auto()
    UNDER_ANY_STRING = auto()


@dataclass
class _Copy:
    """A write copying the entries a generic for walks (copy_entries): the tables it walks and the batches of tables
    it writes, as they come, and how many tables those are, whether any walked table has number keys, the keys it
    has copied that are strings, the walked tables that have each name, how it copies each name it has decided on
    (decide_names) and whether a decision is waiting, and whether it has become a write of any key with any
    value."""
    sources: list[int] = field(default_factory=list)
    batches: list[frozenset[int]] = field(default_factory=list)
    numbered: bool = False
    names: set[AbstractValue] = field(default_factory=set)
    carried: dict[bytes, list[int]] = field(default_factory=dict)
    decided: dict[bytes, CopiedName] = field(default_factory=dict)
    deciding: bool = False
    written: int = 0
    widened: bool = False


@dataclass
class _ChainFollowers:
    """What follows a site's chain of __index or __newindex tables: for each key read or written along it, what
    takes each batch of the tables the site's metatables hold under the name and what takes the chain's merge, the
    batches they have taken, and the constructors along the chain until it merges."""
    followers: list[tuple[Callable[[Batch], None], Callable[[], None]]]
    constructors: set[int] = field(default_factory=set)
    seen: list[Batch] = field(default_factory=list)
    merged: bool = False


@dataclass
class _EscapedSite:
    """An escaped table's site as the reads of every escaped table see it (_EscapedReads): what makes it miss the
    names they read, and where a read missing one goes on from it."""
    owner: int
    # the names its own fields can hold nil under
    nil_fields: set[bytes] = field(default_factory=set)
    # its tables can miss every name, as a write with a computed string key can store nil in them
    missing_all: bool = False
    # a read missing a key can stop at its tables (chain_end), watched once one can miss a key
    ended: bool = False
    ends: bool = False
    # its metatables hold something under __index, its chain of __index tables is followed, the batches of tables
    # they hold there, and its chain merged
    handled: bool = False
    following: bool = False
    batches: list[Batch] = field(default_factory=list)
    merged: bool = False
    # the groups it is in
    groups: list["_EscapedSlots"] = field(default_factory=list)


@dataclass
class _EscapedSlots:
    """A group of escaped tables (EscapedGroup), with what each key's slots of all of them hold."""
    group: EscapedGroup
    strings: NodeId
    sites: list[int] = field(default_factory=list)
    owners: set[int] = field(default_factory=set)
    keys: dict[Keyed, NodeId] = field(default_factory=dict)


class _EscapedReads:
    """Every read of a key from the escaped tables, one node for each key and mode (_Solver.escaped_lookup) rather
    than each escaped table's lookup of the key joined: every read through the bit of escaped tables would otherwise
    make a lookup, its slots and their watchers for every escaped table and every key read so, though almost every
    escaped table is read the same way as the others.
    What the node takes of each escaped table is what its lookup (_Solver.site_lookup) would give: what the table
    holds under the key but nil, and, once it can miss the key, nil where a read can stop at it and what reading the
    key along its chain of __index tables gives. What escaped tables hold under a key is joined for all of them
    (slots), and for those along the merged chains of __index tables, which a read along any merged chain reads
    (_Solver.merged_lookup). A table can always miss a key that isn't a constant string, and misses a name once its
    field holds nil, its computed-key writes store nil, or its constructor's tables can be found without it
    (absence.py), which is the same for every escaped table of a constructor. A missing key goes on along the chain
    by the batches of __index tables its metatables hold, which most escaped tables share."""

    def __init__(self, solver: "_Solver"):
        self.solver = solver
        self.started = False
        # by key, its nodes, one for each mode it is read in
        self.reads: dict[Keyed, list[tuple[ir.IndexMode, NodeId]]] = {}
        # whether some name is read in Lua's mode, which alone goes on along chains of __index tables, and some other
        # key, which every table misses
        self.chained = False
        self.unnamed = False
        self.sites: dict[int, _EscapedSite] = {}
        self.owners: dict[int, list[int]] = {}
        self.groups = {group: _EscapedSlots(group, solver.nodes.escaped_strings[group]) for group in EscapedGroup}
        # the names whose absence each constructor's tables are watched for, and by constructor, the names its tables
        # can be found without
        self.watched: set[tuple[int, bytes]] = set()
        self.absent: dict[int, set[bytes]] = {}
        # by node of a key read in Lua's mode, the batches of __index tables it reads the key along, whether it
        # reads it along the merged chains, and whether it has nil from a read stopping at a table missing it
        self.followed: dict[NodeId, set[Batch]] = {}
        self.merged: set[NodeId] = set()
        self.ended: set[NodeId] = set()

    def start(self) -> None:
        if not self.started:
            self.started = True
            self.solver.each_escaped(self.escaped)

    def read(self, k: Keyed, mode: ir.IndexMode, node: NodeId) -> None:
        """node is what reading k in mode from any escaped table gives."""
        solver = self.solver
        self.start()
        first = k not in self.reads
        self.reads.setdefault(k, []).append((mode, node))
        held = self.slots(EscapedGroup.ALL, k)
        if mode != ir.IndexMode.LUA:
            solver.edge(held, node)
        else:
            solver.edge_without(held, node, NIL_VALUE)
            if isinstance(k, Str) and not self.chained:
                self.chained = True
                for site in self.sites:
                    self.watch_handled(site)
            if not isinstance(k, Str) and not self.unnamed:
                self.unnamed = True
                for site, state in self.sites.items():
                    if not state.following:
                        self.follow(site)
        if isinstance(k, Str) and first:
            for site in self.sites:
                self.watch_field(site, k)
        for site, state in self.sites.items():
            if self.missing(state, k):
                self.missed(site, k)

    def slots(self, group: EscapedGroup, k: Keyed) -> NodeId:
        """What every escaped table of group holds under k, nil included where one can miss it."""
        found = self.groups[group]
        node = found.keys.get(k)
        if node is not None:
            return node
        node = found.keys[k] = self.solver.nodes.escaped_slots[group, k]
        if isinstance(k, Str):
            self.solver.edge(found.strings, node)
            for owner in found.owners:
                self.watch_absent(owner, k.value)
        elif _numbered(k):
            self.solver.add(node, NIL_VALUE)
        for site in found.sites:
            self.site_slots(site, k, node)
        return node

    def site_slots(self, site: int, k: Keyed, node: NodeId) -> None:
        """node takes what site's tables hold under k but its constructor's missing names' nil (owner_missing)."""
        solver = self.solver
        if not isinstance(k, Str):
            solver.slots_read(node, site, k)
            return
        if site == GLOBALS:
            solver.add(node, solver.builtin_globals(k))
        found = solver.nodes.field.get((site, k.value))
        if found is not None:
            solver.edge(found, node)

    def escaped(self, batch: frozenset[int]) -> None:
        for site in sorted(batch):
            owner = self.solver.constructors.get(site, site)
            state = self.sites[site] = _EscapedSite(owner)
            self.owners.setdefault(owner, []).append(site)
            self.join(EscapedGroup.ALL, site)
            strings = self.solver.strings(site)
            self.solver.watch(strings, _Nil(partial(self.strings_missing, site)))
            if self.chained:
                self.watch_handled(site)
            if self.unnamed:
                self.follow(site)
            for k in self.reads:
                if isinstance(k, Str):
                    self.watch_field(site, k)
                if self.missing(state, k):
                    self.missed(site, k)

    def join(self, group: EscapedGroup, site: int) -> None:
        solver = self.solver
        found = self.groups[group]
        found.sites.append(site)
        state = self.sites[site]
        state.groups.append(found)
        solver.edge(solver.strings(site), found.strings)
        if state.owner not in found.owners:
            found.owners.add(state.owner)
            for k in found.keys:
                if isinstance(k, Str):
                    self.watch_absent(state.owner, k.value)
        absent = self.absent.get(state.owner, ())
        for k, node in found.keys.items():
            self.site_slots(site, k, node)
            if isinstance(k, Str) and k.value in absent:
                solver.add(node, NIL_VALUE)

    def merged_chain(self, site: int, k: Keyed) -> Optional[NodeId]:
        """What the escaped tables along the merged chains hold under k, site's included, or None if site's tables
        haven't escaped."""
        state = self.sites.get(site)
        if state is None:
            return None
        found = self.groups[EscapedGroup.MERGED]
        if found not in state.groups:
            self.join(EscapedGroup.MERGED, site)
        return self.slots(EscapedGroup.MERGED, k)

    def watch_handled(self, site: int) -> None:
        self.solver.when_handled(site, b"__index", lambda: self.handled(site))

    def watch_field(self, site: int, k: Str) -> None:
        """Watches site's field of the name read k, if made, for nil."""
        found = self.solver.nodes.field.get((site, k.value))
        if found is not None:
            self.solver.watch(found, _Nil(lambda: self.field_missing(site, k)))

    def field_made(self, site: int, name: bytes, found: NodeId) -> None:
        """site's field of name is made now."""
        state = self.sites.get(site)
        if state is None:
            return
        k = Str(name)
        for group in state.groups:
            node = group.keys.get(k)
            if node is not None:
                self.solver.edge(found, node)
        if k in self.reads:
            self.solver.watch(found, _Nil(lambda: self.field_missing(site, k)))

    def watch_absent(self, owner: int, name: bytes) -> None:
        """Watches for the tables of owner, a constructor some escaped table is of, to be found without name."""
        solver = self.solver
        # a builtin is in its global from the start, so the global is nil only where the cart puts nil
        if owner == GLOBALS and solver.is_builtin(name.decode("latin1")) or (owner, name) in self.watched:
            return
        self.watched.add((owner, name))
        solver.watch(solver.absence.absent(owner, name), _Nil(lambda: self.owner_missing(owner, name)))

    def owner_missing(self, owner: int, name: bytes) -> None:
        self.absent.setdefault(owner, set()).add(name)
        k = Str(name)
        for found in self.groups.values():
            node = found.keys.get(k)
            if node is not None and owner in found.owners:
                self.solver.add(node, NIL_VALUE)
        if k not in self.reads:
            return
        for site in self.owners[owner]:
            state = self.sites[site]
            if not state.missing_all and name not in state.nil_fields:
                self.missed(site, k)

    def field_missing(self, site: int, k: Str) -> None:
        state = self.sites[site]
        if k.value in state.nil_fields:
            return
        missing = self.missing(state, k)
        state.nil_fields.add(k.value)
        if not missing:
            self.missed(site, k)

    def strings_missing(self, site: int) -> None:
        state = self.sites[site]
        if state.missing_all:
            return
        missing = [k for k in self.reads if isinstance(k, Str) and not self.missing(state, k)]
        state.missing_all = True
        for k in missing:
            self.missed(site, k)

    def missing(self, state: _EscapedSite, k: Keyed) -> bool:
        """Whether state's tables can miss k."""
        if not isinstance(k, Str):
            return True
        return state.missing_all or k.value in state.nil_fields or k.value in self.absent.get(state.owner, ())

    def missed(self, site: int, k: Keyed) -> None:
        """site's tables can miss k, which a read of it in Lua's mode can stop at, or go on from along their
        chain."""
        state = self.sites[site]
        reads = [node for mode, node in self.reads[k] if mode == ir.IndexMode.LUA]
        if not reads:
            return
        if not state.ended:
            state.ended = True
            self.solver.watch(self.solver.chain_end(site), _Nil(lambda: self.ends(site)))
        if state.handled and not state.following:
            self.follow(site)
        for node in reads:
            self.go_on(state, k, node)

    def go_on(self, state: _EscapedSite, k: Keyed, node: NodeId) -> None:
        """node, a read of k in Lua's mode, takes where it goes on from state's tables missing k."""
        solver = self.solver
        if state.ends and node not in self.ended:
            self.ended.add(node)
            solver.add(node, NIL_VALUE)
        followed = self.followed.setdefault(node, set())
        for batch in state.batches:
            if batch not in followed:
                followed.add(batch)
                found = solver.site_lookups(k, ir.IndexMode.LUA, batch)
                if found != node:
                    solver.edge(found, node)
        if state.merged and node not in self.merged:
            self.merged.add(node)
            solver.edge(solver.merged_lookup(k, ir.IndexMode.LUA), node)

    def chained_reads(self, state: _EscapedSite) -> list[tuple[Keyed, NodeId]]:
        """The reads in Lua's mode of the keys state's tables can miss."""
        return [(k, node) for k, nodes in self.reads.items() if self.missing(state, k)
                for mode, node in nodes if mode == ir.IndexMode.LUA]

    def ends(self, site: int) -> None:
        state = self.sites[site]
        state.ends = True
        for k, node in self.chained_reads(state):
            self.go_on(state, k, node)

    def handled(self, site: int) -> None:
        state = self.sites[site]
        state.handled = True
        if not state.following and self.chained_reads(state):
            self.follow(site)

    def follow(self, site: int) -> None:
        state = self.sites[site]
        state.following = True

        def batch(found: Batch) -> None:
            state.batches.append(found)
            for k, node in self.chained_reads(state):
                self.go_on(state, k, node)

        def merged() -> None:
            state.merged = True
            for k, node in self.chained_reads(state):
                self.go_on(state, k, node)
        self.solver.follow_chain(site, b"__index", batch, merged)


@dataclass(frozen=True)
class _TableCall:
    key: tuple[object, ...]
    args: list[NodeId]
    result: tuple[object, ...]


class BuiltinCall(Enum):
    """How the cart calls a builtin: by its name, a call the evaluator can work out (_Solver.fold_builtin), or
    through a value, which could hold something else."""
    BY_NAME = auto()
    THROUGH_VALUE = auto()


class Worklist(Enum):
    """The order the solve takes up the work it has queued. What it finds must not depend on that order, which tests
    check by solving under each of these and of Shuffled orders and comparing the solutions (solution.py)."""
    # as the work was queued: what every compile uses
    QUEUED = auto()
    # the other end of each queue first, and a node's watchers last added first
    REVERSED = auto()


@dataclass(frozen=True)
class Shuffled:
    """Each queue taken from either end at random, and a node's watchers in a random order, from the seed."""
    seed: int


WorklistOrder = Worklist | Shuffled


# what waits for a site's metatables to hold something under a name (when_handled): a reaction, or a node joining what
# a member function gives for the site, which one pair does for every site of a batch: most sites never get a
# metatable, and a reaction of each site's own for each batch it is in would be held for the whole solve
_Waiting = Callable[[], None] | tuple[Callable[[int], NodeId], NodeId]

_Watcher = Callable[[frozenset[AbstractValue]], None] | _Without | _Kinds | _Within | _Meet | _Admit | _Relabel | _Bits \
    | _Sites | _Tops | _Nil
# the watchers told bits rather than values
_ENCODED_WATCHERS = frozenset({_Without, _Kinds, _Within, _Meet, _Admit, _Relabel, _Bits, _Sites, _Nil})
_Reaction = tuple[_Watcher, int]
_CountReaction = tuple[Callable[[ResultCount], None], ResultCount]
_Queued = TypeVar("_Queued")


@dataclass(frozen=True)
class _Schedule:
    """How the solve takes the next item of each of its queues, and the watchers of a node, in a WorklistOrder."""
    pending: Callable[[], NodeId]
    reaction: Callable[[], _Reaction]
    count: Callable[[], _CountReaction]
    watchers: Callable[[list[_Watcher]], Iterable[_Watcher]]


def _either_end(queue: deque[_Queued], choice: random.Random) -> Callable[[], _Queued]:
    return lambda: queue.popleft() if choice.random() < 0.5 else queue.pop()


def _schedule(order: WorklistOrder, pending: deque[NodeId], reactions: deque[_Reaction], counts: deque[_CountReaction]
              ) -> _Schedule:
    # reactions were always taken last queued first, and the other queues first queued first
    match order:
        case Worklist.QUEUED:
            return _Schedule(pending.popleft, reactions.pop, counts.popleft, tuple)
        case Worklist.REVERSED:
            return _Schedule(pending.pop, reactions.popleft, counts.pop, lambda watchers: tuple(reversed(watchers)))
        case Shuffled(seed):
            choice = random.Random(seed)
            return _Schedule(_either_end(pending, choice), _either_end(reactions, choice), _either_end(counts, choice),
                             lambda watchers: choice.sample(watchers, len(watchers)))
    raise AssertionError(order)


@dataclass(frozen=True)
class _Made:
    """The nodes a call records how it is made in (CallsMade): the values it calls on its own, and TRUE once merged."""
    apart: NodeId
    merged: NodeId


@final
class _MethodHolders:
    """The tables registered as receivers of method calls of a name, and the functions and tables some call apart
    is made with under it, as bits: only of those is it gathered which of the tables hold them."""
    def __init__(self) -> None:
        self.sites: list[int] = []
        self.wanted = 0


@final
@dataclass(frozen=True)
class _CallsApart:
    """The calls of callees a call reached, each on its own, which make makes once the solve has nothing else to do if
    still_apart holds then: past it the call is merged, and the merged call makes them."""
    key: tuple[object, ...]
    make: Callable[[], None]
    still_apart: Callable[[], bool]


class _GlobalsReach:
    """The tables whose chain of __index tables reaches the global table, as bits over the solver's values: a table
    reaches it when one of its metatables leads to it, and a metatable leads to it when one of its __index tables
    reaches it. The links are the solver's own sets, taken as they are: through a table to each of its metatables'
    handlers instead, a cart whose every table can have every metatable has as many links as tables times
    metatables times handlers. The solve only adds to those sets, so what reaches is kept across the start order's
    rounds, and each round goes from what the sets gained since."""

    # backwards from the global table along the links from a table to its __index tables, once for every
    # table: following each table's chain on its own goes again over the chains they share

    def __init__(self, solver: _Solver):
        self.solver = solver
        self.values_seen = 0
        # the solver's indexes of its tables with their sites, and of those that are some table's metatable
        self.sites: dict[int, int] = {}
        self.tables: list[int] = []
        self.table_bits = 0
        self.metatables: list[int] = []
        self.metatable_bits = 0
        # what each table's metatables and each metatable's __index tables held when last looked at
        self.metatables_seen: dict[int, int] = {}
        self.handlers_seen: dict[int, int] = {}
        # those not reaching it yet, and those not leading to it yet, which are all that can come to
        self.apart: list[int] = []
        self.idle: list[int] = []
        self.reaching = 0
        self.leading = 0

    def bits(self) -> tuple[int, int]:
        """The global table and the tables reaching it, as they are now."""
        solver = self.solver
        reached = 0
        for index in range(self.values_seen, len(solver.values)):
            value = solver.values[index]
            if not isinstance(value, Table):
                continue
            self.sites[index] = value.site
            self.tables.append(index)
            self.apart.append(index)
            self.table_bits |= 1 << index
            if value.site == GLOBALS:
                reached |= 1 << index
        self.values_seen = len(solver.values)
        for table in self.tables:
            new = self.gained(self.metatables_seen, table, solver.nodes.meta.get(self.sites[table])) & self.table_bits
            unseen = new & ~self.metatable_bits
            self.metatable_bits |= unseen
            while unseen:
                low = unseen & -unseen
                self.metatables.append(low.bit_length() - 1)
                self.idle.append(low.bit_length() - 1)
                unseen ^= low
            if new & self.leading:
                reached |= 1 << table
        led = 0
        for meta in self.metatables:
            site = self.sites[meta]
            nodes = solver.nodes
            if self.gained(self.handlers_seen, meta, nodes.field.get((site, b"__index")), nodes.strings.get(site)) \
                    & self.reaching:
                led |= 1 << meta
        self.reach(reached, led)
        own = solver.index.get(Table(GLOBALS))
        return 0 if own is None else 1 << own, self.reaching

    def gained(self, seen: dict[int, int], index: int, *nodes: Optional[NodeId]) -> int:
        """What nodes hold, those made yet, that seen didn't have for index, which then has it."""
        held = 0
        for node in nodes:
            if node is not None:
                held |= self.solver.bits_held(node)
        before = seen.get(index, 0)
        # a number gives way to any number, which no table is
        if before & ~held & ~self.solver.num_bits:
            keys = [self.solver.keys[node] for node in nodes if node is not None]
            raise AssertionError(f"{keys} lost values the reach to the global table followed")
        seen[index] = held
        return held & ~before

    def reach(self, tables: int, metatables: int) -> None:
        """Takes tables as reaching the global table and metatables as leading to it, and so every table having one
        of those metatables and every metatable having one of those tables under __index."""
        while True:
            metatables &= ~self.leading
            if metatables:
                self.leading |= metatables
                self.idle = [meta for meta in self.idle if not self.leading & 1 << meta]
                tables |= sum(1 << table for table in self.apart if self.metatables_seen.get(table, 0) & metatables)
            tables &= ~self.reaching
            if not tables:
                return
            self.reaching |= tables
            self.apart = [table for table in self.apart if not self.reaching & 1 << table]
            metatables = sum(1 << meta for meta in self.idle if self.handlers_seen[meta] & tables)


class _Solver:
    def __init__(self, res: Resolution, functions: dict[int, ir.Function[ir.Solved]], infos: dict[int, FunctionInfo],
                 is_builtin: Callable[[str], bool], direct: dict, facts: dict[str, Builtin], initialized: set[str],
                 folder: Folder, order: WorklistOrder = Worklist.QUEUED, forwarding: Forwarding = Forwarding.NONE):
        self.res, self.is_builtin, self.folder = res, is_builtin, folder
        # what is decided once the solve has nothing else to do (run), each deciding from the sets as they are then
        # what it does, which runs once every one has decided
        self.at_rest: list[Callable[[], Optional[Callable[[], None]]]] = []
        # the loops whose runs can be solved apart waiting to be decided (enter_loop) once nothing else is left to
        # decide
        self.unrolls_at_rest: list[Callable[[], Optional[Callable[[], None]]]] = []
        # what the evaluator gave each builtin call it folded, and those that took the builtin's own model too
        self.builtin_folds: dict[tuple[object, ...], Evaluation] = {}
        self.generic_builtins: set[tuple[object, ...]] = set()
        # the texts the cart's code makes as it runs that the solve holds as constants: what concatenations and the
        # split calls it doesn't fold give (ValueFlow.made_texts)
        self.made_texts: set[bytes] = set()
        # the concatenations waiting for the solve to come to rest to give what their operands hold (concat_at_rest)
        self.concats_waiting: set[tuple[Context, ir.Value, int]] = set()
        # the concatenations, by context, value and step, each text one of them made was made from
        self.text_origins: dict[bytes, frozenset[tuple[Context, ir.Value, int]]] = {}
        # what split gives each text by each separator, its pieces where they are constants (split_shape)
        self.split_shapes: dict[tuple[AbstractValue, AbstractValue, bool], Optional[tuple[AbstractValue, ...]]] = {}
        # by function, and by each context of one as well
        self.functions: dict[int | Context, ir.Function[ir.Solved]] = {index: function for index, function in functions.items()}
        self.infos: dict[int | Context, FunctionInfo] = {index: info for index, info in infos.items()}
        self.direct, self.facts, self.initialized = direct, facts, initialized
        # by node, its key
        self.keys: list[NodeKey] = []
        self.nodes = Nodes(self)
        # each set is a bitset over the abstract values met so far, by their index here: unions and what's new are
        # then single integer operations, however many values a set holds
        self.sets: list[int] = []
        # nodes on a cycle of edges end up holding the same values, so each cycle found is merged into one node, its
        # representative, which holds, passes on and watches for all of them: a value then crosses the cycle once
        # rather than once per node. A node's own set, edges and watchers are its representative's
        self.representative: list[NodeId] = []
        # how many times a node has gained values, and how many it will have when the solver looks for cycles
        # next: a search goes over every edge, so it waits for the solve to have done some multiple of that much work
        self.propagated = 0
        self.next_cycle_search = 0
        self.index: dict[AbstractValue, int] = {}
        # the bits of escaped values come first: whether a set holds one is asked of nearly every value it gains, and
        # the lowest bits are found without going over the rest of the set
        self.values: list[AbstractValue] = [Escaped(escaping) for escaping in ESCAPING_KINDS]  # type: ignore[misc]
        # the bits of the numbers met so far (Num), and of any number, which a set holding two numbers holds instead
        self.num_bits = 0
        # the bits of the tables met so far, and of nil once met
        self.table_bits = 0
        self.nil_bit = 0
        # by the bits of some tables, their sites (table_sites), and by some sites, their constructors, as a watcher
        # asked for them
        self.bits_sites: dict[int, frozenset[int]] = {}
        self.sites_constructors: dict[frozenset[int], frozenset[int]] = {}
        # by kind that can escape, the bits of its values met so far
        self.kind_bits: dict[int, int] = {kind: 0 for kind in ESCAPING_KINDS}
        # by lattice kind, the bits of its values met so far; and by kinds, theirs together, until a value is met
        self.lattice_bits: dict[int, int] = {}
        self.lattice_masks: dict[int, int] = {}
        # the node values escape into once made, the bit of each kind's escaped values (Escaped) once one has, all
        # those bits, and by them the kinds' bits together
        self.top_root: Optional[NodeId] = None
        self.top_bit: dict[int, int] = {}
        self.top_bits = 0
        self.escaped_tables_bit = 0
        self.top_masks: dict[int, int] = {}
        # by the bits of some kinds, their escaped values, until the root gains more
        self.escaped_cache: dict[int, int] = {}
        # the watchers told the escaped values of some kinds as they come, with the bits of those kinds and the node
        # they watch: watching a node holding them, each is told them as the root gains them rather than the node
        # passing each on (by id, as a watcher can be a closure or hold one)
        self.top_watchers: dict[int, tuple[_Watcher, int, NodeId]] = {}
        # those watchers by the bits they follow, which are told together
        self.top_groups: dict[int, dict[int, _Watcher]] = {}
        # by the bits an edge leaves out, their kinds
        self.excluded_kinds: dict[int, int] = {}
        # what the root gained that they weren't told yet: they are told once nothing else is pending, so that the
        # many of them are told the values escaping in a few large batches rather than as each comes
        self.top_pending = 0
        # the keys of the accesses writing into the global table under a computed string key, where values escape
        self.escaping_writes: set[tuple[object, ...]] = set()
        self.number_bit = self.bits(NUMBER)
        self.decoded: dict[int, frozenset] = {}
        # most nodes have no watcher and pass their values to one node, and a cart makes very many nodes: None
        # until a node has any, and a lone target as itself rather than in a set
        self.edges: list[None | NodeId | set[NodeId]] = []
        self.watchers: list[None | list[Callable]] = []
        # nodes whose new values haven't reached their edges and watchers yet, each queued once with everything it
        # gained meanwhile, so a node passes on many values in one step rather than one step each
        self.pending: deque[NodeId] = deque()
        self.delta: list[int] = []
        self.reactions: deque[_Reaction] = deque()
        self.done: set = set()
        self.through_values: set[int] = set()
        self.invoked: set[int] = set()
        self.cart_names: set[bytes] = set()
        self.cart_names_unknown = False
        # sites that build one table at most: a constructor of the main chunk, which runs once, that no path there
        # comes back to, so a table of one is the same table wherever it's found
        self.single_sites: set[int] = set()
        # the constructors whose sites are single ones (solve sets them)
        self.single_constructors: frozenset[int] = frozenset()
        # index reads and writes whose key's range is known (bounds.py), by function and result or id(operation),
        # and by their key here once reached: a read finds no nil where within() holds of the tables it reads, and a
        # write keeps their length where every key it can write is within it
        self.bounds: dict[tuple[int, object], Bound] = {}
        # the generic for loops a bound of a key one of them gives needs to be the builtin's (bounds.Condition)
        self.bound_conditions: dict[tuple[int, object], frozenset[Condition]] = {}
        for index, lowered in functions.items():
            found = access_bounds(lowered)
            self.bounds.update({(index, result): bound for result, bound in found.reads.items()})
            self.bounds.update({(index, op): bound for op, bound in found.writes.items()})
            self.bound_conditions.update({(index, at): needed for at, needed in found.conditions.items()})
        self.bounded: dict[tuple, Bound] = {}
        # the accesses whose bound stopped holding once a loop it needed was found to be another, and the sites
        # the writes among them kept the length of while it held
        self.lapsed: set[tuple] = set()
        # by bounded access writing number keys, the tables it reached as the bound held, how and where
        self.bounded_stores: dict[tuple, list[tuple[Batch, NumberStore, ir.IndexMode]]] = defaultdict(list)
        # sites whose tables are built at a known length with no holes, unless an element can be nil: split calls
        # and constructors of only positional values
        self.dense_sites: set[int] = set()
        self.keyed_sites: set[int] = set()
        # constructors whose trailing call's results are their last elements, by function and table, whose length
        # waits on how many results that call gives
        self.appended: set[tuple[int, ir.Value]] = {
            (index, op.owner) for index, lowered in functions.items() for block in lowered.blocks
            for op in block.operations if isinstance(op, ir.AppendResults)}
        # the keys of a constructor's own stores, which build its tables rather than change them
        self.construction_stores: set[tuple] = set()
        # the keys of the stores t[#t] = v and t[#t+1] = v, which write at the end of t, and of a positional
        # constructor's last element, neither of which can leave a hole
        self.end_stores: set[tuple] = set()
        self.end_store_ops: dict[int, frozenset[int]] = {}
        # by function, the results of its calls of builtins by name that it uses only as all the arguments after
        # the first ones of another such call, which nothing else can change a table of in between; and by the
        # key of such a call, the key of the call whose results it is passed
        self.handed_results: dict[int, frozenset[ir.Value]] = {}
        self.handed: dict[tuple[object, ...], tuple[object, ...]] = {}
        # by the key of a builtin call, what makes each call it was passed a table of take the builtin's own model
        self.handed_to: dict[tuple[object, ...], list[Callable[[], None]]] = defaultdict(list)
        # tables a builtin call makes are a site of their own, numbered below GLOBALS in the order the solve meets
        # them, as the cart's constructors are numbered above it in the source's
        self.builtin_sites: dict[tuple, int] = {}
        # by such a site, its call with each context as its function
        self.builtin_names: dict[int, tuple[object, ...]] = {}
        # by site of the tables, iterators and coroutines contexts keyed by facts make, the depth of the context
        # making them (key_value), and the depth of each such context
        self.fact_sites: dict[int, int] = {}
        self.context_depth: dict[Context, int] = {}
        # constructors folded inside others are numbered below GLOBALS too, so a builtin's sites start below them:
        # sharing a number, a builtin's tables and a folded constructor's would be one site to the solve
        self.first_builtin_site = min([GLOBALS, *(op.source.expression for lowered in self.functions.values()
                                                  for block in lowered.blocks for op in block.operations
                                                  if isinstance(op, ir.Allocate))]) - 1
        # a constructor's tables are a site of their own in each context of its function, so what one context puts
        # in them doesn't reach what another reads; numbered above the constructors, in the order the solve meets
        # them, and given back as the constructor's own site once solved (_finish), as one body builds them all
        self.context_sites: dict[tuple[int, Context], int] = {}
        # how many sites are numbered from first_context_site: contexts' and their call sites' clones of them
        self.later_sites = 0
        # by such a site, its constructor's
        self.constructors: dict[int, int] = {}
        self.first_context_site = max([GLOBALS, *(op.source.expression for lowered in self.functions.values()
                                                  for block in lowered.blocks for op in block.operations
                                                  if isinstance(op, (ir.Allocate, ir.Call)))]) + 1
        # by cocreate in the cart, the coroutines its contexts made of their own
        self.coroutine_sites: dict[tuple[int, ir.Value], set[int]] = {}
        # by function and value, each context's node of it; and a node joining them, made once something watches what
        # the value holds in any of the function's contexts as the solve runs
        self.value_contexts: dict[tuple[int, ir.Value], list[tuple[Context, NodeId]]] = {}
        self.value_joins: dict[tuple[int, ir.Value], NodeId] = {}
        # (FunctionInfo.index, Value) of the values that are several values at once
        self.bundles: set[tuple[Context, ir.Value]] = set()
        # (context, result) of the generic for steps, and by function and result their starts
        self.steps: set[tuple[Context, ir.Value]] = set()
        # the node of each key and value a generic for's step picks, by the step and which of them it is: a write of
        # the one with the other, picked by the same step, copies an entry of the walked table (copy_entries)
        self.entry_picks: dict[NodeId, _EntryPick] = {}
        self.step_ops: dict[int, dict[ir.Value, ir.IterationStep[ir.Solved]]] = {}
        self.starts: dict[tuple[int, ir.Value], ir.IterationStart[ir.Solved]] = {
            (index, op.result): op for index, lowered in functions.items() for block in lowered.blocks
            for op in block.operations if isinstance(op, ir.IterationStart)}
        # by function and result, the calls a generic for's values or foreach's loop come from, whose loops are those of
        # how the call is made (start_iteration)
        self.loop_calls = frozenset((index, op.call) for (index, _), op in self.starts.items() if op.call is not None)
        # by function and result, the calls made where the IR has them, which a generic for's start looks up
        self.made: dict[int, dict[ir.Value, ir.Call[ir.Solved]]] = {}
        self.block_definitions: dict[tuple[Context, int], ir.Block[ir.Solved]] = {}
        self.block_bindings: dict[tuple[Context, int], dict] = {}
        self.exit_bindings: dict[tuple[int, int], dict] = {}
        self.load_bindings: dict[tuple[Context, ir.Value], tuple] = {}
        # the reads of a constant name by context and result, which a call of what they read with their owner first
        # makes a method call
        self.field_loads: dict[tuple[Context, ir.Value], FieldLoad] = {}
        self.points: set[tuple[Context, int, int]] = set()
        # what the effects found after the solve (effect_flow) follow calls over: the calls and operators passing
        # their own callees arguments, and each context such a call entered, by the call
        self.own_calls: dict[tuple[Context, ir.Value], _OwnCall] = {}
        self.links: list[tuple[Context, ir.Value, object]] = []
        self.counts: dict[tuple, ResultCount] = {}
        self.count_watchers: dict[tuple, list] = {}
        self.count_pending: deque[_CountReaction] = deque()
        # what a call that can still go megamorphic reaches waits for the solve to have nothing else to do: the
        # values a call reaches come in over many steps, and a call merged only after calling some of them on its own
        # would keep their contexts beside the merged one, each with its tables and accesses, though the merged call
        # gives its result all theirs give
        # by the rank of the operation they are of (apart_rank), with the ranks waiting as a heap
        self.apart: dict[tuple[int, str, int, int], list[_CallsApart]] = {}
        self.apart_ranks: list[tuple[int, str, int, int]] = []
        # by name, the tables method calls of it can be made on and the callees they are made with (method_call)
        self.method_names: defaultdict[bytes, _MethodHolders] = defaultdict(_MethodHolders)
        schedule = _schedule(order, self.pending, self.reactions, self.count_pending)
        self.next_pending, self.next_reaction, self.next_count = schedule.pending, schedule.reaction, schedule.count
        self.relevance = relevance(functions)
        # by context keyed by facts, the calls that entered it
        self.context_calls: dict[Context, list[_KeyedCall]] = defaultdict(list)
        # by table a factory's context keyed by facts made, that context: such a table goes back to each call site
        # as a clone of its own (relabel), until it can be reached by another route (escape)
        self.made_sites: dict[int, Context] = {}
        # the bits of the tables made there that can't be reached by another route yet
        self.guarded = 0
        # by site and call site, its clone there; by clone, its site; by site, its clones; the sites reached by
        # another route, whose clones are one with them
        self.clones: dict[tuple[int, tuple[object, ...]], int] = {}
        self.clone_parent: dict[int, int] = {}
        self.site_clones: dict[int, list[int]] = {}
        self.escaped: set[int] = set()
        # by clone, what the factory's context hands back to the call site it is that of
        self.clone_relabels: dict[int, _Relabelled] = {}
        # by clone, the keys of its nodes, which an escaped site's are made one with
        self.clone_keys: dict[int, list[tuple[ClonedNode, NodeId]]] = defaultdict(list)
        self.relabels: dict[tuple[Context, tuple[object, ...]], _Relabelled] = {}
        # by node, whether a table it gains can be reached through it after the call that made the table returns
        self.lasting: dict[NodeId, bool] = {}
        # the variables closures capture, which outlast the call that writes them
        self.captured_vars: set[int] = set()
        # by syntactic call site, callee and entry, the call every context of the caller makes there
        self.site_calls: dict[tuple[object, ...], _KeyedCall] = {}
        # by bundle, the calls whose keys grew since the solve last rested (enter_at_rest)
        self.growing: dict[tuple[object, ...], _KeyedCall] = {}
        # contexts keyed by facts: by function, entry and key, and the key, the admission and the argument nodes
        # feeding each position of each
        self.keyed_contexts: dict[tuple[object, ...], Context] = {}
        self.context_facts: dict[Context, Key] = {}
        self.context_admitted: dict[Context, dict[int, _Admitted]] = {}
        self.context_sources: dict[Context, list[tuple[int, NodeId]]] = {}
        # the nodes of each fact-keyed context, and those no call is keyed by any more: a context's nodes are
        # found by their keys (NodeKey.owner)
        self.context_nodes: dict[Context, list[NodeId]] = defaultdict(list)
        self.metatable_nodes: list[NodeId] = []
        self.retired: set[Context] = set()
        # the representatives of merged cycles, which can hold the nodes of live contexts too
        self.merged_heads: set[NodeId] = set()
        self.watchers_in_order = schedule.watchers
        self.operation_points: dict[tuple, tuple] = {}
        # a global's node after operations that can write it: the node before them, and what each wrote
        self.global_previous: dict[NodeId, tuple[NodeId, list[NodeId], GlobalRef]] = {}
        # those nodes nothing has read yet, which the next such operation in the same block can add to
        self.unread_globals: set[NodeId] = set()
        self.layouts: dict[int, tuple[dict, dict, dict]] = {}
        # by lowered function, the loops whose runs can be solved apart by header block and by loop
        # (unrolling.loop_shapes), and the block each loop starts in
        self.shapes: dict[int, tuple[dict[int, LoopShape], dict[int, LoopShape], dict[int, int]]] = {}
        # by lowered function, the variables and cells its blocks carry from one to the next
        self.function_bindings: dict[int, frozenset] = {}
        # by context, the frames of it that follow runs of its loops apart (enter_loop), which retire with it
        self.context_frames: dict[Context, list[Context]] = defaultdict(list)
        # by frame, loop and index, the frame of that run of the loop entered in the frame (loop_frame); by frame
        # and loop, how many runs of the loop entered in the frame are solved apart, past which the rest are one
        # (enter_loop); and by frame, those of each loop around it, multiplied
        self.frames: dict[tuple[Context, int, int], Context] = {}
        self.loop_runs: dict[tuple[Context, int], int] = {}
        self.frame_weights: dict[Context, int] = {}
        # by context and value, a node of what the value holds in the context and each of its frames
        self.root_joins: dict[tuple[Context, ir.Value], NodeId] = {}
        # by context and value, the nodes of what the value holds in each frame of the context
        self.frame_values: dict[tuple[Context, ir.Value], list[NodeId]] = {}
        # by lowered function, what each arm of its branches leaves the locals other branches on the tested value
        # decided (correlation.py)
        self.correlations: dict[int, dict[Arm, Narrowed]] = {}
        # by site, the calls of its tables, kept until a __call of them can be called: one watcher of the site's
        # handlers waits for all of them, as a call can reach most of a cart's tables and most never get a __call
        self.table_calls: dict[int, list[_TableCall]] = {}
        self.callable_sites: set[int] = set()
        self.chain_followers: dict[tuple[int, bytes], _ChainFollowers] = {}
        # by site and metamethod name, what waits for the site's metatables to hold something under it (when_handled),
        # or None once they can
        self.handled_waiting: dict[tuple[int, bytes], Optional[list[_Waiting]]] = {}
        # the writes into every escaped table under a constant string key, by key and mode (escaped_stored), and the
        # escaped tables whose chain of __newindex tables merged, which each of them writes as it would one table
        self.escaped_stores: list[tuple[Str, ir.IndexMode, NodeId]] = []
        self.escaped_merged_writes: list[int] = []
        self.escaped_reads = _EscapedReads(self)
        # by access writing number keys, the value it writes (stored)
        self.number_writes: dict[tuple, NodeId] = {}
        # (FunctionInfo.index, the call's result) -> what the call reached, in any context
        self.callees: dict[tuple[int, ir.Value], Reached] = defaultdict(Reached)
        # (FunctionInfo.index, operation_key) -> the metamethods an operator or index ran, in any context
        self.handled: dict[tuple[int, ir.Value | int], Reached] = defaultdict(Reached)
        self.site_batches: dict[frozenset[int], frozenset[int]] = {}
        self.global_names: dict[str, Str] = {}
        # what the merged call reaches, which every merged operation's Reached shares
        self.merged_reach: set[AbstractValue] = set()
        # the reads of globals taken to be initialized, which gain nil if the start order finds they aren't
        self.start_reads: dict[str, list[NodeId]] = defaultdict(list)
        # the tables, keys and results of the __index calls of accesses, which the lookups of the tables' fields take
        # in once solved: as nothing in the solve reads a lookup, an edge for each key an access can read from each of
        # its tables would only cost their product while solving
        self.index_summaries: list[tuple[NodeId, NodeId, NodeId]] = []
        # by function, its context of the merged call, which every call entering it shares
        self.merged_contexts: dict[int, Context] = {}
        # by function, the operations the solve ran in any of its contexts by id, and the edges they took
        self.ran: dict[int, dict[int, ir.Operation[ir.Solved]]] = {}
        self.taken: dict[int, set[tuple[int, int]]] = {}
        # by function, the calls that can call a table: its __call gets the table first, so what such a call passes
        # is one parameter further along in the handler's code than in the call
        self.calls_of_tables: dict[int, set[ir.Value]] = {}
        # what code can find missing of each site's tables (absence.py): the cart's globals until it assigns them
        self.absence = Absence(self, functions)
        self.absence.made_with(GLOBALS, ())
        self.effect_graph = EffectGraph(
            self, GLOBALS, lambda value: self.constructors.get(value.site, value.site) if isinstance(value, Table) else None,
            write_key, lambda value: bool(kind(value) & NUM),
            lambda value: value.name if isinstance(value, Native) else None,
            lambda value: value.function if isinstance(value, Fn) else None)
        self.field_forwarding = FieldForwarding(self, forwarding)
        # whether the forwards were checked with nothing run since
        self.forwards_checked = False

    def release(self) -> None:
        # the reactions close over the solver and its parts, and are held by them: emptied once the facts are taken
        # out, they hold nothing that holds them
        self.absence.release()
        self.effect_graph.release()
        self.field_forwarding.release()
        vars(self).clear()

    # ---- the graph ----

    def new_node(self, key: NodeKey) -> NodeId:
        index = NodeId(len(self.keys))
        self.keys.append(key)
        self.sets.append(0)
        self.representative.append(index)
        self.delta.append(0)
        self.edges.append(None)
        self.watchers.append(None)
        return index

    def notices(self, kind: type[NodeKey]) -> bool:
        return kind.owner is not NodeKey.owner or issubclass(kind, ClonedNode)

    def node_made(self, key: NodeKey, node: NodeId) -> None:
        owner = key.owner()
        if owner is not None:
            self.context_nodes[owner].append(node)
        if type(key) is Strings and key.site == ESCAPED_INTO.site:
            self.top_root = node
        if isinstance(key, ClonedNode) and (key.site in self.clone_parent or key.site in self.site_clones):
            self.link_clone(key, node)

    def bits(self, values: Iterable[AbstractValue]) -> int:
        result = 0
        for value in values:
            index = self.index.get(value)
            if index is None:
                index = self.index[value] = len(self.values)
                self.values.append(value)
                if type(value) is Num:
                    self.num_bits |= 1 << index
                elif type(value) is Table:
                    self.table_bits |= 1 << index
                elif value is Primitive.NIL:
                    self.nil_bit = 1 << index
                lattice = _lattice_kind(value)
                if lattice:
                    self.lattice_bits[lattice] = self.lattice_bits.get(lattice, 0) | 1 << index
                    self.lattice_masks.clear()
                escaping = STR if value is Primitive.STRING else _ESCAPING.get(type(value))
                if escaping is not None:
                    self.kind_bits[escaping] |= 1 << index
                    self.top_masks.clear()
            result |= 1 << index
        return result

    def raise_tops(self, new: int) -> int:
        """The bits of the kinds the root gains its first escaped values of in new (Escaped)."""
        raised = 0
        for escaping in ESCAPING_KINDS:
            if escaping in self.top_bit or not new & self.kind_bits[escaping]:
                continue
            index = ESCAPING_KINDS.index(escaping)
            self.top_bit[escaping] = 1 << index
            if escaping == TAB:
                self.escaped_tables_bit = 1 << index
            self.top_bits |= 1 << index
            self.top_masks.clear()
            raised |= 1 << index
        return raised

    def lattice_mask(self, kinds: int) -> int:
        """The bits of the values met so far of the lattice kinds kinds holds."""
        mask = self.lattice_masks.get(kinds)
        if mask is None:
            mask = 0
            for lattice, bits in self.lattice_bits.items():
                if kinds & lattice:
                    mask |= bits
            self.lattice_masks[kinds] = mask
        return mask

    def kinds_mask(self, tops: int) -> int:
        """The bits of the values met so far of the kinds whose escaped values tops holds."""
        mask = self.top_masks.get(tops)
        if mask is None:
            mask = 0
            for escaping, bit in self.top_bit.items():
                if tops & bit:
                    mask |= self.kind_bits[escaping]
            self.top_masks[tops] = mask
        return mask

    def escaped_values(self, tops: int) -> int:
        """The escaped values of the kinds whose bits tops holds, as the root has them now."""
        found = self.escaped_cache.get(tops)
        if found is None:
            assert self.top_root is not None
            found = self.escaped_cache[tops] = self.sets[self.top_root] & self.kinds_mask(tops)
        return found

    def full(self, bits: int) -> int:
        """bits with the escaped values in place of the bits standing for them."""
        tops = bits & self.top_bits
        if not tops:
            return bits
        return bits & ~self.top_bits | self.escaped_values(tops)

    def decode(self, bits: int) -> frozenset:
        assert not bits & self.top_bits, "decoding the bit of escaped values rather than the values"
        # the same large sets are decoded over and over, for each watcher a node with many values gains
        if bits.bit_count() >= DECODE_CACHED:
            found = self.decoded.get(bits)
            if found is None:
                if len(self.decoded) >= DECODE_CACHE:
                    self.decoded.clear()
                found = self.decoded[bits] = self.decode_bits(bits)
            return found
        return self.decode_bits(bits)

    def decode_bits(self, bits: int) -> frozenset:
        found = []
        while bits:
            low = bits & -bits
            found.append(self.values[low.bit_length() - 1])
            bits ^= low
        return frozenset(found)

    def find(self, node: NodeId) -> NodeId:
        representative = self.representative
        while (parent := representative[node]) != node:
            representative[node] = node = representative[parent]
        return node

    def bits_held(self, node: NodeId) -> int:
        if self.representative[node] != node:
            node = self.find(node)
        bits = self.sets[node]
        return self.full(bits) if bits & self.top_bits else bits

    def held(self, node: NodeId) -> frozenset:
        if self.representative[node] != node:
            node = self.find(node)
        bits = self.sets[node]
        return self.decode(self.full(bits) if bits & self.top_bits else bits)

    def add(self, node: NodeId, values: Iterable[AbstractValue]):
        self.add_bits(node, self.bits(values))

    def add_bits(self, node: NodeId, bits: int):
        if self.representative[node] != node:
            node = self.find(node)
        new = bits & ~self.sets[node]
        if new & (self.num_bits | self.number_bit):
            new = self.numbered(node, new)
        if new and (node == self.top_root or self.sets[node] & self.top_bits or new & self.top_bits):
            new = self.past_escaped(node, new)
            if not new:
                # escaped values passed to a node holding their bit are work all the same, which the search for
                # cycles is paced by: a cycle they go around is merged as soon as it would be were they passed on
                self.propagated += 1
                return
        if new:
            if new & self.guarded:
                self.guard(node, new & self.guarded)
            self.propagated += 1
            self.sets[node] |= new
            if not self.delta[node]:
                self.pending.append(node)
            self.delta[node] |= new

    def past_escaped(self, node: NodeId, new: int) -> int:
        """What of new a representative node gains, values escaping: the root takes the bit of a kind with its first
        escaped value of it, and a node holding the bit of a kind doesn't take its escaped values one by one."""
        if node == self.top_root:
            self.escaped_cache.clear()
            return new | self.raise_tops(new)
        held = self.sets[node]
        # each with the bits of escaped values rather than with what node holds: a node can hold very many values
        held_tops = held & self.top_bits
        raised = new & self.top_bits & ~held_tops
        tops = held_tops | raised
        if not tops:
            return new
        if raised:
            # the escaped values it had of those kinds are the bit's now: edges made from it later pass the bit alone,
            # and what it hasn't passed on yet goes on as the bit, its watchers told them by the root
            implied = self.escaped_values(raised)
            self.sets[node] = held ^ (held & implied)
            self.delta[node] ^= self.delta[node] & implied
        escaped = self.escaped_cache.get(tops)
        return new ^ (new & (self.escaped_values(tops) if escaped is None else escaped))

    def pooled(self, node: NodeId, bits: int) -> int:
        """bits, of what node, a representative other than the root holding the bits of some kinds' escaped values,
        holds, without the values of those kinds that escaped since node took them, which node drops for good."""
        # a value reaching a node before it reaches the root is held by itself until then, and told as itself to
        # what watches the node, which builds its own work for it beside what it builds for the bit: from the moment
        # the value escapes the bit stands for it, and what the bit is told of the root's values tells it
        escaped = self.escaped_values(self.sets[node] & self.top_bits)
        held = self.sets[node]
        stale = held & escaped
        if stale:
            self.sets[node] = held ^ stale
        return bits ^ (bits & escaped)

    def numbered(self, node: NodeId, new: int) -> int:
        """What of new a representative node gains, numbers met: a node holding one number holds Num, one holding two
        or Num and Primitive.NUMBER holds Primitive.NUMBER, and passes that on in place of the Num it held. What took
        the Num took a value the number covers, so every set only grows in the lattice."""
        held = self.sets[node]
        numbers = (held | new) & (self.num_bits | self.number_bit)
        if not numbers & (numbers - 1):
            return new
        if held & self.number_bit:
            return new & ~self.num_bits
        self.sets[node] = held & ~self.num_bits
        self.delta[node] &= ~self.num_bits
        return new & ~self.num_bits | self.number_bit

    def joined(self, held: int, other: int) -> int:
        """Two sets of values joined as one node holding both would hold them: two numbers are any number."""
        both = held | other
        numbers = both & (self.num_bits | self.number_bit)
        if numbers & (numbers - 1):
            return both & ~self.num_bits | self.number_bit
        return both

    def met(self, bits: int, other: NodeId) -> int:
        """What of bits, none of them the bit of escaped values, other holds too: a number other holds as
        Primitive.NUMBER, as it can be any, and so a string as Primitive.STRING; and the numbers or strings other holds
        where bits holds Primitive.NUMBER or Primitive.STRING."""
        held = self.bits_held(other)
        met = bits & held
        for primitive, kind in ((Primitive.NUMBER, NUM), (Primitive.STRING, STR)):
            index = self.index.get(primitive)
            if index is None:
                continue
            any_bit = 1 << index
            if held & any_bit:
                met |= bits & self.lattice_mask(kind)
            if bits & any_bit:
                met |= held & self.lattice_mask(kind)
        return met

    def edge_meet(self, source: NodeId, other: NodeId, target: NodeId) -> None:
        """target gets what source and other both hold, as the lattice has it (_Meet)."""
        self.watch(source, _Meet(target, other))
        self.watch(other, _Meet(target, source))

    def edge_without(self, source: NodeId, target: NodeId, excluded: frozenset):
        if self.once(("without", source, target)):
            self.watch(source, _Without(target, self.bits(excluded)))

    def edge(self, source: NodeId, target: NodeId):
        representative = self.representative
        if representative[source] != source:
            source = self.find(source)
        if representative[target] != target:
            target = self.find(target)
        if source == target:
            return
        targets = self.edges[source]
        if targets is None:
            self.edges[source] = target
        elif isinstance(targets, int):
            if targets == target:
                return
            self.edges[source] = {targets, target}
        elif target in targets:
            return
        else:
            targets.add(target)
        self.add_bits(target, self.sets[source])

    def edge_within(self, source: NodeId, other: NodeId, target: NodeId) -> None:
        """target gets what source and other both hold."""
        self.watch(source, _Within(target, other))
        self.watch(other, _Within(target, source))

    def watch(self, node: NodeId, react: _Watcher) -> None:
        """Calls react with what node holds now, and again with every value it gains."""
        if self.representative[node] != node:
            node = self.find(node)
        watchers = self.watchers[node]
        if watchers is None:
            self.watchers[node] = [react]
        else:
            watchers.append(react)
        # through the worklist rather than now: reactions add watchers of their own, and long chains of them would
        # otherwise nest as deep as the cart's longest path of values
        bits = self.sets[node]
        if not bits:
            return
        if node == self.top_root:
            # the root holds each escaped value itself, and an edge from it passes their bits on as from any other
            # node: what it reaches through edges leaving out some values would hold each of them otherwise, or the
            # bits, depending on whether it was linked to the root or to a node that merged with the root later
            self.pass_tops(react, bits & self.top_bits)
            bits &= ~self.top_bits
        if bits & self.top_bits:
            bits = self.past_tops(react, self.pooled(node, bits), node)
        if bits:
            self.reactions.append((react, bits))

    def queue_reaction(self, react: _Watcher, bits: int, node: NodeId) -> None:
        """Tells react through the worklist bits node gained, the escaped values in place of their bits."""
        if bits & self.top_bits:
            bits = self.past_tops(react, bits, node)
        if bits:
            self.reactions.append((react, bits))

    def admit(self, admitted: _Admitted, bits: int) -> int:
        if admitted.retired:
            return 0
        if admitted.values is None:
            return bits
        unknown = bits & ~admitted.known
        if unknown:
            admitted.known |= unknown
            while unknown:
                low = unknown & -unknown
                if self.key_value(self.values[low.bit_length() - 1]) in admitted.values:
                    admitted.passed |= low
                unknown ^= low
        return bits & admitted.passed

    def relabel(self, relabelled: _Relabelled, bits: int) -> int:
        unknown = bits & ~relabelled.known
        if unknown:
            relabelled.known |= unknown
            while unknown:
                low = unknown & -unknown
                value = self.values[low.bit_length() - 1]
                if isinstance(value, Table) and self.made_sites.get(value.site) is relabelled.context:
                    clone = self.clone(value.site, relabelled.site)
                    self.clone_relabels[clone] = relabelled
                    relabelled.clones[low] = self.bits((Table(clone),))
                else:
                    relabelled.plain |= low
                unknown ^= low
        found = bits & relabelled.plain
        made = bits & ~relabelled.plain
        while made:
            low = made & -made
            found |= relabelled.clones[low]
            made ^= low
        return found

    def clone(self, site: int, call: tuple[object, ...]) -> int:
        """A call site's clone of a table a factory's context made: it holds what the table holds and what the call
        site's own code writes to it after the call, which the factory's other call sites don't see. Its nodes are
        made as it is read or written (link_clone)."""
        found = self.clones.get((site, call))
        if found is not None:
            return found
        constructor = self.constructors[site]
        found = self.clones[site, call] = self.first_context_site + self.later_sites
        self.later_sites += 1
        self.constructors[found] = constructor
        self.clone_parent[found] = site
        self.site_clones.setdefault(site, []).append(found)
        self.fact_sites[found] = self.fact_sites[site]
        for sites in (self.single_sites, self.dense_sites, self.keyed_sites):
            if site in sites:
                sites.add(found)
        return found

    def link_clone(self, key: ClonedNode, node: NodeId) -> None:
        """A clone's node holds its site's, with the tables the factory's context made as that call site's clones of
        them, and once the site escaped, the site's holds the clone's too."""
        site = key.site
        parent = self.clone_parent.get(site)
        if parent is not None:
            self.clone_keys[site].append((key, node))
            if parent in self.escaped:
                parent_node = self.site_node(key.at(parent))
                self.watch(parent_node, _Relabel(node, self.clone_relabels[site]))
                self.edge(node, parent_node)
            else:
                found = self.site_found(key.at(parent))
                if found is not None:
                    self.watch(found, _Relabel(node, self.clone_relabels[site]))
        for clone in self.site_clones.get(site, ()):
            clone_node = self.site_found(key.at(clone))
            if clone_node is None:
                continue
            self.watch(node, _Relabel(clone_node, self.clone_relabels[clone]))
            if site in self.escaped:
                self.edge(clone_node, node)

    def site_node(self, key: ClonedNode) -> NodeId:
        """A site's node of key's family, made as the solve makes it: a field's makes the site's keys hold its name,
        and a position's takes what the site's writes at any key put there."""
        nodes = self.nodes
        match key:
            case Field(site, name):
                return self.field(site, name)
            case AtPosition(site, position):
                return self.position(site, position)
            case Unpositioned(site):
                return self.unpositioned(site)
            case Beyond(site):
                return self.beyond(site)
            case Fields(site):
                return nodes.fields[site]
            case Elem(site):
                return nodes.elem[site]
            case Strings(site):
                return nodes.strings[site]
            case Others(site):
                return nodes.others[site]
            case Keys(site):
                return nodes.keys[site]
            case Meta(site):
                return nodes.meta[site]
            case Resized(site):
                return nodes.resized[site]
            case Lengths(site):
                return nodes.lengths[site]
            case Scattered(site):
                return nodes.scattered[site]
        raise AssertionError(key)

    def site_found(self, key: ClonedNode) -> Optional[NodeId]:
        """A site's node of key's family, if made."""
        nodes = self.nodes
        match key:
            case Field(site, name):
                return nodes.field.get((site, name))
            case AtPosition(site, position):
                return nodes.at_position.get((site, position))
            case Unpositioned(site):
                return nodes.unpositioned.get(site)
            case Beyond(site):
                return nodes.beyond.get(site)
            case Fields(site):
                return nodes.fields.get(site)
            case Elem(site):
                return nodes.elem.get(site)
            case Strings(site):
                return nodes.strings.get(site)
            case Others(site):
                return nodes.others.get(site)
            case Keys(site):
                return nodes.keys.get(site)
            case Meta(site):
                return nodes.meta.get(site)
            case Resized(site):
                return nodes.resized.get(site)
            case Lengths(site):
                return nodes.lengths.get(site)
            case Scattered(site):
                return nodes.scattered.get(site)
        raise AssertionError(key)

    def lasts(self, node: NodeId) -> bool:
        """Whether a table the node gains can be reached through it once the call that made the table returned."""
        found = self.lasting.get(node)
        if found is not None:
            return found
        found = node_lasts(self.keys[node], self.captured_vars)
        self.lasting[node] = found
        return found

    def entering(self, node: NodeId) -> Optional[Context]:
        """The factory's context keyed by facts whose arguments the node is."""
        key = self.keys[node]
        if not isinstance(key, Position) or key.bundle[0] != "context args":
            return None
        context = key.bundle[1]
        return context if isinstance(context, Context) and context in self.context_facts else None

    def guard(self, node: NodeId, bits: int) -> None:
        if self.representative[node] != node:
            node = self.find(node)
        holder = self.holder(node)
        if holder is not None:
            self.hold(holder, bits)
            return
        if self.lasts(node):
            self.escape_bits(bits)
            return
        context = self.entering(node)
        if context is None:
            return
        while bits:
            low = bits & -bits
            value = self.values[low.bit_length() - 1]
            assert isinstance(value, Table)
            if self.made_sites[value.site] is context:
                self.escape(value.site)
            bits ^= low

    def holder(self, node: NodeId) -> Optional[int]:
        """The table a factory's context made, not escaped, whose own node this is: its call sites' clones of it hold
        their clones of what it holds (link_clone)."""
        if node in self.merged_heads:
            return None
        key = self.keys[node]
        if not isinstance(key, ClonedNode):
            return None
        site = key.site
        if site not in self.made_sites or site in self.escaped:
            return None
        return site

    def hold(self, holder: int, bits: int) -> None:
        """Tables a factory's context made, held by another the same context made: each call site's clone of the
        holder holds the call site's clones of them, and once the holder escaped, each clone's holds what the others
        do. One made elsewhere is reached by the route it came by."""
        context = self.made_sites[holder]
        while bits:
            low = bits & -bits
            value = self.values[low.bit_length() - 1]
            assert isinstance(value, Table)
            if self.made_sites[value.site] is not context:
                self.escape(value.site)
            bits ^= low

    def escape_bits(self, bits: int) -> None:
        while bits:
            low = bits & -bits
            value = self.values[low.bit_length() - 1]
            assert isinstance(value, Table)
            self.escape(value.site)
            bits ^= low

    def escape(self, site: int) -> None:
        """A table a factory made can be reached by another route than what the factory hands back: its call sites'
        clones of it are one with it from then on."""
        if site in self.escaped:
            return
        self.escaped.add(site)
        self.guarded &= ~self.bits((Table(site),))
        for clone in self.site_clones.get(site, ()):
            for key, node in list(self.clone_keys[clone]):
                # the site's node passes on to the clone's already, or does once made here (link_clone)
                self.edge(node, self.site_node(key.at(site)))

    def once(self, key) -> bool:
        if key in self.done:
            return False
        self.done.add(key)
        return True

    def run(self) -> None:
        # a forward the solve finds doesn't hold gives its read what reading the table finds, which can grow what
        # the solve finds of the rest. A check reads only what the solve found, so one after a check that changed
        # nothing, with nothing run since, would find the same
        if not self.run_to_rest() and self.forwards_checked:
            return
        while self.field_forwarding.check():
            self.run_to_rest()
        self.forwards_checked = True

    def run_to_rest(self) -> bool:
        """Runs what is pending until nothing is, and tells whether there was anything."""
        effects = self.effect_graph.graph
        ran = False
        while (self.pending or self.reactions or self.count_pending or self.top_pending or self.apart or self.at_rest
               or self.growing or self.absence.busy() or self.unrolls_at_rest or effects.busy()):
            ran = True
            if not (self.pending or self.reactions or self.count_pending):
                if self.top_pending:
                    self.tell_escaped()
                    continue
                # what code can find missing follows the paths and calls the solve found, and the nil it adds is
                # there before anything is decided from what reads give, as which context a call's key enters
                if self.absence.busy():
                    self.absence.run()
                    continue
                # the calls enter their contexts before anything else is decided: a decision that ranks what the
                # solve has, as which names a copy takes by name, would otherwise rank it before the calls of a
                # context bring it there
                if self.growing:
                    growing = list(self.growing.values())
                    self.growing = {}
                    self.enter_grown(growing)
                    continue
                if self.at_rest:
                    # every decision from the same sets, before any of them is acted on
                    decided = [decide() for decide in self.at_rest]
                    self.at_rest = []
                    for act in decided:
                        if act is not None:
                            act()
                    continue
                if self.apart:
                    self.make_apart()
                    continue
                if self.unrolls_at_rest:
                    deciding, self.unrolls_at_rest = self.unrolls_at_rest, []
                    for act in [decide() for decide in deciding]:
                        if act is not None:
                            act()
                    continue
                # last: what the effects pass on doesn't change what the solve holds, and passing it on once the rest
                # is at rest passes each item along each edge once
                effects.run()
                continue
            if self.count_pending:
                counted, count = self.next_count()
                counted(count)
                continue
            if self.reactions:
                react, values = self.next_reaction()
                if type(react) is _Bits:
                    react.react(values)
                else:
                    self.react(react, values)
                continue
            if self.propagated >= self.next_cycle_search:
                edges = self.collapse_cycles()
                self.next_cycle_search = self.propagated + CYCLE_SEARCH_WORK * edges
            node = self.next_pending()
            # a node merged since it was queued, or queued again after, has nothing left to pass on
            if self.representative[node] != node or not self.delta[node]:
                continue
            new, self.delta[node] = self.delta[node], 0
            targets = self.edges[node]
            if isinstance(targets, int):
                self.add_bits(targets, new)
            elif targets is not None:
                # add_bits for each, inline: when every table can be any other, a node can pass its values to most of
                # the cart's accesses
                sets, delta, representative, pending = self.sets, self.delta, self.representative, self.pending
                guarded = new & self.guarded
                numbers = self.num_bits | self.number_bit
                root, top_bits, escaped_cache = self.top_root, self.top_bits, self.escaped_cache
                gained = 0
                for target in targets:
                    if representative[target] != target:
                        target = self.find(target)
                    unseen = new & ~sets[target]
                    if unseen and top_bits:
                        # as past_escaped, with the bits of escaped values rather than all the target holds
                        tops = sets[target] & top_bits
                        if target == root or unseen & top_bits & ~tops:
                            self.add_bits(target, unseen)
                            continue
                        if tops:
                            escaped = escaped_cache.get(tops)
                            # what is cleared is taken out rather than all else kept: the complement of the
                            # escaped values is as wide as all of them
                            unseen ^= unseen & (self.escaped_values(tops) if escaped is None else escaped)
                            if not unseen:
                                # as add_bits, for the search for cycles
                                gained += 1
                                continue
                    if unseen & numbers:
                        unseen = self.numbered(target, unseen)
                    if unseen:
                        if unseen & guarded:
                            self.guard(target, unseen & guarded)
                        gained += 1
                        sets[target] |= unseen
                        if not delta[target]:
                            pending.append(target)
                        delta[target] |= unseen
                self.propagated += gained
            if node == self.top_root:
                self.top_pending |= new & ~self.top_bits
                watching = self.watchers[node]
                if new & self.top_bits and watching is not None:
                    for react in self.watchers_in_order(watching):
                        self.pass_tops(react, new & self.top_bits)
                new &= ~self.top_bits
            elif self.watchers[node] is None:
                continue
            elif self.sets[node] & self.top_bits:
                # what the edges were passed is the same pooled or not, as each target holds the bits node does
                new = self.pooled(node, new)
                if new & self.top_bits:
                    for react in self.watchers_in_order(self.watchers[node]):
                        told = self.past_tops(react, new, node)
                        if told:
                            self.react(react, told)
                    continue
            if new and self.watchers[node] is not None:
                values = None
                for react in self.watchers_in_order(self.watchers[node]):
                    if type(react) is _Without:
                        self.add_bits(react.target, new & ~react.excluded)
                        continue
                    if type(react) is _Kinds:
                        self.add_bits(react.target, new & self.lattice_mask(react.kinds))
                        continue
                    if type(react) is _Within:
                        self.add_bits(react.target, new & self.bits_held(react.other))
                        continue
                    if type(react) is _Meet:
                        self.add_bits(react.target, self.met(new, react.other))
                        continue
                    if type(react) is _Admit:
                        self.add_bits(react.target, self.admit(react.admitted, new))
                        continue
                    if type(react) is _Relabel:
                        self.add_bits(react.target, self.relabel(react.relabelled, new))
                        continue
                    if type(react) is _Bits or type(react) is _Tops:
                        react.react(new)
                        continue
                    if type(react) is _Sites:
                        self.tell_sites(react, new)
                        continue
                    if type(react) is _Nil:
                        if new & self.nil_bit:
                            react.react()
                        continue
                    if values is None:
                        values = self.decode(new)
                    react(values)
        return ran

    def react(self, react: _Watcher, bits: int) -> None:
        """Tells react bits its node gained, holding no bit of escaped values but the bit of escaped tables to a
        watcher of sites (past_tops), and every such bit to one told them as they are (_Tops)."""
        if type(react) is _Without:
            self.add_bits(react.target, bits & ~react.excluded)
        elif type(react) is _Kinds:
            self.add_bits(react.target, bits & self.lattice_mask(react.kinds))
        elif type(react) is _Within:
            self.add_bits(react.target, bits & self.bits_held(react.other))
        elif type(react) is _Meet:
            self.add_bits(react.target, self.met(bits, react.other))
        elif type(react) is _Admit:
            self.add_bits(react.target, self.admit(react.admitted, bits))
        elif type(react) is _Relabel:
            self.add_bits(react.target, self.relabel(react.relabelled, bits))
        elif type(react) is _Bits or type(react) is _Tops:
            react.react(bits)
        elif type(react) is _Sites:
            self.tell_sites(react, bits)
        elif type(react) is _Nil:
            if bits & self.nil_bit:
                react.react()
        else:
            react(self.decode(bits))

    def tell_sites(self, react: _Sites, bits: int) -> None:
        """Tells react the sites of the tables among bits, and the escaped tables if bits holds their bit."""
        sites = self.bits_table_sites(bits)
        if sites:
            react.react(sites)
        if bits & self.escaped_tables_bit:
            react.react(EscapedTables.ALL)

    def past_tops(self, react: _Watcher, bits: int, node: NodeId) -> int:
        """What to tell react of bits node gained, some of them the bits of escaped values of some kinds, node being
        other than the root. An edge leaving out values of none of those kinds passes the bits on as they are; any
        other watcher is told the kinds' escaped values the root has passed on so far, and from then on those the
        root gains while node keeps its watchers."""
        if type(react) is _Tops:
            return bits
        tops = bits & self.top_bits
        if type(react) is _Sites:
            # told the escaped tables as one batch, it isn't told each of them, nor any other escaped value
            return bits & ~self.top_bits | tops & self.escaped_tables_bit
        if type(react) is _Nil:
            return bits & ~self.top_bits
        tops &= ~self.pass_tops(react, tops)
        bits &= ~self.top_bits
        if tops:
            key = id(react)
            told = self.top_watchers.get(key, (react, 0, node))[1]
            if tops & ~told:
                if told:
                    del self.top_groups[told][key]
                self.top_groups.setdefault(told | tops, {})[key] = react
            self.top_watchers[key] = (react, told | tops, node)
            assert self.top_root is not None
            root = self.top_root
            bits |= self.sets[root] & ~self.delta[root] & ~self.top_pending & self.kinds_mask(tops & ~told)
        return bits

    def pass_tops(self, react: _Watcher, tops: int) -> int:
        """Passes on as they are the bits of escaped values among tops that react, an edge leaving out some values,
        lets all of their kind through, and tells which."""
        passing = 0
        if type(react) is _Without or type(react) is _Kinds:
            if isinstance(react, _Without):
                excluded = self.excluded_kinds.get(react.excluded)
                if excluded is None:
                    excluded = self.excluded_kinds[react.excluded] = kinds(self.decode(react.excluded))
            else:
                excluded = ~react.kinds
            for escaping, bit in self.top_bit.items():
                if tops & bit and not escaping & excluded:
                    passing |= bit
        elif type(react) is _Meet:
            # the escaped values of a kind both nodes hold as its bit are the bit's in what both hold
            other = react.other if self.representative[react.other] == react.other else self.find(react.other)
            passing = tops & self.sets[other]
        else:
            return 0
        if passing:
            self.add_bits(react.target, passing)
        return passing

    def unfollow(self, watcher: int) -> None:
        """The watcher of id watcher is told no more escaped values as the root gains them, as it has no use for them:
        by its id, as a watcher naming itself would hold itself in a cycle."""
        followed = self.top_watchers.pop(watcher, None)
        if followed is not None:
            del self.top_groups[followed[1]][watcher]

    def tell_escaped(self) -> None:
        """Tells the watchers of escaped values what the root gained since they were last told, those following the
        same kinds together."""
        new, self.top_pending = self.top_pending, 0
        groups = [(tops, list(reacts.values())) for tops, reacts in self.top_groups.items() if reacts]
        for tops, reacts in groups:
            escaped = new & self.kinds_mask(tops)
            if not escaped:
                continue
            # the watchers told the same values decode them once
            values: Optional[frozenset[AbstractValue]] = None
            for react in self.watchers_in_order(reacts):
                if type(react) in _ENCODED_WATCHERS:
                    self.react(react, escaped)
                    continue
                assert callable(react)
                if values is None:
                    values = self.decode(escaped)
                react(values)

    def collapse_cycles(self) -> int:
        """Merges each strongly connected component of the edges between representatives into one of its nodes
        (Tarjan's algorithm, iteratively, as a cart's cycles are longer than Python's stack is deep), and tells how
        many edges it went over."""
        edges, representative, find = self.edges, self.representative, self.find
        count = 0
        for node, targets in enumerate(edges):
            if targets is None:
                continue
            if isinstance(targets, int):
                target = find(targets)
                edges[node] = None if target == node else target
                count += 1
                continue
            targets = {find(target) for target in targets}
            targets.discard(NodeId(node))
            edges[node] = targets or None
            count += len(targets)
        order = [0] * len(edges)
        low = [0] * len(edges)
        on_stack = [False] * len(edges)
        stack: list[NodeId] = []
        counter = 0
        for root, root_targets in enumerate(edges):
            if order[root] or root_targets is None:
                continue
            counter += 1
            order[root] = low[root] = counter
            stack.append(NodeId(root))
            on_stack[root] = True
            work = [(root, iter((root_targets,) if isinstance(root_targets, int) else root_targets))]
            while work:
                node, successors = work[-1]
                for successor in successors:
                    if not order[successor]:
                        successor_targets = edges[successor]
                        # a node passing nothing on is on no cycle
                        if successor_targets is None:
                            continue
                        counter += 1
                        order[successor] = low[successor] = counter
                        stack.append(successor)
                        on_stack[successor] = True
                        work.append((successor, iter((successor_targets,) if isinstance(successor_targets, int)
                                                     else successor_targets)))
                        break
                    if on_stack[successor] and order[successor] < low[node]:
                        low[node] = order[successor]
                else:
                    work.pop()
                    if work and low[node] < low[work[-1][0]]:
                        low[work[-1][0]] = low[node]
                    if low[node] != order[node]:
                        continue
                    component = []
                    while True:
                        member = stack.pop()
                        on_stack[member] = False
                        component.append(member)
                        if member == node:
                            break
                    if len(component) > 1:
                        self.merge(component)
        return count

    def merge(self, component: list[NodeId]):
        """Makes the first of component, nodes that are their own representatives, the representative of all.
        What each has passed on so far, it passes on what the others hold besides, so every edge and watcher sees each
        value once as before."""
        head = component[0]
        members = set(component)
        merged = 0
        passed = []
        for node in component:
            merged |= self.sets[node]
            passed.append(self.sets[node] & ~self.delta[node])
        numbers = merged & (self.num_bits | self.number_bit)
        if numbers & (numbers - 1):
            merged = merged & ~self.num_bits | self.number_bit
        for node in component:
            self.representative[node] = head
        # the root merged with others is their head, which holds each escaped value and passes the bits on
        if self.top_root in members:
            delivered = passed[component.index(self.top_root)] & ~self.top_pending
            self.top_root = head
            merged |= self.raise_tops(merged)
            self.escaped_cache.clear()
            # the watchers of escaped values were told what the root had passed on: the rest comes from the others
            self.top_pending = merged & ~delivered & ~self.top_bits
        elif merged & self.top_bits:
            # the escaped values one of them held by themselves are the bit's in what they hold together (pooled)
            merged ^= merged & self.escaped_values(merged & self.top_bits)
        # what a watcher of the root is told holds no bit of escaped values, the root holding each of them itself
        told = ~self.top_bits if head == self.top_root else -1
        # the head keeps its own edges and watchers: joining a node to one that passes its values to many (join)
        # costs what the node has, rather than going over all the head's
        found = self.edges[head]
        targets: set[NodeId] = set() if found is None else {found} if isinstance(found, int) else found
        targets.difference_update(members)
        watchers: list[Callable] = self.watchers[head] or []
        self.sets[head] = merged
        self.delta[head] = 0
        missed = merged & ~passed[0]
        if missed:
            for target in tuple(targets):
                self.add_bits(target, missed)
            for react in watchers:
                self.tell_merged(react, missed, told, head)
        for node, before in zip(component[1:], passed[1:]):
            missed = merged & ~before
            for target in _targets(self.edges[node], self.find):
                if target == head:
                    continue
                targets.add(target)
                if missed:
                    self.add_bits(target, missed)
            for react in self.watchers[node] or ():
                watchers.append(react)
                self.tell_merged(react, missed, told, head)
            self.delta[node] = 0
            self.sets[node] = 0
            self.edges[node] = None
            self.watchers[node] = None
        self.merged_heads.add(head)
        lasting = any(self.lasts(node) or self.entering(node) is not None for node in component)
        self.lasting[head] = lasting
        if lasting and merged & self.guarded:
            self.escape_bits(merged & self.guarded)
        self.edges[head] = targets or None
        self.watchers[head] = watchers or None

    def tell_merged(self, react: _Watcher, missed: int, told: int, head: NodeId) -> None:
        """Tells react, a watcher of a node merged into head, what head holds that its node didn't, told being what
        of it a watcher of head is told: the bits of escaped values are passed on by an edge from the root as they
        are (watch)."""
        if head == self.top_root and missed & self.top_bits:
            self.pass_tops(react, missed & self.top_bits)
        if missed & told:
            self.queue_reaction(react, missed & told, head)

    def add_count(self, key: tuple, count: ResultCount):
        previous = self.counts.get(key)
        found = count if previous is None else previous.join(count)
        if previous == found:
            return
        self.counts[key] = found
        for react in tuple(self.count_watchers.get(key, ())):
            self.count_pending.append((react, found))

    def watch_count(self, key: tuple, react):
        self.count_watchers.setdefault(key, []).append(react)
        if key in self.counts:
            self.count_pending.append((react, self.counts[key]))

    def spread_count(self, function: Context, args: ir.Arguments, target: tuple):
        if args.tail is not None and function.unrolled:
            function = self.value_frame(function, args.tail)
        if args.tail is None:
            self.add_count(target, ResultCount(len(args.prefix)))
        elif (function, args.tail) in self.bundles:
            self.watch_count(("b", function, args.tail),
                             lambda count: self.add_count(target, count.with_prefix(len(args.prefix))))
        else:
            self.add_count(target, ResultCount(len(args.prefix) + 1))

    def constant_node(self, values: frozenset) -> NodeId:
        node = self.nodes.const[values]
        self.add(node, values)
        return node

    # ---- what holds values ----

    def v(self, function: "int | Context", value: ir.Value) -> NodeId:
        node = self.nodes.v.get((function, value))
        if node is not None:
            return node
        assert isinstance(function, Context), "a function's own node of a value is a join of its contexts'"
        if function.unrolled:
            # a value the code before the loop made is the frame's around it
            made = self.value_frame(function, value)
            if made != function:
                return self.v(made, value)
        node = self.nodes.v[function, value]
        joined = (function.function, value)
        self.value_contexts.setdefault(joined, []).append((function, node))
        join = self.value_joins.get(joined)
        if join is not None:
            self.edge(node, join)
        if function.unrolled:
            rooted = (function.root, value)
            self.frame_values.setdefault(rooted, []).append(node)
            root_join = self.root_joins.get(rooted)
            if root_join is not None:
                self.edge(node, root_join)
        return node

    def root_value(self, context: Context, value: ir.Value) -> NodeId:
        """A node of what the value holds in the context and in each of its frames."""
        context = context.root
        join = self.root_joins.get((context, value))
        if join is not None:
            return join
        join = self.root_joins[context, value] = self.nodes.root_value[context, value]
        self.edge(self.v(context, value), join)
        for node in self.frame_values.get((context, value), ()):
            self.edge(node, join)
        return join

    def function_value(self, function: int, value: ir.Value) -> NodeId:
        """A node of what the value holds in any of the function's contexts, for what watches it as the solve runs."""
        joined = (function, value)
        join = self.value_joins.get(joined)
        if join is not None:
            return join
        join = self.value_joins[joined] = self.nodes.v[function, value]
        for context, node in self.value_contexts.get(joined, ()):
            if context not in self.retired:
                self.edge(node, join)
        return join

    def function_bits(self, function: int, value: ir.Value) -> int:
        """What the value holds in any of the function's contexts, as the solve has it now."""
        bits = 0
        for context, node in self.value_contexts.get((function, value), ()):
            if context not in self.retired:
                bits |= self.bits_held(node)
        return bits

    def var(self, var: Var) -> NodeId:
        if var.captured:
            self.captured_vars.add(id(var))
        return self.nodes.variable[id(var)]

    def pos(self, bundle: tuple, position: int) -> NodeId:
        return self.nodes.position[bundle, min(position, REST)]

    def bundle_of(self, node: NodeId) -> BundleKey:
        """The bundle whose position node is."""
        key = self.keys[node]
        assert isinstance(key, Position)
        return key.bundle

    def positions(self, bundle: tuple) -> list[NodeId]:
        return [self.pos(bundle, j) for j in range(REST + 1)]

    def field(self, site: int, name: bytes) -> NodeId:
        node = self.nodes.field.get((site, name))
        if node is None:
            node = self.nodes.field[site, name]
            self.edge(node, self.nodes.fields[site])
            self.escaped_reads.field_made(site, name, node)
        return node

    def written_field(self, site: int, name: bytes) -> NodeId:
        """The field a write puts values under, which makes its name one of the table's keys."""
        # a name only read is no key of the table: pairs never gives it, and a read of it finds nil
        self.add(self.nodes.keys[site], {Str(name)})
        return self.field(site, name)

    def elements(self, site: int) -> NodeId:
        """Every element a table can hold, at whichever key."""
        return self.nodes.elem[site]

    def unpositioned(self, site: int) -> NodeId:
        """What writes at number keys not known to be one position put in a table: every position can hold it."""
        node = self.nodes.unpositioned.get(site)
        if node is None:
            node = self.nodes.unpositioned[site]
            self.edge(node, self.elements(site))
        return node

    def beyond(self, site: int) -> NodeId:
        """What a table can hold past the positions told apart: what writes at keys not known put there, and the
        elements a folded table has there."""
        node = self.nodes.beyond.get(site)
        if node is None:
            node = self.nodes.beyond[site]
            self.edge(node, self.elements(site))
            self.edge(self.unpositioned(site), node)
        return node

    def position(self, site: int, position: int) -> NodeId:
        """What a table can hold at a position."""
        node = self.nodes.at_position.get((site, position))
        if node is None:
            node = self.nodes.at_position[site, position]
            self.edge(node, self.elements(site))
            self.edge(self.unpositioned(site), node)
        return node

    def stored_elements(self, site: int, where: Optional[Positions]) -> NodeId:
        """Where writes at the positions where, or at any key when None, put elements in a table."""
        if where is None:
            return self.unpositioned(site)
        if len(where.keys) == 1:
            return self.position(site, where.keys[0])
        node = self.nodes.positions_stored.get((site, where))
        if node is None:
            node = self.nodes.positions_stored[site, where]
            for position in where.keys:
                self.edge(node, self.position(site, position))
        return node

    def elements_moved(self, site: int) -> None:
        """A builtin moving a table's elements between positions, as del does: any position can hold any of them."""
        if self.once(("elements moved", site)):
            self.edge(self.elements(site), self.unpositioned(site))

    def strings(self, site: int) -> NodeId:
        """What writes with a key that is a string, but not a constant one, put in a table."""
        return self.nodes.strings[site]

    def others(self, site: int) -> NodeId:
        """What writes with a key that is neither a number nor a string put in a table."""
        return self.nodes.others[site]

    def entries(self, site: int) -> NodeId:
        """Every value a table can hold, whatever its key: what pairs gives."""
        node, fresh = self.nodes.entries.made_now(site)
        if fresh:
            for part in (self.nodes.fields[site], self.strings(site), self.elements(site), self.others(site)):
                self.edge(part, node)
        return node

    def table_keys(self, site: int) -> NodeId:
        return self.nodes.keys[site]

    def metatable(self, site: int) -> NodeId:
        node = self.nodes.meta.get(site)
        if node is None:
            node = self.nodes.meta[site]
            self.metatable_nodes.append(node)
        return node

    def set_metatable(self, key: OpKey, tables: NodeId, metatables: NodeId) -> tuple[NodeId, NodeId]:
        """Installs what of metatables is a table or nil as a metatable of each table among tables, at the call of
        setmetatable of key, and gives the tables it is given and the metatables it installs: pico-8 raises for a first
        argument that isn't a table and a second that is neither nil nor a table, so a call through a value reaching
        it with anything else installs and gives nothing."""
        given = self.nodes.set_tables[key]
        installing = self.nodes.set_metatables[key]
        # the escaped tables go on as their bit, which every escaped table's metatable then holds rather than each
        # of them: a call given every escaped table and installing every escaped table would otherwise give each of
        # them a node holding all of them, and each node along their chains its own copy
        self.watch(tables, _Kinds(given, TAB))
        self.watch(metatables, _Kinds(installing, TAB | NIL))

        def install(batch: frozenset[int]) -> None:
            for site in sorted(batch):
                self.edge(installing, self.metatable(site))

        def given_batch(batch: Batch) -> None:
            if isinstance(batch, EscapedTables):
                self.edge(installing, self.nodes.escaped_metatables())
                self.each_escaped(install)
                return
            install(batch)
        self.each_batch(given, given_batch)
        return given, installing

    def access_handlers(self, name: bytes) -> Family1[OpKey, IndexHandlers] | Family1[OpKey, NewindexHandlers]:
        """The nodes of what the __index or __newindex calls of each access can call."""
        return self.nodes.index_handlers if name == b"__index" else self.nodes.newindex_handlers

    def tostr_replaced(self) -> bool:
        """Whether the global tostr can hold anything but the builtin, as the solve has it now."""
        written = self.nodes.field.get((GLOBALS, b"tostr"))
        return written is not None and bool(self.held(written) - {Native("tostr")})

    def defined_metamethods(self) -> frozenset[str]:
        """The metamethods some table's metatable can hold a function or table under, as the solve has it now."""
        callable_ = 0
        for index, value in enumerate(self.values):
            if _callable(value):
                callable_ |= 1 << index

        def defines(node: Optional[NodeId]) -> bool:
            return node is not None and bool(self.bits_held(node) & callable_)
        installed = 0
        for node in self.metatable_nodes:
            installed |= self.bits_held(node)
        metatables = {meta.site for meta in self.decode_bits(installed & self.table_bits)}
        return defined_metamethods(metatables, lambda site, name: defines(self.nodes.field.get((site, name))),
                                   lambda site: defines(self.nodes.strings.get(site)))

    # ---- multiple values ----

    def spread(self, function: int, args: ir.Arguments, bundle: tuple) -> list[NodeId]:
        """args into bundle's positions; positions past the last value hold nil."""
        targets = self.positions(bundle)
        self.spread_count(function, args, bundle)
        prefix = len(args.prefix)
        for j, value in enumerate(args.prefix):
            self.edge(self.v(function, value), targets[min(j, REST)])
        if args.tail is None:
            for j in range(prefix, REST + 1):
                self.add(targets[j], NIL_VALUE)
        else:
            for t in range(REST + 1):
                self.edge(self.bundled(function, args.tail, t), targets[REST if t == REST else min(prefix + t, REST)])
        self.add(targets[REST], NIL_VALUE)
        return targets

    def bundled(self, function: Context, value: ir.Value, position: int) -> NodeId:
        """A position of value as a bundle: only calls, varargs and iterator steps give several values, and anything
        else given where several could be is one value and then nils."""
        if function.unrolled:
            function = self.value_frame(function, value)
        if (function, value) in self.bundles:
            return self.pos(("b", function, value), position)
        return self.v(function, value) if position == 0 else self.constant_node(NIL_VALUE)

    def values_bundle(self, key: tuple, values: Sequence[frozenset | NodeId]) -> list[NodeId]:
        """A bundle of these values, each a node or a set, and nil after them."""
        targets = self.positions(("vals",) + key)
        self.add_count(("vals",) + key, ResultCount(len(values)))
        for j, item in enumerate(values):
            if isinstance(item, int):
                self.edge(item, targets[min(j, REST)])
            else:
                self.add(targets[min(j, REST)], item)
        for j in range(len(values), REST + 1):
            self.add(targets[j], NIL_VALUE)
        self.add(targets[REST], NIL_VALUE)
        return targets

    def shifted(self, key: tuple, args: list[NodeId], drop: int) -> list[NodeId]:
        targets = self.positions(("shift", drop) + key)
        source_bundle = self.bundle_of(args[0])
        self.watch_count(source_bundle, lambda count: self.add_count(
            ("shift", drop) + key, VARYING if count.value is None else ResultCount(max(0, count.value - drop))))
        if self.once(("shift", drop) + key):
            for j in range(REST + 1):
                self.edge(args[REST if j + drop >= REST else j + drop], targets[j])
        return targets

    def prepended(self, key: tuple, values: frozenset, args: list[NodeId]) -> list[NodeId]:
        """values, then args; each bundle of args passed with the same key adds to the same positions."""
        targets = self.positions(("prepend",) + key)
        source_bundle = self.bundle_of(args[0])
        if self.once(("prepend count", key, source_bundle)):
            self.watch_count(source_bundle, lambda count: self.add_count(("prepend",) + key, count.with_prefix(1)))
        self.add(targets[0], values)
        for j in range(REST + 1):
            self.edge(args[j], targets[REST if j == REST else min(j + 1, REST)])
        return targets

    # ---- calls ----

    def frame(self, key: object) -> Context | tuple[str] | None:
        """The context the operation of key runs in, or MERGED for one that is part of the merged call, which
        stands for every call merged in it."""
        if isinstance(key, Context):
            return key
        if type(key) is not tuple:
            return None
        for part in key:
            if isinstance(part, str) and part == MERGED[0]:
                return MERGED
            found = self.frame(part)
            if found is not None:
                return found
        return None

    def link_frames(self, caller, callee, key: tuple):
        """What callee, called by the operation of key in caller, yields to and writes to globals."""
        self.edge(self.nodes.coroutines[caller], self.nodes.coroutines[callee])
        self.edge(self.nodes.global_writes[callee], self.nodes.global_writes[caller])
        point = self.write_point(key)
        if point is not None:
            self.edge(self.nodes.global_writes[callee], self.nodes.operation_writes[point])
        own = self.own_call(key)
        if own is not None:
            self.links.append((own[0], own[1], callee))
            self.effects_entered(own[0], own[1], callee)

    def effects_entered(self, caller: Context, result: ir.Value, callee: Context | tuple[str]) -> None:
        """The call's effects take those of callee, a context it entered, or of each context of the merged call of
        a function its code calls: a builtin it calls can call others with the same key, which aren't its own."""
        call = self.own_calls[caller, result]
        if call.builtin is not None:
            return
        # the effects of a frame's call are its context's
        caller = caller.root
        if call.callees is None:
            assert isinstance(callee, Context), "a direct call is never merged"
            self.effect_graph.entered(caller, result, call.arguments, callee)
            return
        graph, arguments = self.effect_graph, call.arguments
        if callee == MERGED:
            def called(values: frozenset[AbstractValue]) -> None:
                for value in values:
                    if isinstance(value, Fn):
                        graph.entered(caller, result, arguments, self.merged_context(value.function))
            self.watch_calls(call.callees, called,
                             lambda: graph.escaped_entered(caller, result, arguments))
            return
        assert isinstance(callee, Context)

        def entered(values: frozenset[AbstractValue]) -> None:
            if Fn(callee.function) in values:
                graph.entered(caller, result, arguments, callee)
        self.watch(call.callees, entered)

    def merged_context(self, function: int) -> Context:
        """function's context of the merged call (megamorphic)."""
        merged = self.merged_contexts.get(function)
        if merged is None:
            merged = self.merged_contexts[function] = Context(function, MERGED, EntryMode.GENERIC)
        return merged

    def watch_calls(self, node: NodeId, called: Callable[[frozenset[AbstractValue]], None],
                    escaped: Callable[[], None]) -> None:
        """Tells called the functions and builtins node gains, but for the escaped ones (Escaped), and calls escaped
        once node holds the bit of those instead: what a call does for each escaped function is the same in every
        call whose callees hold the bit, so it is done once for all of them as they escape."""
        held = False

        def gained(bits: int) -> None:
            nonlocal held
            if not held and bits & self.top_bit.get(FUN, 0):
                held = True
                escaped()
            functions = bits & self.kind_bits[FUN]
            if functions:
                called(self.decode(functions))
        self.watch(node, _Tops(gained))

    def watch_escaped(self, react: Callable[[frozenset[AbstractValue]], None]) -> None:
        """Tells react the escaped functions and builtins (Escaped) the root holds, and each it gains."""
        assert self.top_root is not None, "watching the escaped functions before any escaped"

        def gained(bits: int) -> None:
            functions = bits & self.kind_bits[FUN]
            if functions:
                react(self.decode(functions))
        self.watch(self.top_root, _Bits(gained))

    def own_call(self, key: tuple[object, ...]) -> Optional[tuple[Context, ir.Value]]:
        """The context and call of a key a call or operator calls its own callees with."""
        if len(key) == 3 and key[0] == "call" or len(key) == 4 and key[0] == "operator":
            context, result = key[1], key[2]
            if isinstance(context, Context) and isinstance(result, ir.Value):
                call = self.own_calls.get((context, result))
                if call is not None and (len(key) == 3 or key[3] == call.step):
                    return context, result
        return None

    def write_point(self, key: object) -> Optional[tuple[Context, int, int]]:
        if type(key) is tuple:
            for i, item in enumerate(key[:-1]):
                if isinstance(item, Context):
                    point = self.operation_points.get((item, key[i + 1]))
                    if point is not None:
                        return point
            for item in key:
                point = self.write_point(item)
                if point is not None:
                    return point
        return None

    def record_write(self, key: tuple[object, ...], names: Iterable[AbstractValue]) -> None:
        point = self.write_point(key)
        if point is None:
            if self.frame(key) == MERGED:
                self.add(self.nodes.global_writes[MERGED], names)
            return
        self.add(self.nodes.operation_writes[point], names)
        self.add(self.nodes.global_writes[point[0]], names)

    def shared_args(self, key: tuple, callee: AbstractValue, args: list[NodeId]) -> list[NodeId]:
        """The arguments of every call of callee by key, which can pass several bundles."""
        shared = self.positions(("invoke args", key, callee))
        source_bundle = self.bundle_of(args[0])
        if self.once(("invoke count", key, callee, source_bundle)):
            self.watch_count(source_bundle, lambda count: self.add_count(("invoke args", key, callee), count))
        for source, target in zip(args, shared):
            self.edge(source, target)
        return shared

    def invoke_table(self, key: tuple, callee: Table, args: list[NodeId], result: tuple):
        """A table is called through its metatables' __call, with itself first. The handlers of every table a call
        reaches get the same arguments, as one call of each, which is how a function's arguments are merged too:
        a call can reach hundreds of tables. A table joins in once one of its handlers can be called."""
        site = callee.site
        if site not in self.callable_sites:
            calls = self.table_calls.get(site)
            if calls is None:
                calls = self.table_calls[site] = []

                def react(new):
                    if site in self.callable_sites or not any(_callable(value) for value in new):
                        return
                    self.callable_sites.add(site)
                    for pending in self.table_calls.pop(site):
                        self.invoke_table(pending.key, callee, pending.args, pending.result)
                self.watch(self.handlers(site, b"__call"), react)
            calls.append(_TableCall(key, args, result))
            return
        record = self.reach_record(key)
        if record is not None and record[0] == Reach.CALLEES:
            _, function, call = record
            assert isinstance(call, ir.Value)
            calls = self.calls_of_tables.setdefault(function, set())
            if call not in calls:
                calls.add(call)
                self.absence.call_changed(function, call)
        # a table with __call is called with itself first, including through another table's __call
        prepended = self.prepended(key + ("__call",), frozenset({callee}), args)
        handlers = self.nodes.call_handlers[key]
        self.edge(self.handlers(callee.site, b"__call"), handlers)
        if self.once(("call handlers", key)):
            self.invoke_each(key, handlers, prepended, result, FUN | TAB, METAMETHODS_MEGAMORPHIC)

    def invoke(self, key: tuple, callee: AbstractValue, args: list[NodeId], result: tuple, through_value: bool = True):
        if isinstance(callee, Table):
            self.invoke_table(key, callee, args, result)
            return
        if not _functions(callee):
            # nothing runs, so the arguments go nowhere: a call can reach as many such values as the cart has
            if self.once(("invoke", key, callee)):
                self.reached(key, callee)
            return
        if isinstance(callee, Fn):
            self.invoke_function(key, callee, args, result, through_value)
            return
        shared_args = self.shared_args(key, callee, args)
        if not self.once(("invoke", key, callee)):
            return
        self.reached(key, callee)
        args = shared_args
        match callee:
            case Native(name):
                if name == "yield":
                    return
                if key[0] in BUILTIN_CALLS:
                    # a builtin a builtin calls, through a metamethod or as a callback, would give the calls it
                    # makes keys longer still, without end once a value it calls can be itself (foreach as an __eq
                    # foreach compares with); such calls are one call of it in the context that started them
                    self.builtin_in_frame(name, key, args, result)
                    return
                self.builtin(name, args, result, key, VARYING, 0)
            case EmptyIterator():
                self.add_count(result, ResultCount(0))
                self.add(self.nodes.normal[result], {Primitive.TRUE})
                for j in range(REST + 1):
                    self.add(self.pos(result, j), NIL_VALUE)
            case Iterator(site):
                if key[0] in BUILTIN_CALLS:
                    # its steps compare through __eq (stepped), whose handlers can be this iterator again, so its key
                    # would grow without end as a builtin's does
                    key = ("native", callee, self.frame(key))
                self.add_count(result, VARYING)
                self.add(self.nodes.normal[result], {Primitive.TRUE})
                def iterated(new):
                    for value in new:
                        if isinstance(value, Table):
                            self.edge(self.elements(value.site), self.pos(result, 0))
                            self.stepped(value.site, key)
                        elif walks_characters(value):
                            self.add(self.pos(result, 0), STRING)
                self.watch(self.nodes.iterated[site], iterated)
                for j in range(REST + 1):
                    self.add(self.pos(result, j), NIL_VALUE)

    def builtin_in_frame(self, name: str, key: tuple[object, ...], args: list[NodeId],
                         result: tuple[object, ...]) -> None:
        """The call of builtin name that key, a builtin's own call of it, makes in key's frame: every such call there
        is one, which takes the arguments of each and gives each its result. Each made apart under the one key would
        share the nodes the builtin keeps by its key, its writes say, between several arguments."""
        one = ("native", name, self.frame(key))
        callee = Native(name)
        given = self.shared_args(one, callee, args)
        gives = ("native result",) + one
        self.watch_count(gives, lambda count: self.add_count(result, count))
        self.edge(self.nodes.normal[gives], self.nodes.normal[result])
        for j in range(REST + 1):
            self.edge(self.pos(gives, j), self.pos(result, j))
        if self.once(("invoke", one, callee)):
            self.builtin(name, given, gives, one, VARYING, 0)

    def invoke_function(self, key: tuple, callee: Fn, args: list[NodeId], result: tuple, through_value: bool):
        """A call of a cart function runs in the context of what it is called with (invoke_keyed), or, for a factory
        whose tables can be kept by another route than what it hands back, a coroutine's start or the merged call, of
        its syntactic call site, whichever context of the caller makes it:
        what each makes the call with goes into the context's own arguments, and the context's results come back to
        each. Only the context, not each caller's call, then hands its arguments to the parameters."""
        function = callee.function
        entry = EntryMode.GENERIC if through_value else EntryMode.DIRECT
        # a coroutine's body yields to the coroutines its context runs in, which its starts tell apart; the merged
        # call runs each function in a context of its own (megamorphic), however its many callers' arguments differ
        if function not in self.relevance.kept and key[0] != "start" and key != MERGED:
            self.invoke_keyed(key, callee, entry, args, result)
            return

        context = Context(function, _syntactic(key), entry)
        given = self.positions(("context args", context))
        source_bundle = self.bundle_of(args[0])
        if self.once(("context count", context, source_bundle)):
            self.watch_count(source_bundle, lambda count: self.add_count(("context args", context), count))
        for source, target in zip(args, given):
            self.edge(source, target)
        if not self.once(("invoke", key, callee)):
            return
        self.reached(key, callee)
        self.invoked.add(function)
        self.functions[context] = self.functions[function]
        self.infos[context] = self.infos[function]
        caller = self.frame(key)
        if caller is not None:
            self.link_frames(caller, context, key)
        if key[0] == "start":
            self.add(self.nodes.coroutines[context], {Coroutine(key[1])})
        self.enter(context, given)
        if through_value:
            self.through_values.add(function)
        for j in range(REST + 1):
            self.edge(self.pos(("ret", context), j), self.pos(result, j))
        self.edge(self.nodes.normal_return[context], self.nodes.normal[result])
        self.watch_count(("ret", context), lambda count: self.add_count(result, count))

    def invoke_keyed(self, key: tuple[object, ...], callee: Fn, entry: EntryMode, args: list[NodeId],
                     result: tuple[object, ...]) -> None:
        """A call of a cart function in the context of what it is called with at the positions it inspects: the
        calls passing the same source values there share one."""
        function = callee.function
        site = _syntactic(key)
        bundle = ("call args", site, callee, entry)
        call = self.site_calls.get(bundle)
        joined = self.positions(bundle) if call is None else call.args
        source_bundle = self.bundle_of(args[0])
        if self.once(("call count", key, callee, source_bundle)):
            self.watch_count(source_bundle, lambda count: self.add_count(bundle, count))
        if self.once(("call edges", bundle, tuple(args))):
            for source, target in zip(args, joined):
                self.edge(source, target)
        if not self.once(("invoke", key, callee)):
            return
        self.reached(key, callee)
        self.invoked.add(function)
        if entry == EntryMode.GENERIC:
            self.through_values.add(function)
        if call is None:
            relevant = tuple(sorted(self.relevance.positions[function]))
            parts = tuple(_KeyPart() for _ in relevant)
            call = self.site_calls[bundle] = _KeyedCall(site, callee, entry, joined, bundle, relevant, parts)
            for position, part in zip(relevant, parts):
                self.watch(joined[position], self.key_watcher(call, part))
            self.watch_count(bundle, lambda count: self.count_call(call, count))
        call.callers.append((key, result))
        for context in call.entered_contexts:
            self.return_to(context, call, key, result)

    def key_watcher(self, call: _KeyedCall, part: _KeyPart) -> Callable[[frozenset[AbstractValue]], None]:
        def react(new: frozenset[AbstractValue]) -> None:
            if part.gain(map(self.key_value, new)):
                self.enter_at_rest(call)
        return react

    def count_call(self, call: _KeyedCall, count: ResultCount) -> None:
        call.count = count
        self.enter_at_rest(call)

    def enter_at_rest(self, call: _KeyedCall) -> None:
        """Which context a call enters is decided once the solve has nothing else to do: a context entered with
        what a call held part way would stay behind once the call grows past it if other calls share it, and
        which calls share one part way, and how far each has grown then, hangs on the order the solve takes its
        work in."""
        if call.by_site:
            return
        self.growing[call.bundle] = call

    def call_facts(self, call: _KeyedCall) -> Optional[Key]:
        # an argument holding nothing yet is one the call can't be made with yet
        if call.count is None or not all(part.values for part in call.parts):
            return None
        return (call.count, tuple(frozenset(part.values) for part in call.parts))

    def enter_grown(self, growing: list[_KeyedCall]) -> None:
        """The calls whose keys grew enter the contexts of what they hold now, each decided from what every call
        holds at once, so that which call goes first changes nothing: the calls of one key join its context, or grow
        the one context whose every call moved to that key alike, or else make a new one; and a context all of whose
        calls moved away is retired."""
        moving: dict[tuple[int, EntryMode, Key], list[_KeyedCall]] = defaultdict(list)
        by_site: list[_KeyedCall] = []
        left: dict[Context, None] = {}
        for call in growing:
            facts = self.call_facts(call)
            if call.by_site or facts is None or facts == call.entered:
                continue
            if call.entered_contexts:
                left[call.entered_contexts[-1]] = None
            if sum(len(part.values) for part in call.parts) > KEY_VALUES:
                by_site.append(call)
                continue
            moving[call.callee.function, call.entry, facts].append(call)
        # what each key's calls enter is decided before any call moves, from the contexts the calls were in; a
        # context another key's calls join keeps its key
        found = {key: self.keyed_contexts.get(key) for key in moving}
        joined = set(context for context in found.values() if context is not None)
        grown = {key: self.grown_alike(calls, key[2], joined) for key, calls in moving.items() if found[key] is None}
        for call in by_site:
            self.enter_by_site(call)
        for (function, entry, facts), calls in moving.items():
            for call in calls:
                call.entered = facts
            context = found[function, entry, facts]
            if context is None:
                context = grown[function, entry, facts]
                if context is None:
                    context = self.keyed_context(function, entry, facts, calls[0].relevant)
                else:
                    self.grow_context(context, facts)
            for call in calls:
                if not call.entered_contexts or call.entered_contexts[-1] is not context:
                    self.join_context(call, context)
        # a context is retired once none of its calls is in it, whichever rounds they left in: kept, it would hold
        # the join of all its calls ever passed it, and which contexts outlive their calls would hang on the order
        # the calls' keys grew in
        for context in left:
            if context not in self.retired and all(call.entered_contexts[-1] is not context
                                                   for call in self.context_calls[context]):
                self.retire(context)

    def grown_alike(self, calls: list[_KeyedCall], facts: Key, joined: set[Context]) -> Optional[Context]:
        """The context that takes the grown key of calls itself: the one context, of those the calls were in, all of
        whose calls are among them, as deep as the key, and which no other calls join. Left with what its calls held
        before, it would be a context no call is keyed by any more."""
        moving = {id(call) for call in calls}
        depth = self.key_depth(facts)
        candidates = {call.entered_contexts[-1]: None for call in calls if call.entered_contexts}
        alike = [context for context in candidates if context not in joined and self.context_depth[context] == depth
                 and all(id(other) in moving and other.entered_contexts[-1] is context
                         for other in self.context_calls[context])]
        return alike[0] if len(alike) == 1 else None

    def keyed_context(self, function: int, entry: EntryMode, facts: Key, relevant: tuple[int, ...]) -> Context:
        context = Context(function, ("facts", len(self.context_facts)), entry)
        self.context_facts[context] = facts
        self.context_depth[context] = self.key_depth(facts)
        self.keyed_contexts[function, entry, facts] = context
        self.context_sources[context] = []
        self.context_admitted[context] = {position: _Admitted(values) for position, values in zip(relevant, facts[1])}
        return context

    def key_depth(self, facts: Key) -> int:
        """How deep a context with these facts is: one deeper than the deepest context that made a table its key
        names by its site."""
        return max((self.fact_sites[value.site] + 1 for values in facts[1] for value in values
                    if isinstance(value, (Table, Iterator, Coroutine)) and value.site in self.fact_sites), default=0)

    def enter_by_site(self, call: _KeyedCall) -> None:
        """A call whose key would name more than KEY_VALUES runs in a context of its call site from then on."""
        call.by_site = True
        context = Context(call.callee.function, call.key, call.entry)
        given = self.positions(("context args", context))
        if self.once(("context count", context, call.bundle)):
            self.watch_count(call.bundle, lambda count: self.add_count(("context args", context), count))
        for source, target in zip(call.args, given):
            self.edge(source, target)
        self.functions[context] = self.functions[call.callee.function]
        self.infos[context] = self.infos[call.callee.function]
        call.entered_contexts.append(context)
        self.enter(context, given)
        for key, result in call.callers:
            self.return_to(context, call, key, result)

    def retire(self, context: Context) -> None:
        """Takes a context out of the solve: what it found is what the context of its call's call site finds too,
        as it was given part of what that one is, so it needn't pass on more, nor be kept."""
        del self.keyed_contexts[context.function, context.entry, self.context_facts[context]]
        for admitted in self.context_admitted.pop(context).values():
            admitted.retired = True
        self.retired.add(context)
        self.retired.update(self.context_frames.get(context, ()))
        self.effect_graph.graph.retire(context)
        del self.context_sources[context]
        for node in self.context_nodes[context]:
            if self.representative[node] != node or node in self.merged_heads:
                continue
            self.edges[node] = None
            # what its watchers followed of the escaped values goes with them
            for react in self.watchers[node] or ():
                followed = self.top_watchers.get(id(react))
                if followed is not None and self.find(followed[2]) == node:
                    del self.top_watchers[id(react)]
                    del self.top_groups[followed[1]][id(react)]
            self.watchers[node] = None
            self.sets[node] = 0
            self.delta[node] = 0

    def grow_context(self, context: Context, facts: Key) -> None:
        del self.keyed_contexts[context.function, context.entry, self.context_facts[context]]
        self.keyed_contexts[context.function, context.entry, facts] = context
        self.context_facts[context] = facts
        admitted = self.context_admitted[context]
        call = self.context_calls[context][0]
        for position, values in zip(call.relevant, facts[1]):
            admitted[position].values = values
            admitted[position].known = admitted[position].passed
        given = self.positions(("context args", context))
        for position, source in self.context_sources[context]:
            self.add_bits(given[position], self.admit(admitted[position], self.bits_held(source)))

    def join_context(self, call: _KeyedCall, context: Context) -> None:
        self.context_calls[context].append(call)
        given = self.positions(("context args", context))
        if self.once(("context count", context, call.bundle)):
            self.watch_count(call.bundle, lambda count: self.add_count(("context args", context), count))
        admitted = self.context_admitted[context]
        for position, (source, target) in enumerate(zip(call.args, given)):
            if position not in admitted:
                admitted[position] = _Admitted(None)
            else:
                self.context_sources[context].append((position, source))
            self.watch(source, _Admit(target, admitted[position]))
        self.functions[context] = self.functions[call.callee.function]
        self.infos[context] = self.infos[call.callee.function]
        call.entered_contexts.append(context)
        self.enter(context, given)
        for key, result in call.callers:
            self.return_to(context, call, key, result)

    def return_to(self, context: Context, call: _KeyedCall, key: tuple[object, ...],
                  result: tuple[object, ...]) -> None:
        caller = self.frame(key)
        if caller is not None:
            self.link_frames(caller, context, key)
        if context.site[0] == "facts" and context.function in self.relevance.factories:
            relabelled = self.relabels.get((context, call.key))
            if relabelled is None:
                relabelled = self.relabels[context, call.key] = _Relabelled(context, call.key)
            for j in range(REST + 1):
                self.watch(self.pos(("ret", context), j), _Relabel(self.pos(result, j), relabelled))
        else:
            for j in range(REST + 1):
                self.edge(self.pos(("ret", context), j), self.pos(result, j))
        self.edge(self.nodes.normal_return[context], self.nodes.normal[result])
        self.watch_count(("ret", context), lambda count: self.add_count(result, count))

    def enter(self, context: Context, given: list[NodeId]):
        """The context's parameters, varargs and results, from its own arguments, once for every call it runs."""
        if not self.once(("entered", context)):
            return
        self.function(context)
        params = self.infos[context.function].params
        for i, param in enumerate(params):
            self.edge(given[min(i, REST)], self.nodes.param[context, i])
            self.edge(given[min(i, REST)], self.var(param))
        for j in range(REST + 1):
            self.edge(given[REST if j == REST else min(len(params) + j, REST)], self.pos(("va", context), j))
        self.watch_count(("context args", context), lambda count: self.add_count(
            ("va", context), VARYING if count.value is None else ResultCount(max(0, count.value - len(params)))))

    def reached(self, key: tuple, callee: AbstractValue):
        """Records that the call, operator or access of key can reach callee."""
        if key == MERGED:
            self.add(self.nodes.merged_reached(), {callee})
            return
        record = self.reach_record(key)
        if record is None:
            return
        reached = self.recorded_reach(record)
        if callee not in reached.apart:
            reached.apart.add(callee)
            if record[0] == Reach.CALLEES:
                assert isinstance(record[2], ir.Value)
                self.absence.call_changed(record[1], record[2])

    @staticmethod
    def reach_record(key: tuple) -> Optional[tuple[Reach, int, ir.Value | int]]:
        """Where what the call, operator or access of key can reach is recorded: by its function and operation,
        whichever context it runs in."""
        match key:
            case ("call", Context() as caller, ir.Value() as call):
                return Reach.CALLEES, caller.function, call
            case ("call", *_):
                raise AssertionError(f"a call outside a context: {key}")
            case ("operator", Context() as caller, ir.Value() as operation, _) | \
                    ("index", ("load", Context() as caller, ir.Value() as operation)) | \
                    ("newindex", ("store", Context() as caller, int() as operation)):
                return Reach.HANDLED, caller.function, operation
        return None

    def keep_apart(self, calls: _CallsApart) -> None:
        rank = self.apart_rank(calls.key)
        if rank not in self.apart:
            self.apart[rank] = []
            heapq.heappush(self.apart_ranks, rank)
        self.apart[rank].append(calls)

    def make_apart(self) -> None:
        """Makes the calls kept apart of the first operation in apart_rank's order, every one still apart: made one
        at a time in the order they came, the first made would decide which later ones are still apart by what it
        happened to be, and made all at once, every call one of them takes past MEGAMORPHIC would make its own
        first."""
        rank = heapq.heappop(self.apart_ranks)
        waiting = [calls for calls in self.apart.pop(rank) if calls.still_apart()]
        for calls in waiting:
            calls.make()

    @classmethod
    def apart_rank(cls, key: tuple[object, ...]) -> tuple[int, str, int, int]:
        """Where the calls kept apart of an operation come among the others: by its function and operation, which
        are the same however the solve goes, the same for each context it runs in. The others' keys are named by
        what the solve made first (contexts, store ids), so they are made together, before any operation."""
        record = cls.reach_record(key)
        if record is None:
            return 0, "", 0, 0
        reach, function, operation = record
        if not isinstance(operation, ir.Value):
            return 0, "", 0, 0
        return 1, reach.value, function, operation.index

    def recorded_reach(self, record: tuple[Reach, int, ir.Value | int]) -> Reached:
        reach, function, operation = record
        if reach == Reach.CALLEES:
            assert isinstance(operation, ir.Value)
            return self.callees[function, operation]
        return self.handled[function, operation]

    def method_call(self, key: tuple, access: tuple, receivers: NodeId, name: bytes, method: NodeId, args: list[NodeId],
                    result: tuple, made: Optional[_Made] = None):
        """Calls what method holds, which the access of key access read under name from receivers, with the receiver
        first. What the receivers' tables hold under name, themselves or along their __index tables, is called with
        only those receivers whose tables hold it first: called with every table receivers can hold, each object's
        own method, called over a list of several kinds of objects, would get the objects of every kind, and grow,
        read and type their keys. What __index functions give can be found from any receiver, so it gets them all,
        as does every callee of a call that reaches more than MEGAMORPHIC (invoke_each).
        Which tables hold a value under name is gathered once for every method call of name (method_holders), and
        each callee's receivers are what of them the call's receivers hold: by receiver site, each call would keep a
        receiver, a watcher and the arguments built on them for every table it can be made on. A callee's receivers
        take what they hold only once the solve rests, as the calls apart are made, so that they hold what they held
        then whenever the call merges."""
        callees: set[AbstractValue] = set()
        merged = False
        refreshing = False
        k = Str(name)
        source = self.bundle_of(args[0])
        # by callee a site holds under name, the arguments it is called with: its receivers first
        givens: dict[AbstractValue, list[NodeId]] = {}
        found = self.nodes.method_found[key]

        def still_apart() -> bool:
            return not merged

        def reached(new: Iterable[AbstractValue]) -> bool:
            nonlocal merged
            # a value that is neither a function nor a table runs nothing, which a call can reach as many of as the
            # cart has (invoke_each)
            callees.update(self.syntactic_value(c) for c in new if kind(c) & (FUN | TAB))
            if len(callees) <= MEGAMORPHIC:
                return True
            merged = True
            # only whether it merged matters from here, and the watchers keep the set for the rest of the solve
            callees.clear()
            self.unfollow(followed)
            if made is not None:
                self.add(made.merged, {Primitive.TRUE})
            self.megamorphic(key, method, args, result, ANY)
            return False

        def indexed(new: frozenset[AbstractValue]) -> None:
            if merged or not reached(new):
                return
            self.keep_apart(_CallsApart(key, partial(self.invoke_all, key, tuple(new), args, result, made),
                                        still_apart))
        self.watch(self.nodes.index_results[access], indexed)

        def refresh() -> None:
            nonlocal refreshing
            refreshing = False
            held = self.bits_held(receivers) & self.table_bits
            for callee, given in givens.items():
                self.add_bits(given[0], held & self.bits_held(self.nodes.method_holders[name, callee]))

        def changed(_bits: int = 0) -> None:
            nonlocal refreshing
            if merged or refreshing:
                return
            refreshing = True
            self.keep_apart(_CallsApart(key, refresh, still_apart))

        def given(callee: AbstractValue) -> list[NodeId]:
            known = givens.get(callee)
            if known is not None:
                return known
            bundle = ("receiver", source, callee)
            known = givens[callee] = [self.pos(bundle, 0)] + args[1:]
            self.method_wanted(name, callee)
            self.watch_count(source, lambda count: self.add_count(bundle, count))
            self.watch(self.nodes.method_holders[name, callee], _Bits(changed))
            return known

        def apart(new: tuple[AbstractValue, ...]) -> None:
            if made is not None:
                self.add(made.apart, frozenset(new))
            calls = [(callee, given(callee) if kind(callee) & (FUN | TAB) else args) for callee in new]
            refresh()
            for callee, called in calls:
                self.invoke(key, callee, called, result)

        def gained(bits: int) -> None:
            if merged:
                return
            new = self.decode(bits)
            if reached(new):
                self.keep_apart(_CallsApart(key, partial(apart, tuple(new)), still_apart))
        lookups = _Bits(gained)
        # by its id, as the watcher would hold itself in a cycle (unfollow)
        followed = id(lookups)
        self.watch(found, lookups)

        def holders(batch: frozenset[int]) -> None:
            for site in sorted(batch):
                self.method_holders(site, name)

        def sites(batch: Batch) -> None:
            # merged, the call takes every receiver at once, and a site's own is followed for nothing
            if merged:
                return
            self.edge(self.batch_union(Batched(self.nodes.site_lookups, k, ir.IndexMode.LUA), batch,
                                       lambda site: self.site_lookup(site, k, ir.IndexMode.LUA)), found)
            if isinstance(batch, EscapedTables):
                if self.once(("method holders", name)):
                    self.each_escaped(holders)
                # the receivers hold each table as it escapes
                self.each_escaped(lambda _escaped: changed())
            else:
                holders(batch)
            changed()
        self.watch(receivers, _Sites(sites))

    def method_holders(self, site: int, name: bytes) -> None:
        """site's tables are among the holders of each function or table they hold under name that a method call
        apart is made with (method_call)."""
        if not self.once(("method holder", site, name)):
            return
        holding = self.method_names[name]
        holding.sites.append(site)
        table = self.bits({Table(site)})

        def holds(bits: int) -> None:
            wanted = bits & holding.wanted
            if wanted:
                for callee in self.decode(wanted):
                    self.add_bits(self.nodes.method_holders[name, callee], table)
        self.watch(self.site_lookup(site, Str(name), ir.IndexMode.LUA), _Bits(holds))

    def method_wanted(self, name: bytes, callee: AbstractValue) -> None:
        """A method call apart is made with callee under name: which tables hold it is gathered from here on, and
        of those that held it before."""
        holding = self.method_names[name]
        bit = self.bits({callee})
        if holding.wanted & bit:
            return
        holding.wanted |= bit
        holders = self.nodes.method_holders[name, callee]
        k = Str(name)
        for site in holding.sites:
            if self.bits_held(self.site_lookup(site, k, ir.IndexMode.LUA)) & bit:
                self.add(holders, {Table(site)})

    def same_value(self, function: Context, first: ir.Value, second: ir.Value) -> bool:
        """Whether two values of function are surely the same: loads of a variable read the node it holds, which a
        store or a join of paths replaces."""
        if first == second:
            return True
        loaded, other = self.load_bindings.get((function, first)), self.load_bindings.get((function, second))
        return loaded is not None and other is not None and loaded[1] == other[1]

    def invoke_each(self, key: tuple, callee: NodeId, args: list[NodeId], result: tuple,
                    accept: int = ANY, megamorphic: int = MEGAMORPHIC, made: Optional[_Made] = None):
        """Calls each value callee holds of the lattice kinds accept holds, merged with the other megamorphic calls
        past megamorphic of them. made gets how the call was made."""
        def merge() -> None:
            if made is not None:
                self.add(made.merged, {Primitive.TRUE})
            self.megamorphic(key, callee, args, result, accept)
        self.dispatch(key, callee, accept, megamorphic,
                      lambda callees: self.invoke_all(key, callees, args, result, made), merge)

    def invoke_all(self, key: tuple[object, ...], callees: tuple[AbstractValue, ...], args: list[NodeId],
                   result: tuple[object, ...], made: Optional[_Made]) -> None:
        if made is not None:
            self.add(made.apart, frozenset(callees))
        for callee in callees:
            self.invoke(key, callee, args, result)

    def dispatch(self, key: tuple[object, ...], callee: NodeId, accept: int, megamorphic: int,
                 apart: Callable[[tuple[AbstractValue, ...]], None], merge: Callable[[], None]) -> None:
        """How a call of what callee holds is made: apart gets the values of the lattice kinds accept holds it calls
        each on its own, once the solve rests and only while the call is still apart, and merge runs once, when it
        reaches more than megamorphic functions and tables, past which the call is merged instead."""
        # what callee holds that can't be called, the tables an __index holds say, doesn't make a call megamorphic
        reached: set[AbstractValue] = set()
        merged = False

        def react(new):
            nonlocal merged
            # merged, it calls what it reaches through the merged call, and what it reaches past that needn't be kept
            if merged:
                return
            accepted = []
            for c in new:
                if not kind(c) & accept:
                    continue
                accepted.append(c)
                # a value that is neither a function nor a table runs nothing, which a call can reach as many of as
                # the cart has (invoke)
                if not kind(c) & (FUN | TAB):
                    continue
                reached.add(self.syntactic_value(c))
                # past megamorphic the call is merged whatever else it holds
                if len(reached) > megamorphic:
                    break
            if len(reached) > megamorphic:
                merged = True
                # only whether it merged matters from here, and the watcher keeps the set for the rest of the solve
                reached.clear()
                self.unfollow(watcher)
                merge()
                return
            self.keep_apart(_CallsApart(key, partial(apart, tuple(accepted)), lambda: not merged))
        watcher = id(react)
        self.watch(callee, react)

    def megamorphic(self, key: tuple, callee: NodeId, args: list[NodeId], result: tuple,
                    accept: int):
        """A call that can reach more functions than MEGAMORPHIC is merged with every other such call of the cart:
        they pass their arguments to, and take their results from, one call of each function any of them reaches,
        in a context of its own. They are still the cart's own values, only merged. Followed apart, each pair of call
        and callee would grow with their product, and the calls a cart makes that dynamic (of what it reads from
        _ENV by computed names, or of the __index of every table) mostly reach the same functions, which merging
        them by call would follow again for each."""
        if not self.once(("megamorphic", key, callee)):
            return
        merged_args = self.positions(("merged args",))
        self.watch_count(self.bundle_of(args[0]), lambda count: self.add_count(("merged args",), count))
        self.watch_count(("merged result",), lambda count: self.add_count(result, count))
        self.edge(self.nodes.normal[("merged result",)], self.nodes.normal[result])
        for j in range(REST + 1):
            self.edge(args[j], merged_args[j])
            self.edge(self.pos(("merged result",), j), self.pos(result, j))
        callees = self.nodes.merged_callees()
        self.watch(callee, _Kinds(callees, accept))
        # what the merged call reaches is recorded once, for every operation, however many contexts it runs in
        record = self.reach_record(key)
        if record is not None:
            self.recorded_reach(record).merged = self.merged_reach
            if record[0] == Reach.CALLEES:
                assert isinstance(record[2], ir.Value)
                self.absence.call_changed(record[1], record[2])
        caller = self.frame(key)
        if caller is not None:
            self.link_frames(caller, MERGED, key)
        if self.once(("merged callees",)):
            # the functions the merged call reaches take anything rather than the union of what every merged call
            # passes: that union is most of a cart's values, which followed one by one through each function costs
            # more of the solve than the precision is worth, while anything is held as the bits of escaped values.
            # Those bits stand only for escaped values, so what the merged calls pass escapes for them to cover it
            root = self.strings(GLOBALS)
            anything = self.positions(("merged params",))
            self.watch_count(("merged args",), lambda count: self.add_count(("merged params",), count))
            for j in range(REST + 1):
                self.watch(merged_args[j], _Kinds(root, ESCAPING_MASK))
                self.edge(root, anything[j])
                self.add(anything[j], UNESCAPED_ANYTHING)
            self.watch(self.nodes.merged_reached(), self.merged_reach.update)
            self.watch(callees, lambda new: [self.invoke(MERGED, c, anything, ("merged result",)) for c in new])

    def compared(self, key: tuple, values: NodeId):
        """values are compared with each other by == inside a builtin (rt_eq), which calls the __eq of a table's
        metatable."""
        if not self.once(("compared", key)):
            return
        args = self.values_bundle(("eq",) + key, [values, values])
        # every table's __eq gets the same arguments, so one call of each handler, whichever tables it serves
        handlers = self.nodes.eq_handlers[key]
        self.each_table(values, lambda site: self.edge(self.handlers(site, b"__eq"), handlers))
        self.invoke_each(("eq",) + key, handlers, args, ("eq result",) + key, FUN | TAB,
                         METAMETHODS_MEGAMORPHIC)

    def stepped(self, site: int, key: tuple):
        """An all() or foreach step over site's tables, which compares the element it gave last with the one now at
        its position."""
        # one comparison for every table the step can walk: told apart, the calls of __eq would multiply with
        # the tables it walks and the tables their elements can be
        elements = self.nodes.stepped[key]
        self.edge(self.elements(site), elements)
        self.compared(("step",) + key, elements)

    def shown(self, site: int) -> NodeId:
        """What getmetatable gives for site's tables: nil where one can have no metatable yet, or was given nil, and a
        metatable holding __metatable gives that instead of itself."""
        node, fresh = self.nodes.shown.made_now(site)
        if not fresh:
            return node
        self.edge(self.absence.unmetatabled(site), node)
        metatables = self.metatable(site)
        # a metatable is a table or nil
        self.watch(metatables, _Nil(lambda: self.add(node, NIL_VALUE)))
        # the metatables a site's tables gain come in the same batches for the many sites their values reach
        self.each_batch(metatables, lambda metas: self.edge(
            self.batch_union(Batched(self.nodes.metatables_shown), metas, self.shows), node))
        return node

    def shows(self, meta: int) -> NodeId:
        """What getmetatable gives for a table whose metatable is one of meta's tables, the same for every table that
        has it."""
        node, fresh = self.nodes.shows.made_now(meta)
        if not fresh:
            return node
        protection, strings = self.field(meta, b"__metatable"), self.strings(meta)
        self.edge_without(protection, node, NIL_VALUE)
        self.edge_without(strings, node, NIL_VALUE)
        itself = {Table(meta)}
        # a field is there from when it's stored until a write takes it away, by its name or by a key the flow can't
        # name
        self.watch(self.absence.absent(meta, b"__metatable"), lambda _new: self.add(node, itself))
        self.watch(protection, lambda new: self.add(node, itself) if Primitive.NIL in new else None)
        self.watch(strings, lambda new: self.add(node, itself))
        return node

    def handlers(self, site: int, name: bytes) -> NodeId:
        """Every value site's metatables hold under name, gathered once for all who look it up."""
        node, fresh = self.nodes.handlers.made_now((site, name))
        if fresh:
            self.each_batch(self.metatable(site), lambda metatables: self.edge(
                self.metatables_handlers(metatables, name), node))
        return node

    def metatables_handlers(self, metatables: Batch, name: bytes) -> NodeId:
        """What the tables of metatables hold under name: the metatables a site's tables gain come in the same
        batches for the many sites their values reach, so each batch's handlers are gathered once and joined by every
        site gaining it, rather than each site joining each metatable's on its own; and every site whose metatables
        can be every escaped table joins one node of what all of them hold."""
        node, fresh = self.nodes.metatables_handlers.made_now((metatables, name))
        if not fresh:
            return node
        if isinstance(metatables, EscapedTables):
            self.each_escaped(lambda batch: self.edge(self.metatables_handlers(batch, name), node))
            return node
        for meta in sorted(metatables):
            self.edge(self.field(meta, name), node)
            self.edge(self.strings(meta), node)
        return node

    def table_global_reads(self, reach: _GlobalsReach) -> Callable[[int, ir.Operation[ir.Solved]], GlobalReads]:
        """What each operation of a function reads of the globals through the global table held as a value: a
        read of it, or of a table whose chain of __index tables reaches it, reads the global its key names, and
        any other use but holding it, storing it or passing it to the cart's own functions can read them all."""
        contexts: dict[int, list[Context]] = defaultdict(list)
        for key in self.done:
            if key[0] == "function":
                contexts[key[1].function].append(key[1])
        # the start order tracks the globals the cart assigns, which are all its keys can name
        names = {p8scii.encode(name): name for name in self.res.assigned_globals}

        def held(node: Optional[NodeId]) -> frozenset[AbstractValue]:
            return self.held(node) if node is not None else frozenset()

        def value(fid: int, at: ir.Value) -> frozenset[AbstractValue]:
            return self.decode(self.function_bits(fid, at))

        def keyed(fid: int, key: ir.Value) -> GlobalReads:
            constant = self.functions[fid].constants.get(key)
            if isinstance(constant, bytes):
                return frozenset({names[constant]}) if constant in names else frozenset()
            keys = value(fid, key)
            strings = [k for k in keys if isinstance(k, Str)]
            if len(strings) == len(keys):
                return frozenset(names[k.value] for k in strings if k.value in names)
            return EveryGlobal.EVERY

        # as bits, the global table, and the tables whose chain reaches it: an access's tables are most of the
        # cart's in a cart whose every value can be every table, and each access would go through all of them
        reaching_bits: list[int] = []

        def reaching_tables() -> tuple[int, int]:
            if not reaching_bits:
                reaching_bits.extend(reach.bits())
            return reaching_bits[0], reaching_bits[1]

        def indexed(fid: int, owner: ir.Value, key: Callable[[], GlobalReads], mode: ir.IndexMode) -> GlobalReads:
            held_bits = self.function_bits(fid, owner)
            if not held_bits:
                return frozenset()
            globals_table, chained = reaching_tables()
            if held_bits & (chained if mode == ir.IndexMode.LUA else globals_table):
                return key()
            return frozenset()

        def passed(fid: int, call: ir.Call[ir.Solved]) -> bool:
            return any(Table(GLOBALS) in held(self.nodes.position.get((("args", context, call.result), j)))
                       for context in contexts[fid] for j in range(REST + 1))

        def call_reads(fid: int, op: ir.Call[ir.Solved]) -> GlobalReads:
            result, target, arguments = op.result, op.target, op.arguments
            found: GlobalReads = frozenset()
            if isinstance(target, ir.Method):
                method = frozenset({names[target.name]}) if target.name in names else frozenset()
                found = indexed(fid, arguments.prefix[0], lambda: method, ir.IndexMode.LUA)
            if isinstance(target, ir.Direct):
                return found
            callees = Reached() if isinstance(target, ir.Builtin) \
                else self.callees.get((fid, result), Reached())
            if all(isinstance(callee, Fn) for callee in callees) and not isinstance(target, ir.Builtin) \
                    or not passed(fid, op):
                return found
            return EveryGlobal.EVERY

        def reads(fid: int, op: ir.Operation[ir.Solved]) -> GlobalReads:
            match op:
                case ir.LoadIndex(_, owner, key, mode):
                    return indexed(fid, owner, lambda: keyed(fid, key), mode)
                case ir.Call():
                    return call_reads(fid, op)
                case ir.IterationStep(_, start):
                    # a builtin's loop walks the table it was given, and any other calls the loop's function
                    if Table(GLOBALS) in value(fid, start):
                        return EveryGlobal.EVERY
                    return call_reads(fid, ir.step_call(self.starts[fid, start], op))
                case ir.Load() | ir.Store() | ir.Alias() | ir.Phi() | ir.Pick() | ir.Closure() | ir.StoreIndex() \
                        | ir.SetMetatable() | ir.Append() | ir.AppendResults() | ir.Retain() | ir.Line() \
                        | ir.Constant() | ir.Allocate():
                    return frozenset()
            if any(Table(GLOBALS) in value(fid, operand) for operand in ir.operands(op)):
                return EveryGlobal.EVERY
            return frozenset()
        return reads

    # ---- reading and writing tables ----

    def fixed_key(self, field_key: NodeId) -> bool:
        """Whether field_key's node is a constant's, which holds that one key however the solve goes on."""
        match self.keys[field_key]:
            case Const(values):
                return len(values) <= MEGAMORPHIC
            case V(function, value):
                return value in self.functions[function].constants
        return False

    def tables_and_keys(self, owner: NodeId, field_key: NodeId, react: Callable[[Batch, frozenset], None],
                        project: Callable[[AbstractValue], Keyed]):
        """Calls react with each batch of sites whose tables owner gains together and the keys field_key gains, as
        project tells them apart, once for each pair. An access can
        reach hundreds of tables with as many keys, so what it keeps is what it has seen of each rather than a
        reaction for every table. The tables a node gains come in the same batches for the many accesses the same
        values reach, so what reading or writing a key does to a batch is gathered once, for every access gaining
        it, rather than by each access for each table: once calls are merged (megamorphic), most of the cart's
        accesses reach most of its tables.
        Past MEGAMORPHIC constant strings an access uses any string, which every field answers to, so that one
        access isn't followed once per name the cart has; it does from the key that takes it past, once it has had
        a constant string. Before that it uses each name by itself, decided once the solve has nothing else to do,
        from every name it has then: a name used the moment it came would be used or not by how many came before
        it, which hangs on the order the solve takes its work in. A constant's key is the one name it ever has, and
        is used at once."""
        batches: list[Batch] = []
        named = False
        fixed = self.fixed_key(field_key)
        # every site has had these, which a site that came later had all of then
        sent: set[Keyed] = set()
        # the names waiting for the solve to rest
        waiting: set[Str] = set()

        def send(keys: Iterable[AbstractValue]) -> None:
            projected = frozenset(map(project, keys)) - sent
            if not projected:
                return
            sent.update(projected)
            for batch in tuple(batches):
                react(batch, projected)

        def decide() -> Optional[Callable[[], None]]:
            names = frozenset(waiting)
            waiting.clear()
            if self.bits_held(field_key).bit_count() > MEGAMORPHIC:
                return None
            return lambda: send(names)

        def tables(found: Batch) -> None:
            batches.append(found)
            if sent:
                react(found, frozenset(sent))

        def keys(new):
            nonlocal named
            named = named or any(isinstance(k, Str) for k in new)
            past = self.bits_held(field_key).bit_count() > MEGAMORPHIC
            names = [k for k in new if isinstance(k, Str)]
            if names and not fixed and not past:
                if not waiting:
                    self.at_rest.append(decide)
                waiting.update(names)
            send([k for k in new if not isinstance(k, Str) or fixed]
                 + ([Primitive.STRING] if past and named else []))
        self.watch(owner, _Sites(tables))
        self.watch(field_key, keys)

    def read(self, key: tuple, owner: NodeId, field_key: NodeId, result: NodeId, mode: ir.IndexMode):
        bounded = key in self.bounded

        def react(sites, keys):
            for k in keys:
                self.read_sites(key, sites, k, result, mode)
                # a bounded read asks __index for an element only of the tables it can miss one of (bounded_read)
                if mode == ir.IndexMode.LUA and not (bounded and _numbered(k)):
                    self.chain_calls(b"__index", key, sites, k, field_key, result)
        self.tables_and_keys(owner, field_key, react, _layout_key)
        if mode != ir.IndexMode.LUA:
            return

        # pico-8 gives nil for a position past either end of the string, which only a bounded key rules out
        bound = self.bounded.get(key)

        def characters(keys):
            self.add(self.nodes.normal_access[key], {Primitive.TRUE})
            # a string spelling a number is a position too
            positions = [k for k in keys if k in (Primitive.NUMBER, Primitive.STRING) or isinstance(k, Num)
                         or isinstance(k, Str) and reads_as_number(k.value)]
            if positions:
                self.add(result, STRING)
            if len(positions) < len(keys) or bound is None:
                self.add(result, NIL_VALUE)
        indexed = False

        def strings(new):
            nonlocal indexed
            found = [o for o in new if isinstance(o, Str) or o == Primitive.STRING]
            if not found:
                return
            if not indexed:
                indexed = True
                self.watch(field_key, characters)
            if bound is not None and not all(bound.within(len(o.value) if isinstance(o, Str) else None) for o in found):
                self.add(result, NIL_VALUE)
        self.watch(owner, strings)

    def read_sites(self, key: tuple, sites: Batch, k: Keyed, result: NodeId, mode: ir.IndexMode):
        self.add(self.nodes.normal_access[key], {Primitive.TRUE})
        k = _layout_key(k)
        if _numbered(k) and key in self.bounded:
            positions = self.bound_positions(key) if k == Primitive.NUMBER else None
            self.bounded_read(key, sites, k if positions is None else positions, result, mode)
            return
        self.edge(self.site_lookups(k, mode, sites), result)

    def site_lookups(self, k: Keyed, mode: ir.IndexMode, sites: Batch) -> NodeId:
        """What reading k from sites' tables gives, gathered once for the batch: from every escaped table, by name
        rather than by table (_EscapedReads)."""
        if isinstance(sites, EscapedTables):
            return self.escaped_lookup(k, mode)
        return self.batch_union(Batched(self.nodes.site_lookups, k, mode), sites,
                                lambda site: self.site_lookup(site, k, mode))

    def escaped_lookup(self, k: Keyed, mode: ir.IndexMode) -> NodeId:
        """What reading k from any escaped table gives (_EscapedReads)."""
        node, fresh = self.nodes.escaped_lookup.made_now((k, mode))
        if fresh:
            self.escaped_reads.read(k, mode, node)
        return node

    def chain_calls(self, name: bytes, key: tuple, sites: Batch, k: Keyed, field_key: NodeId, target: NodeId):
        """Calls, for the read (__index) or write (__newindex) of key with sites' tables under k, the functions
        name holds in the metatables along their chain of name tables, as far as those tables can miss k. Only these
        calls are the access's own: what the tables and those along their chain hold is read and written the same
        by every access (site_lookup, site_stored), which spares each pair of access and table all but this entry.
        target is what the read gives, or what the write stores."""
        # an access's keys and target are its own, and the tables it reaches mostly share their chains: gathered
        # for the access, each table along them joins its call once rather than again for every table whose chain
        # it is on
        functions, fresh = self.nodes.access_chain_functions.made_now((name, key))
        if fresh:
            # only once a function is there: most tables have none, and would build the call for nothing
            self.watch(functions, lambda _new: self.chain_call(name, key, functions, field_key, target))
        handlers = self.access_handlers(name)[key]
        # a table holding a constant string key isn't asked past: only a key it can miss goes on along its chain.
        # Any other key can always be missing
        if isinstance(k, Str) and isinstance(sites, EscapedTables):
            self.edge(self.escaped_chain_functions(name, k), functions)
            self.edge(self.escaped_chain_handlers(name, k), handlers)
            return
        if isinstance(k, Str):
            self.handled_union(Batched(self.nodes.keyed_chains_functions, name, k), sites, name,
                               lambda site: self.keyed_chain_functions(site, name, k), functions)
            self.handled_union(Batched(self.nodes.keyed_chains_handlers, name, k), sites, name,
                               lambda site: self.keyed_chain_handlers(site, name, k), handlers)
            return
        self.edge(self.batch_union(Batched(self.nodes.chains_functions, name), sites,
                                   lambda site: self.chain_functions(site, name)), functions)
        self.edge(self.batch_union(Batched(self.nodes.chains_handlers, name), sites,
                                   lambda site: self.chain_handlers(site, name)), handlers)

    def handled_union(self, family: BatchFamily, sites: Batch, name: bytes,
                      member: Callable[[int], NodeId], target: NodeId) -> None:
        """target takes what member's node of each of sites holds, as batch_union gathers it, each site's once its
        metatables can hold something under name (when_handled): member's node of a key along site's chain of name
        tables holds nothing until then, and most sites never have a metatable."""
        if isinstance(sites, EscapedTables):
            node, fresh = family(sites)
            if fresh:
                self.each_escaped(lambda batch: self.handled_union(family, batch, name, member, node))
            self.edge(node, target)
            return
        if len(sites) == 1:
            (site,) = sites
            self.when_handled(site, name, (member, target))
            return
        node, fresh = family(sites)
        if fresh:
            joining = (member, node)
            for site in sorted(sites):
                self.when_handled(site, name, joining)
        self.edge(node, target)

    def when_handled(self, site: int, name: bytes, then: _Waiting) -> None:
        """Calls then once site's metatables can hold something under name, which the nodes of each key along its
        chain of name tables wait for, rather than each key building them for a site that never has a metatable."""
        waiting = self.handled_waiting.get((site, name), [])
        if waiting is None:
            self.now_handled(site, then)
            return
        waiting.append(then)
        if (site, name) in self.handled_waiting:
            return
        self.handled_waiting[site, name] = waiting

        def gained(_new: int) -> None:
            found = self.handled_waiting[site, name]
            if found is None:
                return
            self.handled_waiting[site, name] = None
            for each in found:
                self.now_handled(site, each)
        self.watch(self.handlers(site, name), _Bits(gained))

    def now_handled(self, site: int, then: _Waiting) -> None:
        if isinstance(then, tuple):
            member, node = then
            self.edge(member(site), node)
            return
        then()

    def chain_call(self, name: bytes, key: tuple, functions: NodeId, field_key: NodeId, target: NodeId):
        if not self.once(("chain call", name, key)):
            return
        if name == b"__index":
            self.edge(self.index_call(key, functions, field_key), target)
            return
        written = self.nodes.written_keys[key]
        self.edge_without(field_key, written, NIL_VALUE)
        self.newindex_call(key, functions, written, target)

    def chain_functions(self, site: int, name: bytes) -> NodeId:
        """The tables along site's chain of name tables (__index or __newindex), its own included, whose name can
        be a function."""
        node, fresh = self.nodes.chain_functions.made_now((site, name))
        if fresh:
            self.handled_tables(self.chain(site, name), name, node)
        return node

    def chain(self, site: int, name: bytes) -> NodeId:
        """The tables along site's chain of name tables (__index or __newindex), its own included."""
        chain, fresh = self.nodes.chain.made_now((site, name))
        if not fresh:
            return chain
        self.add(chain, {Table(site)})
        self.each_batch(self.handlers(site, name), lambda handlers: self.edge(self.chains(name, handlers), chain))
        return chain

    def chains(self, name: bytes, sites: Batch) -> NodeId:
        """chain of each of sites, gathered once for the batch. Each escaped table's chain holds it, so theirs
        together hold every escaped table, as the bit of them."""
        node = self.batch_union(Batched(self.nodes.chains, name), sites, lambda site: self.chain(site, name))
        if isinstance(sites, EscapedTables):
            self.add_bits(node, self.escaped_tables_bit)
        return node

    def keyed_chain(self, site: int, name: bytes, k: Str) -> NodeId:
        """The tables along site's chain of name tables an access of k goes through: site's own once they can miss
        k, and from each of those on, those its metatables hold under name the same way."""
        chain, fresh = self.nodes.keyed_chain.made_now((site, name, k))
        if fresh:
            self.when_missing(site, k, lambda: self.keyed_chain_step(site, name, k, chain))
        return chain

    def keyed_chain_step(self, site: int, name: bytes, k: Str, chain: NodeId) -> None:
        self.add(chain, {Table(site)})
        self.each_batch(self.handlers(site, name), lambda handlers: self.edge(self.keyed_chains(name, k, handlers), chain))

    def keyed_chains(self, name: bytes, k: Str, sites: Batch) -> NodeId:
        """keyed_chain of each of sites, gathered once for the batch."""
        if isinstance(sites, EscapedTables):
            return self.escaped_keyed_chain(name, k)
        return self.batch_union(Batched(self.nodes.keyed_chains, name, k), sites,
                                lambda site: self.keyed_chain(site, name, k))

    def keyed_chains_handlers(self, name: bytes, k: Str, sites: Batch) -> NodeId:
        """keyed_chain_handlers of each of sites, gathered once for the batch."""
        if isinstance(sites, EscapedTables):
            return self.escaped_chain_handlers(name, k)
        return self.batch_union(Batched(self.nodes.keyed_chains_handlers, name, k), sites,
                                lambda site: self.keyed_chain_handlers(site, name, k))

    def escaped_misses(self) -> NodeId:
        """True once every escaped table, and every one to escape, can miss every constant string key: a write
        into the escaped tables under a computed string key can store nil, which each of them holds under any string
        from then on."""
        return self.nodes.escaped_misses()

    def when_escaped_miss(self, key: tuple[object, ...], shared: Callable[[], None],
                          each: Callable[[], None]) -> None:
        """Calls shared once every escaped table can miss every constant string key (escaped_misses), or each if the
        solve comes to rest first. What a key's chain through every escaped table does is then the same for each of
        them, and shared does it once for all of them, for every name, rather than once for each table and name as
        each does: a cart whose tables can be any escaped table's metatable has every escaped table along the chain
        of every other. Either gives the same; shared only waits for what makes it hold."""
        if not self.once(("escaped miss", key)):
            return
        decided = False

        def decide(choice: Callable[[], None]) -> None:
            nonlocal decided
            if not decided:
                decided = True
                choice()
        self.watch(self.escaped_misses(), _Bits(lambda _new: decide(shared)))
        self.at_rest.append(lambda: None if decided else lambda: decide(each))

    def escaped_handlers(self, name: bytes) -> NodeId:
        """What the metatables of every escaped table hold under name."""
        return self.batch_union(Batched(self.nodes.escaped_handlers, name), EscapedTables.ALL,
                                lambda site: self.handlers(site, name))

    def escaped_handled(self, name: bytes) -> NodeId:
        """The escaped tables whose metatables can hold something under name."""
        node, fresh = self.nodes.escaped_handled.made_now(name)
        if fresh:
            def handled(batch: frozenset[int]) -> None:
                for site in sorted(batch):
                    self.when_handled(site, name, lambda site=site: self.add(node, {Table(site)}))
            self.each_escaped(handled)
        return node

    def escaped_keyed_chain(self, name: bytes, k: Str) -> NodeId:
        """keyed_chain of every escaped table: once each can miss k, each is along it, and so is the keyed chain of
        every table their metatables hold under name."""
        node = self.nodes.escaped_keyed_chain[name, k]

        def shared() -> None:
            self.add_bits(node, self.escaped_tables_bit)
            self.each_batch(self.escaped_handlers(name), lambda handlers: self.edge(
                self.keyed_chains(name, k, handlers), node))
        self.when_escaped_miss(("chain", name, k), shared, lambda: self.edge(self.batch_union(
            Batched(self.nodes.keyed_chains, name, k), EscapedTables.ALL, lambda site: self.keyed_chain(site, name, k)),
            node))
        return node

    def escaped_chain_handlers(self, name: bytes, k: Str) -> NodeId:
        """keyed_chain_handlers of every escaped table, as escaped_keyed_chain."""
        node = self.nodes.escaped_keyed_chain_handlers[name, k]

        def shared() -> None:
            handlers = self.escaped_handlers(name)
            self.edge(handlers, node)
            self.each_batch(handlers, lambda tables: self.edge(self.keyed_chains_handlers(name, k, tables), node))
        self.when_escaped_miss(("handlers", name, k), shared, lambda: self.handled_union(
            Batched(self.nodes.keyed_chains_handlers, name, k), EscapedTables.ALL, name,
            lambda site: self.keyed_chain_handlers(site, name, k), node))
        return node

    def escaped_chain_functions(self, name: bytes, k: Str) -> NodeId:
        """keyed_chain_functions of every escaped table whose metatables can hold something under name, as
        escaped_keyed_chain."""
        node = self.nodes.escaped_keyed_chain_functions[name, k]

        def shared() -> None:
            chain = self.nodes.escaped_handled_chain[name, k]
            self.edge(self.escaped_handled(name), chain)
            self.each_batch(self.escaped_handlers(name), lambda handlers: self.edge(
                self.keyed_chains(name, k, handlers), chain))
            self.handled_tables(chain, name, node)
        self.when_escaped_miss(("functions", name, k), shared, lambda: self.handled_union(
            Batched(self.nodes.keyed_chains_functions, name, k), EscapedTables.ALL, name,
            lambda site: self.keyed_chain_functions(site, name, k), node))
        return node

    def keyed_chain_functions(self, site: int, name: bytes, k: Str) -> NodeId:
        """The tables along keyed_chain whose name can be a function."""
        node, fresh = self.nodes.keyed_chain_functions.made_now((site, name, k))
        if fresh:
            self.handled_tables(self.keyed_chain(site, name, k), name, node)
        return node

    def keyed_chain_handlers(self, site: int, name: bytes, k: Str) -> NodeId:
        """What the tables along keyed_chain hold under name in their metatables."""
        node, fresh = self.nodes.keyed_chain_handlers.made_now((site, name, k))
        if fresh:
            self.when_missing(site, k, lambda: self.keyed_handlers_step(site, name, k, node))
        return node

    def keyed_handlers_step(self, site: int, name: bytes, k: Str, node: NodeId) -> None:
        handlers = self.handlers(site, name)
        self.edge(handlers, node)
        self.each_batch(handlers, lambda tables: self.edge(self.keyed_chains_handlers(name, k, tables), node))

    def when_missing(self, site: int, k: Str, then: Callable[[], None]) -> None:
        """Calls then once site's tables can miss k, when what reading k from them finds can be nil."""
        self.watch(self.misses(site, k), lambda _new: then())

    def misses(self, site: int, k: Str) -> NodeId:
        """Whether site's tables can miss k, gained once: every read and write of k along a chain through them waits
        on it, and what they hold under k can gain many values."""
        node, fresh = self.nodes.misses.made_now((site, k))
        if fresh:
            self.watch(self.site_slots(site, k), _Nil(lambda: self.add(node, {Primitive.TRUE})))
        return node

    def chain_handlers(self, site: int, name: bytes) -> NodeId:
        """Every value the tables along site's chain of name tables hold under name in their metatables, which an
        access calls those of that are functions with."""
        node, fresh = self.nodes.chain_handlers.made_now((site, name))
        if not fresh:
            return node
        handlers = self.handlers(site, name)
        self.edge(handlers, node)
        self.each_batch(handlers, lambda tables: self.edge(
            self.batch_union(Batched(self.nodes.chains_handlers, name), tables,
                             lambda handler: self.chain_handlers(handler, name)), node))
        return node

    def handled_tables(self, tables: NodeId, name: bytes, target: NodeId) -> None:
        """target gets the tables among tables, which hold tables along chains of name tables, whose name can be a
        function. Which tables those are is found once for every chain: most chains share most of their tables with
        many others, and a node of each chain's own for each batch of tables it gains is rarely another chain's."""
        chained = self.nodes.chained[name]
        handled = self.nodes.functions_handled[name]
        self.edge(tables, chained)
        if self.once(("chained", name)):
            self.each_table(chained, lambda site: self.watch(self.handlers(site, name), lambda new: self.add(
                handled, {Table(site)}) if any(_functions(f) for f in new) else None))
            # every escaped table's metatables hold what the calls of setmetatable given all of them install, so
            # once one of those can hold a function under name, every escaped table is handled, which the bit of
            # escaped tables says for all of them: what meets it along a chain holding the bit is the bit, rather
            # than each chain's own copy of every escaped table
            self.each_batch(self.nodes.escaped_metatables(), lambda metatables: self.watch(
                self.metatables_handlers(metatables, name), lambda new: self.add_bits(
                    handled, self.escaped_tables_bit) if any(_functions(f) for f in new) else None))
        self.edge_meet(tables, handled, target)

    def index_call(self, key: tuple, tables: NodeId, keys: NodeId) -> NodeId:
        """What the __index functions of the tables an access reads give it, called with tables, those along the
        chains of the tables it reads whose __index can be a function, and any of keys. They are one call of the
        access, as a call site is of its callees, whose functions those of every table join (chain_handlers): told
        apart by table as well, an access that can read many tables would call each function once for every one."""
        bundle = ("index", key)
        results = self.nodes.index_results[key]
        if not self.once(("index call", key, tables, keys)):
            return results
        called = self.nodes.index_tables[key]
        self.edge(tables, called)
        self.values_bundle(bundle, [called, keys])
        if self.once(("index call", key)):
            self.invoke_each(bundle, self.nodes.index_handlers[key],
                             self.positions(("vals",) + bundle), bundle, FUN, METAMETHODS_MEGAMORPHIC)
            self.edge(self.pos(bundle, 0), results)
        # what reading each key gives from the tables, gathered for the type summaries, includes it (_finish)
        self.index_summaries.append((tables, keys, results))
        return results

    def newindex_call(self, key: tuple, tables: NodeId, keys: NodeId, values: NodeId):
        """Passes what an access writes with keys to the __newindex functions of tables, those it writes whose
        __newindex can be a function, as one call of the access (index_call)."""
        if not self.once(("newindex call", key, tables, keys, values)):
            return
        bundle = ("newindex", key)
        called = self.nodes.newindex_tables[key]
        self.edge(tables, called)
        self.values_bundle(bundle, [called, keys, values])
        if self.once(("newindex call", key)):
            self.invoke_each(bundle, self.nodes.newindex_handlers[key],
                             self.positions(("vals",) + bundle), bundle, FUN, METAMETHODS_MEGAMORPHIC)

    def site_lookup(self, site: int, k: Keyed, mode: ir.IndexMode) -> NodeId:
        """What reading k from site's tables gives at any access but a bounded one, following __index tables."""
        node, fresh = self.nodes.site_lookup.made_now((site, k, mode))
        if not fresh:
            return node
        self.edge(node, self.nodes.lookup[site, k, mode])
        if mode != ir.IndexMode.LUA:
            self.edge(self.site_slots(site, k), node)
            return node
        # what the table holds itself, and what reading each of its __index tables gives: a table missing k gives
        # nil only where the chain can end at it, and past it the read goes on to its __index table. When every
        # table's __index can be every other table, the reads of k from them are one cycle, which the solve
        # merges into one node (collapse_cycles), where a read of each table joining what each table along its
        # chain holds would keep an edge for each pair of them for each key.
        if not self.chain_merged(site, b"__index"):
            self.edge(self.chain_member(site, k), node)

        def follow() -> None:
            self.follow_chain(site, b"__index", lambda handlers: self.edge(self.site_lookups(k, mode, handlers), node),
                              lambda: self.join(node, self.merged_lookup(k, mode), Flow.INTO))
        # a table holding a constant string key gives what it holds, and only one that can miss it asks __index
        if isinstance(k, Str):
            self.when_handled(site, b"__index", lambda: self.when_missing(site, k, follow))
        else:
            follow()
        return node

    def chain_merged(self, site: int, name: bytes) -> bool:
        """Whether site's chain of name tables has merged (follow_chain), past which what reading or writing along
        it does at site's own tables is what it does at every merged chain's."""
        following = self.chain_followers.get((site, name))
        return following is not None and following.merged

    def join(self, node: NodeId, merged: NodeId, flow: Flow):
        """Makes node, a read or write along a chain that merged, one with what reading or writing the key along
        every merged chain does: it gains all that does, and holds and gives no more, as every table along its chain
        is along theirs. Each table along a merged chain would otherwise hold a node of every value the cart has for
        each key read or written with it. A node merged with others on a cycle (collapse_cycles) stands for nodes
        that hold more, a table's field say, so it only takes from (a read) or gives to (a write) what merged
        does, as flow tells."""
        if self.representative[node] != node or node in self.merged_heads:
            if flow == Flow.INTO:
                self.edge(merged, node)
            else:
                self.edge(node, merged)
            return
        merged = self.find(merged)
        if node != merged:
            self.merge([merged, node])

    def chain_member(self, site: int, k: Keyed) -> NodeId:
        """What a read of k going along a chain of __index tables finds at site's tables: what they hold but nil, and
        nil where the chain can end at them. It's the same whichever read's chain they are on, and a cart whose
        every table's __index can be every other has as many reads on each table's chain as it has tables."""
        node, fresh = self.nodes.chain_member.made_now((site, k))
        if fresh:
            self.edge_without(self.site_slots(site, k), node, NIL_VALUE)
            self.missing_ends(site, k, node)
        return node

    def missing_ends(self, site: int, k: Keyed, node: NodeId):
        """Adds nil to node once site's tables can miss k and a read of them can stop there: when a table can be
        without a metatable, or have one whose __index is nil. An __index function gives what the access calls it
        for, and an __index table is read on along the chain."""
        def missed() -> None:
            if self.once(("missed", site, k, node)):
                self.edge(self.chain_end(site), node)
        if self.once(("missing", site, k, node)):
            self.watch(self.site_slots(site, k), _Nil(missed))

    def chain_end(self, site: int) -> NodeId:
        """Nil once a read missing its key in site's tables can stop there (missing_ends). It's the same for every
        key, so each key's read joins it rather than watching site's metatables on its own."""
        node, fresh = self.nodes.chain_end.made_now(site)
        if not fresh:
            return node
        self.edge(self.absence.unmetatabled(site), node)
        metatables = self.metatable(site)
        self.watch(metatables, _Nil(lambda: self.add(node, NIL_VALUE)))
        self.each_batch(metatables, lambda metas: self.edge(
            self.batch_union(Batched(self.nodes.unhandleds), metas, self.unhandled), node))
        return node

    def unhandled(self, meta: int) -> NodeId:
        """Nil once the __index of meta's tables, as metatables, can be nil."""
        node, fresh = self.nodes.unhandled.made_now(meta)
        if fresh:
            self.watch(self.site_slots(meta, Str(b"__index")), _Nil(lambda: self.add(node, NIL_VALUE)))
        return node

    def merged_lookup(self, k: Keyed, mode: ir.IndexMode) -> NodeId:
        """What reading k from the tables of every merged chain of __index tables (follow_chain) gives."""
        node, fresh = self.nodes.merged_lookup.made_now((k, mode))
        if fresh:
            self.each_table(self.nodes.merged_chain[b"__index"], lambda c: self.merged_table(c, k, mode, node))
        return node

    def merged_table(self, site: int, k: Keyed, mode: ir.IndexMode, node: NodeId) -> None:
        """node, what reading k along the merged chains gives, takes what site's tables, along them, hold under k.
        The escaped tables' are joined for all of them (_EscapedReads), and each table's own lookup is made for its
        fact (_published), but an escaped table's that reads of every escaped table take."""
        escaped = self.escaped_reads.merged_chain(site, k)
        if escaped is None:
            self.edge(self.site_slots(site, k), node)
        else:
            self.edge(escaped, node)
            if (k, mode) in self.nodes.escaped_lookup:
                return
        self.site_lookup(site, k, mode)

    def follow_chain(self, site: int, name: bytes, follow: Callable[[Batch], None],
                     merged: Callable[[], None]):
        """Calls follow with each batch of tables site's metatables hold under name, which a read or write of a key
        goes on to, or once there are more than MEGAMORPHIC tables along site's chain of name tables, merges the
        chain with every other such chain and calls merged instead: a chain that long is every table's metatable
        answering name with every other table, and the accesses of each key of each of them following each would
        grow with the cube of the cart's tables."""
        # whether the chain merges depends on the chain alone, and its tables' metatables are the same for every
        # key, so every key read or written along it shares one count of its constructors and one watcher of each,
        # which a key joining later catches up with
        following = self.chain_followers.get((site, name))
        if following is not None:
            following.followers.append((follow, merged))
            if following.merged:
                merged()
                return
            # through the worklist rather than now, as watch does: following a batch reads along each of its tables'
            # chains in turn, which catch up the same way, and would otherwise nest as deep as the longest chain
            for batch in reversed(following.seen):
                def catch_up(_new: frozenset[AbstractValue], batch: Batch = batch) -> None:
                    follow(batch)
                self.reactions.append((catch_up, self.bits({Primitive.TRUE})))
            return
        following = self.chain_followers[site, name] = _ChainFollowers([(follow, merged)])
        chain = self.chain(site, name)

        def counted(sites: Iterable[int]) -> bool:
            """Counts the constructors of sites, along the chain, and merges it once they're too many."""
            following.constructors.update(self.constructors.get(c, c) for c in sites)
            if len(following.constructors) <= MEGAMORPHIC:
                return False
            following.merged = True
            self.edge(chain, self.nodes.merged_chain[name])
            for _, merge in tuple(following.followers):
                merge()
            return True

        def escaped(batch: frozenset[int]) -> None:
            if not following.merged:
                counted(batch)

        def tables(batch: Batch) -> None:
            if following.merged:
                return
            # a chain holding the bit of escaped tables has each of them along it, those to escape too
            if isinstance(batch, EscapedTables):
                self.each_escaped(escaped)
                return
            counted(batch)

        def handlers(batch: Batch) -> None:
            if following.merged:
                return
            # the metatables' tables are along the chain too, and when they're too many already the chain merges
            # before they're followed, rather than as the chain catches up with them
            if counted(self.bits_table_sites(self.escaped_values(self.escaped_tables_bit))
                       if isinstance(batch, EscapedTables) else batch):
                return
            # a key joining while these are followed catches up with them from seen, and isn't among those followed
            following.seen.append(batch)
            for go_on, _ in tuple(following.followers):
                go_on(batch)
        self.each_batch(chain, tables)
        self.each_batch(self.handlers(site, name), handlers)

    def site_slots(self, site: int, k: Keyed) -> NodeId:
        """What reading k from site's tables finds in them, a missing element's nil included."""
        node, fresh = self.nodes.site_slots.made_now((site, k))
        if fresh:
            self.slots_read(node, site, k)
            if _numbered(k):
                self.add(node, NIL_VALUE)
        return node

    def slots_read(self, node: NodeId, site: int, k: Keyed):
        """What reading k finds in site's tables themselves, but for a missing element's nil."""
        if site == GLOBALS:
            self.add(node, self.builtin_globals(k))
        match k:
            case Str(name):
                self.edge(self.field(site, name), node)
                self.edge(self.strings(site), node)
                # a builtin is in its global from the start, so the global is nil only where the cart puts nil
                if site != GLOBALS or not self.is_builtin(name.decode("latin1")):
                    self.edge(self.absence.absent(site, name), node)
            case Primitive.NUMBER:
                self.edge(self.elements(site), node)
            case Positions(keys):
                for position in keys:
                    self.edge(self.position(site, position), node)
            case Primitive.STRING:
                self.edge(self.nodes.fields[site], node)
                self.edge(self.strings(site), node)
                self.add(node, NIL_VALUE)
            case _:
                self.edge(self.others(site), node)
                self.add(node, NIL_VALUE)

    def builtin_globals(self, k: Keyed) -> set[AbstractValue]:
        """What the global table holds under k before the cart assigns it."""
        # the builtins are globals too, though nothing in the cart assigns them
        names = [k.value.decode("latin1")] if isinstance(k, Str) else self.facts if k == Primitive.STRING else []
        # and so are the glyphs, holding their buttons and patterns until the cart assigns them
        glyphs = [k.value] if isinstance(k, Str) else list(GLYPH_KEYS) if k == Primitive.STRING else []
        return {Native(name) for name in names if self.is_builtin(name)} \
            | {constant(GLYPH_KEYS[key]) for key in glyphs if key in GLYPH_KEYS}

    def bound_positions(self, key: tuple[object, ...]) -> Optional[Positions]:
        """The positions an access's bound holds its key to, if the bound is constant and every key it visits is
        one: a numeric for's variable over a few known integers, and sums and products of it with constants."""
        bound = self.bounded.get(key)
        if bound is None or key in self.lapsed or not bound.constant():
            return None
        low, high = bound.low.offset, bound.high.offset
        if low > high or low < 0 or high > POSITION_KEYS:
            return None
        keys = range(high, low - 1, -bound.stride) if bound.from_high else range(low, high + 1, bound.stride)
        return Positions(tuple(sorted(keys)))

    def bounded_read(self, key: tuple, sites: Batch, k: Keyed, result: NodeId, mode: ir.IndexMode):
        """What a bounded read of an element from sites' tables gives at this access, following __index chains, into
        result. What the access's __index calls give comes in once any table it reads asks a function, and the
        functions along the chains of all of them are gathered for the access: an access reading many tables would
        otherwise keep a node and its watchers for each, holding what every one of them can find."""
        bound = self.bounded[key].range()
        self.edge(self.batch_union(Batched(self.nodes.bounded_lookups, bound, k, mode), sites,
                                   lambda site: self.bounded_lookup(bound, site, k, mode)), result)
        if mode != ir.IndexMode.LUA:
            return
        read_keys = self.nodes.read_keys[key]
        self.add(read_keys, {Primitive.NUMBER if isinstance(k, Positions) else k})
        functions = self.nodes.bounded_chain_functions[key]
        asked, fresh = self.nodes.bounded_asking_functions.made_now(key)
        if fresh:
            # the access calls the __index functions along the chains, though only a miss of every table up to one
            # gives what it gives; only once a function is there: most tables have none, and would build the call
            # for nothing
            self.watch(functions, lambda _new: self.index_call(key, functions, read_keys))
            results = self.nodes.index_results[key]
            self.watch(asked, lambda _new: self.edge(results, result))
        self.edge(self.batch_union(Batched(self.nodes.chains_functions, b"__index"), sites,
                                   lambda site: self.chain_functions(site, b"__index")), functions)
        self.edge(self.batch_union(Batched(self.nodes.chains_handlers, b"__index"), sites,
                                   lambda site: self.chain_handlers(site, b"__index")),
                  self.nodes.index_handlers[key])
        self.edge(self.batch_union(Batched(self.nodes.askings_functions, bound), sites,
                                   lambda site: self.asking_functions(bound, site)), asked)

    def asking_functions(self, bound: Range, site: int) -> NodeId:
        """True once a read of an element bound holds for can ask __index of a table whose __index can be a
        function, from site's tables on: a table it misses an element of, after missing one in each table before it
        along the chain. Every access of the same range from site's tables shares it. The access only asks whether
        there is one, so that is all the node holds rather than those tables, which are every escaped table for each
        site and range once every escaped table's __index can be every other."""
        node, fresh = self.nodes.asking_functions.made_now((bound, site))
        if not fresh:
            return node

        def functions(new: int) -> None:
            # the bit of escaped functions stands for at least one
            if new & (self.kind_bits[FUN] | self.top_bit.get(FUN, 0)):
                self.add(node, {Primitive.TRUE})

        def missed(_new: frozenset[AbstractValue]) -> None:
            handlers = self.handlers(site, b"__index")
            self.watch(handlers, _Tops(functions))
            self.each_batch(handlers, lambda tables: self.edge(self.batch_union(
                Batched(self.nodes.askings_functions, bound), tables, lambda table: self.asking_functions(bound, table)),
                node))
        self.watch(self.missing(bound, site), missed)
        return node

    def bounded_lookup(self, bound: Range, site: int, k: Keyed, mode: ir.IndexMode) -> NodeId:
        """What a read of an element bound holds for finds from site's tables, following __index tables, but for
        what __index functions give. Every access of the same range shares it: told apart, each would follow the
        chains again, which become one cycle when every table's __index can be every other table."""
        node, fresh = self.nodes.bounded_lookup.made_now((bound, site, k, mode))
        if not fresh:
            return node
        self.edge(node, self.nodes.lookup[site, k, mode])
        self.slots_read(node, site, k)
        missing = self.missing(bound, site)
        self.watch(missing, lambda _new: self.add(node, NIL_VALUE))
        if mode == ir.IndexMode.LUA:
            # a read that finds its element never asks __index, so what that gives waits on a miss
            asked = self.nodes.bounded_asked[bound, site, k, mode]
            self.watch(missing, lambda _new: self.edge(asked, node))
            # a table there is where the read goes on
            self.each_batch(self.handlers(site, b"__index"), lambda handlers: self.edge(self.batch_union(
                Batched(self.nodes.bounded_lookups, bound, k, mode), handlers,
                lambda handler: self.bounded_lookup(bound, handler, k, mode)), asked))
        return node

    def within(self, site: int, bound: Range) -> bool:
        """Whether a read the bound holds for finds an element in every table of site: one built at a known length
        with no holes, as no element can be nil, which nothing writes number keys to or gives a __len, at every
        length it can have."""
        if site not in self.dense_sites:
            return False
        return ArrayFacts(not self.bits_held(self.resized(site)), bool(self.bits_held(self.handlers(site, b"__len"))),
                          bool(self.bits_held(self.elements(site)) & self.bits(NIL_VALUE)),
                          self.held(self.nodes.lengths[site])).within(bound)

    def unpacked_at_positions(self, out: list[NodeId], unpacked: NodeId, site: int) -> None:
        """unpack(t) gives each of out's first positions what site's tables hold at it, and its last every element:
        gathered first, as every other table's are."""
        for j in range(REST):
            self.edge(self.position(site, j + 1), out[j])
        self.edge(self.elements(site), unpacked)
        self.edge(unpacked, out[REST])

    def unpacked_missing(self, position: Range, target: NodeId, site: int) -> None:
        """target is nil once site's tables can miss the element at position."""
        self.watch(self.missing(position, site), _Bits(lambda _new: self.add_bits(target, self.nil_bit or self.bits(NIL_VALUE))))

    def missing(self, bound: Range, site: int) -> NodeId:
        """Whether a read the bound holds for can miss an element of site's tables, as soon as within() no longer
        holds; it only ever stops holding, as what it asks of only grows."""
        node, fresh = self.nodes.missing.made_now((bound, site))
        if not fresh:
            return node

        def check(_new: int) -> None:
            if not self.bits_held(node) and not self.within(site, bound):
                self.add(node, {Primitive.TRUE})
        # within asks of the escaped values a node holds no more than the bit of their kind tells, so the watchers
        # aren't told each of them, as every site and range the escaped tables are read with would be
        for watched in (self.resized(site), self.handlers(site, b"__len"), self.nodes.lengths[site],
                        self.elements(site)):
            self.watch(watched, _Tops(check))
        check(0)
        return node

    def take_bound(self, function: Context, at: ir.Value | int, key: tuple, lapse: Callable[[], None]):
        """Takes the access's bound where it holds: one that a generic for's key gives holds while the loop is found
        to be the builtin's it needs in this context, and once it's found to be anything else lapse adds what the
        access does without the bound."""
        found = self.bounds.get((function.function, at))
        if found is None:
            return
        walks = [(self.loop_walks(function, loop), frozenset({Walking(kind)}))
                 for loop, kind in self.bound_conditions.get((function.function, at), ())]
        if any(self.held(node) != walk for node, walk in walks):
            return
        self.bounded[key] = found

        def check(_new):
            if any(self.held(node) != walk for node, walk in walks) and self.once(("lapsed", key)):
                self.lapsed.add(key)
                lapse()
        for node, _ in walks:
            self.watch(node, check)

    def lapse_read(self, key: tuple, owner: NodeId, field_key: NodeId, result: NodeId, mode: ir.IndexMode):
        """What a read whose bound lapsed does without it: asks __index, and finds nil past the end of its tables
        and of strings."""
        def react(sites, keys):
            for k in keys:
                if mode == ir.IndexMode.LUA:
                    self.chain_calls(b"__index", key, sites, k, field_key, result)
                if _numbered(k):
                    self.edge(self.batch_union(Batched(self.nodes.site_lookups, k, mode), sites,
                                               partial(self.site_lookup, k=k, mode=mode)), result)
        self.tables_and_keys(owner, field_key, react, _layout_key)
        if mode == ir.IndexMode.LUA:
            self.watch(owner, lambda new: self.add(result, NIL_VALUE)
                       if any(isinstance(o, Str) or o == Primitive.STRING for o in new) else None)

    def resized(self, site: int) -> NodeId:
        """Whether anything writes number keys to site's tables after they're built, or a builtin changes their
        elements."""
        return self.nodes.resized[site]

    def scattered(self, site: int) -> NodeId:
        """ValueFlow.scattered"""
        return self.nodes.scattered[site]

    def stores_at_end(self, function: int, op: ir.StoreIndex[ir.Solved]) -> bool:
        found = self.end_store_ops.get(function)
        if found is None:
            lowered = self.functions[function]
            found = self.end_store_ops[function] = length_stores(lowered) | trailing_elements(lowered)
        return id(op) in found

    def resize(self, site: int, ends: NumberStore):
        """A write that may change the length of site's tables: past their end unless it's at the end."""
        self.add(self.resized(site), {Primitive.TRUE})
        if ends == NumberStore.ANYWHERE:
            self.add(self.scattered(site), {Primitive.TRUE})

    def holes_with_nil(self, node: NodeId, site: int):
        """What node holds is written to elements of site's tables anywhere but at their end: a nil leaves a hole."""
        self.watch(node, lambda new: self.add(self.scattered(site), {Primitive.TRUE}) if Primitive.NIL in new else None)

    def write(self, key: tuple, owner: NodeId, field_key: NodeId, value: NodeId, mode: ir.IndexMode):
        def react(sites, keys):
            for k in keys:
                if mode == ir.IndexMode.LUA:
                    self.chain_calls(b"__newindex", key, sites, k, field_key, value)
                self.store_sites(key, sites, k, value, mode)
        self.tables_and_keys(owner, field_key, react, _number_key)

    def entry_step(self, function: int, key: ir.Value, value: ir.Value) -> Optional[ir.Value]:
        """The generic for step whose key and value a write's key and value surely are, the step's two values of
        one entry, through the variables the loop gave them."""
        assert isinstance(function, Context)
        picks = []
        for operand in (key, value):
            loaded = self.load_bindings.get((function, operand))
            picks.append(self.entry_picks.get(self.v(function, operand) if loaded is None else loaded[1]))
        found, given = picks
        if found is None or given is None or found.step != given.step:
            return None
        if found.part != EntryPart.KEY or given.part != EntryPart.VALUE:
            return None
        return found.step

    def copy_entries(self, key: tuple[object, ...], function: Context, step: ir.Value, owner: NodeId, field_key: NodeId,
                     value: NodeId, mode: ir.IndexMode) -> None:
        """A write of a key with its value, both of the entry a pairs or next walk gives at one step, which copies
        the walked tables' entries into those it writes: each name gets what the walked tables hold under it, rather
        than every value under every name. Where the loop can be anything else, a __pairs's say, its key and value
        aren't one entry, and it writes as any write does."""
        lowered = self.functions[function]
        ops = self.step_ops.get(lowered.index)
        if ops is None:
            ops = self.step_ops[lowered.index] = {op.result: op for block in lowered.blocks for op in block.operations
                                                  if isinstance(op, ir.IterationStep)}
        start = self.starts[lowered.index, ops[step].start]
        copy = _Copy()

        # an access stores one node under number keys (stored_numbers), the copy's elements, which a write of the
        # value under any key then joins, as the elements are some of what the value is
        def uncorrelated() -> None:
            if not copy.widened:
                copy.widened = True
                copied = self.nodes.copied_elements[key]
                self.edge(value, copied)
                self.write(key, owner, field_key, copied, mode)

        def walks(new: frozenset[AbstractValue]) -> None:
            if any(not isinstance(walk, Walking) or walk.kind is None or walk.kind.visit != ir.Visit.ENTRIES
                   for walk in new):
                uncorrelated()

        def custom(new: frozenset[AbstractValue]) -> None:
            if any(map(_callable, new)):
                uncorrelated()
        self.watch(self.loop_walks(function, ops[step].loop), walks)
        stepped = self.ran_in(function, self.function_layout(lowered)[1][step])
        self.watch(self.nodes.custom_handlers[("custom", stepped, step)], custom)

        # the access's own call of __newindex takes any of its keys with any of its values, as a write's does
        def keyed(sites: Batch, keys: frozenset[Keyed]) -> None:
            if mode != ir.IndexMode.LUA:
                return
            for k in keys:
                self.chain_calls(b"__newindex", key, sites, k, field_key, value)
        self.tables_and_keys(owner, field_key, keyed, _number_key)

        # walking or writing past MEGAMORPHIC tables, one write of any of the walked tables' keys with any of their
        # values, as past MEGAMORPHIC callees (invoke_each), so that a copy isn't followed once for each table it
        # walks, each it writes and each name they have
        def bounded(sources: int, written: int) -> bool:
            if sources > MEGAMORPHIC or written > MEGAMORPHIC:
                uncorrelated()
            return not copy.widened

        def walked(site: int) -> None:
            if not bounded(len(copy.sources) + 1, copy.written):
                return
            copy.sources.append(site)

            def keys(new: frozenset[AbstractValue]) -> None:
                self.copied_keys(key, copy, site, new, mode)
            self.watch(self.table_keys(site), keys)
            for batch in tuple(copy.batches):
                self.copy_tables(key, copy, site, batch, mode)

        def written(batch: frozenset[int]) -> None:
            if not bounded(len(copy.sources), copy.written + len(batch)):
                return
            copy.batches.append(batch)
            copy.written += len(batch)
            self.add(self.nodes.normal_access[key], {Primitive.TRUE})
            if GLOBALS in batch and copy.names:
                self.record_write(key, frozenset(copy.names))
            if copy.numbered:
                self.stored_numbers(key, batch, mode, self.nodes.copied_elements[key], None)
            for site in tuple(copy.sources):
                self.copy_tables(key, copy, site, batch, mode)
        self.each_table(self.v(function, start.result), walked)

        # each table written counts towards MEGAMORPHIC, so the escaped tables are told one by one
        def tables(new: int) -> None:
            batch = self.bits_table_sites(new)
            if batch:
                written(batch)
        self.watch(owner, _Bits(tables))

    def copied_keys(self, key: tuple[object, ...], copy: _Copy, site: int, new: frozenset[AbstractValue],
                    mode: ir.IndexMode) -> None:
        """What a copy does with the keys of a walked table that are its own: its number keys write the table's
        elements as the copy's, a name it writes to the global table is a global it can change, and a name copied
        by name is copied from each table that has it, as decided (decide_names)."""
        names: set[AbstractValue] = set()
        numbered = False
        for k in new:
            if isinstance(k, Str):
                names.add(k)
                carried = copy.carried.setdefault(k.value, [])
                carried.append(site)
                held = copy.decided.get(k.value)
                if held is not None:
                    for batch in tuple(copy.batches):
                        self.copy_name(site, batch, mode, k, held)
                elif not copy.deciding:
                    copy.deciding = True
                    self.at_rest.append(lambda: self.decide_names(copy, mode))
            elif k == Primitive.STRING:
                names.add(k)
            elif k == Primitive.NUMBER or isinstance(k, Num):
                numbered = True
        names -= copy.names
        if names:
            copy.names |= names
            if any(GLOBALS in batch for batch in copy.batches):
                self.record_write(key, frozenset(names))
        if not numbered:
            return
        elements = self.nodes.copied_elements[key]
        self.edge_without(self.elements(site), elements, NIL_VALUE)
        if copy.numbered:
            return
        copy.numbered = True
        for batch in tuple(copy.batches):
            self.stored_numbers(key, batch, mode, elements, None)

    def decide_names(self, copy: _Copy, mode: ir.IndexMode) -> Optional[Callable[[], None]]:
        """Which names a copy copies by name, decided once the solve has nothing else to do, from every name it has
        then: the MEGAMORPHIC that the most walked tables have, the same number by name, whichever order they came
        in. The rest write what they hold under any string, as a write past MEGAMORPHIC names does (keys_of). A name
        once under any string stays there, and one that leaves the MEGAMORPHIC goes there too, so a decision only
        widens what an earlier one wrote."""
        copy.deciding = False
        ranked = sorted(copy.carried, key=lambda name: (-len(copy.carried[name]), name))
        chosen = set(ranked[:MEGAMORPHIC])
        changed: dict[bytes, CopiedName] = {}
        for name in ranked:
            held = copy.decided.get(name)
            if held == CopiedName.UNDER_ANY_STRING:
                continue
            wanted = CopiedName.BY_NAME if name in chosen else CopiedName.UNDER_ANY_STRING
            if held != wanted:
                changed[name] = wanted
        if not changed:
            return None

        def act() -> None:
            copy.decided.update(changed)
            for name, held in changed.items():
                for site in tuple(copy.carried[name]):
                    for batch in tuple(copy.batches):
                        self.copy_name(site, batch, mode, Str(name), held)
        return act

    def copy_name(self, site: int, batch: frozenset[int], mode: ir.IndexMode, name: Str, held: "CopiedName") -> None:
        """A copy writing what site's tables hold under name to batch's, under the name or under any string."""
        if held == CopiedName.UNDER_ANY_STRING:
            self.copy_strings(site, batch, mode, self.field(site, name.value))
            return
        stored = self.batch_spread(Batched(self.nodes.sites_stored, name, mode), batch,
                                   partial(self.site_stored, k=name, mode=mode))
        self.edge_without(self.field(site, name.value), stored, NIL_VALUE)
        self.edge_without(self.strings(site), stored, NIL_VALUE)

    def copy_tables(self, key: tuple[object, ...], copy: _Copy, site: int, batch: frozenset[int],
                    mode: ir.IndexMode) -> None:
        """What copying site's entries into batch's tables writes under each key other than a number: under each
        name, as decided (decide_names), or what a string not a constant one finds there. Once the copy widens to a
        write of any key with any value, that write has them all."""
        if not self.once(("copy tables", key, site, batch, mode)):
            return
        for name, held in copy.decided.items():
            if site in copy.carried[name]:
                self.copy_name(site, batch, mode, Str(name), held)

        def keys(new: frozenset[AbstractValue]) -> None:
            if copy.widened:
                return
            for k in new:
                layout = _layout_key(k)
                if k == Primitive.STRING:
                    if GLOBALS in batch:
                        self.escaping_writes.add(key)
                    self.copy_strings(site, batch, mode, self.strings(site))
                elif layout == OTHER_KEYS:
                    self.add(self.batch_spread(Batched(self.nodes.tables_keys), batch, self.table_keys), {k})
                    self.edge_without(self.others(site), self.batch_spread(
                        Batched(self.nodes.sites_stored, layout, mode), batch,
                        partial(self.site_stored, k=layout, mode=mode)), NIL_VALUE)
        self.watch(self.table_keys(site), keys)

    def copy_strings(self, site: int, batch: frozenset[int], mode: ir.IndexMode, values: NodeId) -> None:
        """A copy writing values of site's tables to batch's under any string."""
        stored = self.batch_spread(Batched(self.nodes.sites_stored, Primitive.STRING, mode), batch,
                                   partial(self.site_stored, k=Primitive.STRING, mode=mode))
        self.edge_without(values, stored, NIL_VALUE)

    def store_sites(self, key: tuple, sites: Batch, k: Keyed, value: NodeId, mode: ir.IndexMode):
        if k == Primitive.NIL:
            return
        if isinstance(k, Str) or k == Primitive.STRING:
            self.global_stored(key, sites, k)
        self.add(self.nodes.normal_access[key], {Primitive.TRUE})
        if isinstance(k, Positions) or k == Primitive.NUMBER:
            self.stored_numbers(key, sites, mode, value, k if isinstance(k, Positions) else self.bound_positions(key))
            return
        if isinstance(k, Str):
            self.edge(value, self.sites_stored(k, mode, sites))
            return
        if _layout_key(k) == OTHER_KEYS:
            self.add(self.batch_spread(Batched(self.nodes.tables_keys), sites, self.table_keys), {k})
        stored = self.batch_spread(Batched(self.nodes.sites_stored, _layout_key(k), mode), sites,
                                   lambda site: self.site_stored(site, _layout_key(k), mode))
        self.edge(value, stored)
        if isinstance(sites, EscapedTables) and k == Primitive.STRING and self.once(("escaped misses", mode)):
            self.watch(stored, _Nil(lambda: self.add(self.escaped_misses(), {Primitive.TRUE})))

    def global_stored(self, key: tuple[object, ...], sites: Batch, name: Str | Primitive) -> None:
        """The write of key into sites' tables under name, a constant string or any string, writes that global if
        the global table is one of them."""
        if isinstance(sites, EscapedTables):
            self.each_escaped(lambda batch: self.global_stored(key, batch, name))
            return
        if GLOBALS not in sites:
            return
        self.record_write(key, {name})
        if name == Primitive.STRING:
            self.escaping_writes.add(key)

    def stored_numbers(self, key: tuple, sites: Batch, mode: ir.IndexMode, value: NodeId,
                       where: Optional[Positions]):
        """What a write with number keys at this access stores in sites' tables, at the positions where or at any
        key. Every access writing at their end or not, as the same sizing (number_sizing), shares one node for each
        batch of tables it gains (numbers_stored): once calls are merged (megamorphic), most of the cart's accesses
        reach most of its tables."""
        if self.number_writes.setdefault(key, value) != value:
            raise AssertionError(f"an access writing number keys stores more than one value: {key}")
        # the __newindex functions along the chains are the access's own call (chain_calls), as for any other key
        if mode == ir.IndexMode.LUA:
            self.add(self.nodes.written_keys[key], NUMBER)
        ends = NumberStore.AT_END if key in self.end_stores else NumberStore.ANYWHERE
        sizing = self.number_sizing(key)
        if isinstance(sizing, Bound):
            self.bounded_stores[key].append((sites, ends, mode))
        self.edge(value, self.numbers_stored(sites, ends, mode, sizing, where))

    def number_sizing(self, key: tuple) -> "Sizing | Bound":
        """How a write with number keys at the access of key changes the length of the tables it writes: one
        building a table never does, a bounded one unless its bound is within their length, and any other may."""
        if key in self.construction_stores:
            return Sizing.KEPT
        bound = self.bounded.get(key)
        if bound is None or key in self.lapsed:
            return Sizing.RESIZES
        return bound

    def lapse_store(self, key: tuple):
        """A write whose bound lapsed may resize every table it reached."""
        for sites, ends, mode in self.bounded_stores.pop(key, ()):
            self.edge(self.number_writes[key], self.numbers_stored(sites, ends, mode, Sizing.RESIZES, None))

    def numbers_stored(self, sites: Batch, ends: NumberStore, mode: ir.IndexMode,
                       sizing: "Sizing | Bound", where: Optional[Positions]) -> NodeId:
        """What writes with number keys store in sites' tables, following __newindex tables, where ends tells
        whether they write at their end and sizing how they change their length (size_elements). Every access
        writing the same way joins the node, as each that does writes all of sites' tables."""
        return self.batch_spread(Batched(self.nodes.numbers_stored, ends, mode, sizing, where), sites,
                                 lambda site: self.number_stored(site, ends, mode, sizing, where))

    def number_stored(self, site: int, ends: NumberStore, mode: ir.IndexMode, sizing: "Sizing | Bound",
                      where: Optional[Positions]) -> NodeId:
        """What writes with number keys store in site's tables, as numbers_stored: anywhere but at their end, a nil
        leaves a hole."""
        node, fresh = self.nodes.number_stored.made_now((site, ends, mode, sizing, where))
        if not fresh:
            return node
        self.edge(node, self.stored_elements(site, where))
        self.add(self.table_keys(site), NUMBER)
        # one that may resize anywhere leaves them scattered already
        if ends == NumberStore.ANYWHERE and sizing != Sizing.RESIZES:
            self.holes_with_nil(node, site)
        self.size_elements(site, ends, sizing)
        if mode == ir.IndexMode.LUA:
            self.each_batch(self.handlers(site, b"__newindex"), lambda handlers: self.edge(node, self.batch_spread(
                Batched(self.nodes.numbers_chained, ends, mode, sizing, where), handlers,
                lambda handler: self.number_chained(handler, ends, mode, sizing, where))))
        return node

    def number_chained(self, site: int, ends: NumberStore, mode: ir.IndexMode, sizing: "Sizing | Bound",
                       where: Optional[Positions]) -> NodeId:
        """What writes with number keys store in site's tables as a table along the __newindex chain of those they
        write: it's scattered whichever, as #t+1 is past the end of t, not of the table its __newindex takes the
        write to."""
        node, fresh = self.nodes.number_chained.made_now((site, ends, mode, sizing, where))
        if fresh:
            self.add(self.scattered(site), {Primitive.TRUE})
            self.edge(node, self.number_stored(site, ends, mode, sizing, where))
        return node

    def size_elements(self, site: int, ends: NumberStore, sizing: "Sizing | Bound"):
        """A write of a number key resizes site's tables unless it builds them, or every key it can write is
        within every length they can have: a value written there replaces one, and if it's nil the elements can be
        nil, which within() sees."""
        if sizing == Sizing.KEPT:
            return
        if sizing == Sizing.RESIZES or site not in self.dense_sites:
            self.resize(site, ends)
            return
        assert isinstance(sizing, Bound)
        if not self.once(("sized within", sizing, ends, site)):
            return
        lengths = self.nodes.lengths[site]
        self.watch(lengths, lambda _new: None if all(sizing.within(length.n) for length in self.held(lengths))
                   else self.resize(site, ends))

    def site_stored(self, site: int, k: AbstractValue, mode: ir.IndexMode) -> NodeId:
        """What writes with k other than a number store in site's tables, following __newindex tables."""
        node, fresh = self.nodes.site_stored.made_now((site, k, mode))
        if not fresh:
            return node
        if mode != ir.IndexMode.LUA:
            self.edge(node, self.slot_written(site, k))
            return node
        # into each table along the chain itself, as site_lookup reads them
        if not self.chain_merged(site, b"__newindex"):
            self.edge(node, self.slot_written(site, k))
        self.follow_chain(site, b"__newindex", lambda handlers: self.edge(node, self.sites_stored(k, mode, handlers)),
                          lambda: self.join(node, self.merged_stored(k), Flow.OUT))
        return node

    def sites_stored(self, k: AbstractValue, mode: ir.IndexMode, sites: Batch) -> NodeId:
        """What writes with k other than a number store in sites' tables, made once for the batch."""
        if isinstance(sites, EscapedTables) and isinstance(k, Str):
            return self.escaped_stored(k, mode)
        return self.batch_spread(Batched(self.nodes.sites_stored, k, mode), sites,
                                 lambda site: self.site_stored(site, k, mode))

    def escaped_stored(self, k: Str, mode: ir.IndexMode) -> NodeId:
        """What writes with the constant string k store in every escaped table, following __newindex tables: each
        holds it under k, and it goes on to the tables the metatables of any of them hold under __newindex. That is
        the same for every escaped table, so it is done once for all of them rather than for each, but for those
        whose chain merged (follow_chain), which each write as one table of the merged chains would."""
        node, fresh = self.nodes.escaped_stored.made_now((k, mode))
        if not fresh:
            return node
        self.edge(node, self.batch_spread(Batched(self.nodes.escaped_written, k), EscapedTables.ALL,
                                          lambda site: self.written_field(site, k.value)))
        if mode != ir.IndexMode.LUA:
            return node
        self.each_batch(self.escaped_handlers(b"__newindex"), lambda handlers: self.edge(
            node, self.sites_stored(k, mode, handlers)))
        self.escaped_stores.append((k, mode, node))
        for site in self.escaped_merged_writes:
            self.edge(node, self.site_stored(site, k, mode))
        if self.once(("escaped chains followed", b"__newindex")):
            def follow(batch: frozenset[int]) -> None:
                for site in sorted(batch):
                    self.follow_chain(site, b"__newindex", lambda _handlers: None,
                                      lambda site=site: self.escaped_chain_merged(site))
            self.each_escaped(follow)
        return node

    def escaped_chain_merged(self, site: int) -> None:
        """The chain of __newindex tables of the escaped site merged: every write into every escaped table under a
        constant string writes site's tables as one of the merged chains' (site_stored)."""
        self.escaped_merged_writes.append(site)
        for k, mode, node in self.escaped_stores:
            self.edge(node, self.site_stored(site, k, mode))

    def merged_stored(self, k: AbstractValue) -> NodeId:
        """What writes with k other than a number store in the tables of every merged chain of __newindex tables."""
        node, fresh = self.nodes.merged_stored.made_now(k)
        if fresh:
            self.each_table(self.nodes.merged_chain[b"__newindex"],
                            lambda c: self.edge(node, self.slot_written(c, k)))
        return node

    def slot_written(self, site: int, k: AbstractValue) -> NodeId:
        """What writes with k other than a number store in site's tables themselves."""
        node, fresh = self.nodes.slot_written.made_now((site, k))
        if not fresh:
            return node
        match k:
            case Str(name):
                self.edge(node, self.written_field(site, name))
            case Primitive.STRING:
                self.edge(node, self.strings(site))
                self.add(self.table_keys(site), STRING)
            case _:
                self.edge(node, self.others(site))
        return node

    def each_table(self, node: NodeId, react: Callable[[int], None]):
        self.watch(node, lambda new: [react(t.site) for t in new if isinstance(t, Table)])

    def global_name(self, name: str) -> Str:
        """The key a global is read and written under, one object for each name: an operation that can run code keeps
        one for every global the code it's in uses, and a function can use hundreds at each of its operations."""
        key = self.global_names.get(name)
        if key is None:
            key = self.global_names[name] = Str(p8scii.encode(name))
        return key

    def table_sites(self, values: Iterable[AbstractValue]) -> frozenset[int]:
        """The sites of the tables among values, as one object for each distinct batch: the same batches come to the
        many watchers of the nodes the same values reach, which keep them."""
        sites = frozenset(value.site for value in values if isinstance(value, Table))
        return self.site_batches.setdefault(sites, sites)

    def bits_table_sites(self, bits: int) -> frozenset[int]:
        """table_sites of the values of bits."""
        tables = bits & self.table_bits
        if not tables:
            return frozenset()
        found = self.bits_sites.get(tables)
        if found is None:
            if len(self.bits_sites) >= DECODE_CACHE:
                self.bits_sites.clear()
            found = self.bits_sites[tables] = self.table_sites(self.decode_bits(tables))
        return found

    def each_batch(self, node: NodeId, react: Callable[[Batch], None]):
        """Calls react with the sites of the tables node gains, as they come in together, and with the escaped tables
        once it gains their bit."""
        self.watch(node, _Sites(react))

    def each_escaped(self, react: Callable[[frozenset[int]], None]) -> None:
        """Calls react with the sites of the escaped tables, as the node they escape into gains them together."""
        assert self.top_root is not None

        def tables(new: int) -> None:
            sites = self.bits_table_sites(new)
            if sites:
                react(sites)
        self.watch(self.top_root, _Bits(tables))

    def each_constructor_batch(self, node: NodeId, react: Callable[[Batch], None]) -> None:
        """Calls react with the constructors of the tables node gains, a clone's as the table it clones, as they
        come in together, and with the escaped tables as one batch once it gains their bit."""
        def gained(batch: Batch) -> None:
            react(batch if isinstance(batch, EscapedTables) else self.constructor_sites(batch))
        self.watch(node, _Sites(gained))

    def each_escaped_constructor(self, react: Callable[[frozenset[int]], None]) -> None:
        """Calls react with the constructors of the escaped tables, as they escape together."""
        self.each_escaped(lambda sites: react(self.constructor_sites(sites)))

    def constructor_sites(self, sites: frozenset[int]) -> frozenset[int]:
        found = self.sites_constructors.get(sites)
        if found is None:
            if len(self.sites_constructors) >= DECODE_CACHE:
                self.sites_constructors.clear()
            constructors = self.constructors
            found = self.sites_constructors[sites] = frozenset(constructors.get(site, site) for site in sites)
        return found

    def batch_spread(self, family: BatchFamily, sites: Batch, member: Callable[[int], NodeId]) -> NodeId:
        """A node whose values go to member's node of each of sites, made once for the batch (batch_union)."""
        if isinstance(sites, EscapedTables):
            node, fresh = family(sites)
            if fresh:
                self.each_escaped(lambda batch: self.edge(node, self.batch_spread(family, batch, member)))
            return node
        if len(sites) == 1:
            (site,) = sites
            return member(site)
        node, fresh = family(sites)
        if fresh:
            for site in sorted(sites):
                self.edge(node, member(site))
        return node

    def batch_union(self, family: BatchFamily, sites: Batch, member: Callable[[int], NodeId]) -> NodeId:
        """What member's node of each of sites holds, gathered once for the batch: the tables a node gains come in
        the same batches for the many nodes the same values reach, along chains of __index tables say, so each of
        them joins the batch rather than each of its tables. Every node holding the escaped tables joins one node
        of the family, which joins each batch of them as they escape."""
        if isinstance(sites, EscapedTables):
            node, fresh = family(sites)
            if fresh:
                self.each_escaped(lambda batch: self.edge(self.batch_union(family, batch, member), node))
            return node
        if len(sites) == 1:
            (site,) = sites
            return member(site)
        node, fresh = family(sites)
        if fresh:
            for site in sorted(sites):
                self.edge(member(site), node)
        return node

    # ---- operations ----

    def binding_node(self, function: int, binding) -> Optional[NodeId]:
        match binding:
            case LocalRef(var) | UpvalueRef(var):
                return self.var(var)
            case ir.Cell(index):
                return self.nodes.cell_var[function, index]
        return None

    def global_input(self, function: Context, name: str, result: NodeId):
        self.edge(self.field(GLOBALS, p8scii.encode(name)), result)
        self.edge(self.strings(GLOBALS), result)
        if self.is_builtin(name):
            self.add(result, {Native(name)})
            return
        self.start_value(name, result)

    def start_value(self, name: str, result: NodeId):
        if name in self.initialized:
            self.start_reads[name].append(result)
            return
        self.add(result, self.unassigned(name, self.facts))

    @staticmethod
    def unassigned(name: str, facts: dict[str, Builtin]) -> frozenset:
        # pico-8 starts the glyph globals at their buttons and patterns, a builtin's global at the builtin even
        # when the cart assigns it later, every other global at nil
        if name in GLYPH_GLOBALS:
            return frozenset({constant(GLYPH_GLOBALS[name])})
        if name in facts:
            return frozenset({Native(name)})
        return NIL_VALUE

    def uninitialize(self, names: set[str]):
        self.initialized -= names
        for name in names:
            for result in self.start_reads.pop(name, ()):
                self.add(result, self.unassigned(name, self.facts))

    def load(self, function: int, op: ir.Load[ir.Solved]):
        result = self.v(function, op.result)
        binding = op.binding
        node = self.binding_node(function, binding)
        if node is not None:
            self.edge(node, result)
            return
        match binding:
            case GlobalRef("_ENV"):
                self.add(result, {Table(GLOBALS)})
            case GlobalRef(name):
                # writes through _ENV can set a global the cart never assigns by name, or one with a computed key
                self.edge(self.field(GLOBALS, p8scii.encode(name)), result)
                self.edge(self.strings(GLOBALS), result)
                # a builtin's global starts as the builtin, even one the cart assigns: its top-level code runs before
                # those assignments do, which is how a cart keeps the builtin before overriding it
                # (`old_btn=btn function btn() ... end`)
                if name in self.res.assigned_globals and name in self.facts and (function.function if isinstance(function, Context) else function) == self.res.main.index \
                        or self.is_builtin(name):
                    self.add(result, {Native(name)})
                else:
                    self.start_value(name, result)
            case HeaderRef(name):
                # what its global held at startup, whatever the cart stores into the global since (ir.py lowers one
                # with no builtin to nil)
                self.add(result, {Native(name)})
            case EnvRef(env, name):
                self.read(("env", function, op.result), self.var(env.var), self.constant_node(frozenset({Str(p8scii.encode(name))})),
                          result, ir.IndexMode.LUA)
            case _:
                raise AssertionError(binding)

    def store(self, function: int, op: ir.Store[ir.Solved]):
        value = self.v(function, op.value)
        node = self.binding_node(function, op.binding)
        if node is not None:
            self.edge(value, node)
            return
        match op.binding:
            case GlobalRef(name):
                self.edge(value, self.written_field(GLOBALS, p8scii.encode(name)))
            case EnvRef(env, name):
                self.write(("env", function, id(op)), self.var(env.var), self.constant_node(frozenset({Str(p8scii.encode(name))})),
                           value, ir.IndexMode.LUA)
            case _:
                raise AssertionError(op.binding)

    def call(self, function: int, op: ir.Call[ir.Solved]):
        key = ("call", function, op.result)
        result = ("b", function, op.result)
        args = self.spread(function, op.arguments, ("args", function, op.result))
        self.edge(self.pos(result, 0), self.v(function, op.result))
        assert isinstance(function, Context)
        match op.target:
            case ir.Direct():
                own = _OwnCall(op.arguments, None, None, 0)
            case ir.Indirect(called):
                own = _OwnCall(op.arguments, self.v(function, called), None, 0)
            case ir.Method():
                own = _OwnCall(op.arguments, self.nodes.method[function, op.result], None, 0)
            case ir.Builtin(builtin):
                own = _OwnCall(op.arguments, None, builtin, 0)
            case _:
                raise AssertionError(op.target)
        self.own_calls[function, op.result] = own
        self.effect_graph.own_call(function.root, op.result, op.arguments, own.builtin, own.callees)
        # how the call is made decides the loops of the generic for or foreach it starts (start_iteration)
        made = _Made(self.nodes.called_apart[function, op.result], self.nodes.call_merged[function, op.result]) \
            if (function.function, op.result) in self.loop_calls else None
        match op.target:
            case ir.Direct(callee):
                if made is not None:
                    self.add(made.apart, {Fn(callee)})
                self.invoke(key, Fn(callee), args, result, through_value=False)
            case ir.Indirect(callee):
                # o.m(o, ...) is o:m(...) when both are the same value
                looked_up = self.field_loads.get((function, callee))
                if looked_up is not None and op.arguments.prefix \
                        and self.same_value(function, looked_up.owner, op.arguments.prefix[0]):
                    self.method_call(key, ("load", function, callee), self.v(function, op.arguments.prefix[0]),
                                     looked_up.name, self.v(function, callee), args, result, made)
                else:
                    self.invoke_each(key, self.v(function, callee), args, result, made=made)
            case ir.Method(name):
                method = self.nodes.method[function, op.result]
                if isinstance(function, Context):
                    self.edge(method, self.nodes.method[function.function, op.result])
                receivers = self.v(function, op.arguments.prefix[0])
                self.read(key, receivers, self.constant_node(frozenset({Str(name)})), method, ir.IndexMode.LUA)
                self.method_call(key, key, receivers, name, method, args, result, made)
            case ir.Builtin(name):
                if made is not None:
                    self.add(made.apart, {Native(name)})
                arity = ResultCount(len(op.arguments.prefix)) if op.arguments.tail is None else VARYING
                if op.arguments.tail is not None and op.arguments.tail in self.handed_calls(function.function):
                    self.handed[key] = ("call", function, op.arguments.tail)
                self.builtin(name, args, result, key, arity, len(op.arguments.prefix), BuiltinCall.BY_NAME)

    def compute(self, function: int, op: ir.Compute[ir.Solved]):
        result = self.v(function, op.result)
        operator = op.operator.value
        inputs = [self.v(function, value) for value in op.inputs]
        constants = self.functions[function].constants
        if all(value in constants for value in op.inputs):
            operands = tuple(constants[value] for value in op.inputs)
            if operator == "not":
                self.add(result, {Primitive.TRUE if operands[0] is None or operands[0] is False else Primitive.FALSE})
                return
            if operator in ("==", "~=", "!="):
                equal = type(operands[0]) is type(operands[1]) and operands[0] == operands[1]
                self.add(result, {Primitive.TRUE if equal == (operator == "==") else Primitive.FALSE})
                return
            if operator in ("<", "<=", ">", ">=") and type(operands[0]) in (int, bytes) \
                    and type(operands[0]) is type(operands[1]):
                left, right = operands
                comparison = {"<": left < right, "<=": left <= right, ">": left > right, ">=": left >= right}
                self.add(result, {Primitive.TRUE if comparison[operator] else Primitive.FALSE})
                return
        if operator == "not":
            def negated(new):
                self.add(result, {Primitive.TRUE if value in (Primitive.NIL, Primitive.FALSE) else Primitive.FALSE
                                  for value in new})
            self.watch(inputs[0], negated)
            return
        if operator in BITWISE or operator == "~":
            def numeric(_new):
                if not all(self.bits_held(node) for node in inputs):
                    return
                constants = self.constants_held(inputs)
                found = None if constants is None else folded_operator(operator, constants)
                self.add(result, NUMBER if found is None else {found})
            for node in inputs:
                self.watch(node, numeric)
            return
        if operator == "..":
            if len(op.inputs) == 2:
                assert isinstance(function, Context)
                handlers = self.nodes.operator_handlers[("operator", function, op.result, 1)]
                self.own_calls[function, op.result] = _OwnCall(ir.Arguments(op.inputs), handlers, None, 1)
                self.effect_graph.own_call(function.root, op.result, ir.Arguments(op.inputs), None, handlers)
            left = inputs[0]
            for step, right in enumerate(inputs[1:], 1):
                target = result if step == len(inputs) - 1 else self.nodes.concat[function, op.result, step]
                self.compute_operands(function, op, [left, right], target, step)
                left = target
            return
        arguments = op.handler_arguments()
        assert arguments is not None, "only a chain of concatenations passes what isn't an operand"
        assert isinstance(function, Context)
        handlers = self.nodes.operator_handlers[("operator", function, op.result, 0)]
        self.own_calls[function, op.result] = _OwnCall(arguments, handlers, None, 0)
        self.effect_graph.own_call(function.root, op.result, arguments, None, handlers)
        self.compute_operands(function, op, [self.v(function, value) for value in arguments.prefix], result, 0)

    def compute_operands(self, function: int, op: ir.Compute[ir.Solved], inputs: list[NodeId], result: NodeId,
                         step: int):
        operator = op.operator.value
        if operator in COMPARISON:
            gives = BOOLEAN
        elif operator == "..":
            gives = STRING
        elif operator == "#":
            gives = NUMBER
        else:
            assert operator in ARITHMETIC or operator == "-", operator
            gives = NUMBER
        name = operator_metamethods(operator, len(op.inputs))[0].encode("latin1")
        args = self.values_bundle(("operands", function, op.result, step), inputs)
        bundle = ("operator", function, op.result, step)
        # every operand's metamethod gets the same arguments, so one call of each, whichever tables it serves
        handlers = self.nodes.operator_handlers[bundle]
        if isinstance(function, Context):
            self.edge(handlers, self.nodes.operator[function.function, op.result])
        self.invoke_each(bundle, handlers, args, bundle, FUN | TAB, METAMETHODS_MEGAMORPHIC)

        # once every operand has a value, each value an operand gains is all there is to look at: an operand of
        # hundreds of values gains them a few at a time, and taking all of them each time is quadratic
        ready = False
        untabled = [False] * len(inputs)
        gave = False
        equality = operator in ("==", "~=", "!=")

        # as bits: an operand of every escaped value holds hundreds of them, of which only the tables count here
        def operand(position: int, new: int):
            nonlocal ready, gave
            if equality and all(self.bits_held(node) for node in inputs):
                outcomes = raw_equality(self.held(inputs[0]), self.held(inputs[1]), self.single_sites)
                self.add(result, outcomes if operator == "==" else {
                    Primitive.FALSE if outcome == Primitive.TRUE else Primitive.TRUE for outcome in outcomes})
            if ready:
                groups = {position: new}
            elif all(self.bits_held(node) for node in inputs):
                ready = True
                groups = {i: self.bits_held(node) for i, node in enumerate(inputs)}
            else:
                return
            for i, group in groups.items():
                untabled[i] = untabled[i] or bool(group & ~self.table_bits)
                sites = self.bits_table_sites(group)
                if sites:
                    self.edge(self.batch_union(Batched(self.nodes.tables_handlers, name), sites,
                                               lambda site: self.handlers(site, name)), handlers)
            # # of a table is its length unless __len answers
            if gave or equality or not (operator == "#" or all(untabled)):
                return
            if operator == ".." and self.constants_each(inputs) is not None:
                self.concat_at_rest(function, op, inputs, result, step)
                return
            # the operator's own operands, which its metamethod can be passed the other way round or twice
            constants = None if operator == ".." else self.constants_held(
                [self.v(function, value) for value in op.inputs])
            found = None if constants is None else folded_operator(operator, constants)
            if found is not None:
                self.add(result, {found})
                return
            gave = True
            self.add(result, gives)
        for position, node in enumerate(inputs):
            self.watch(node, _Bits(lambda new, position=position: operand(position, new)))
        if operator in COMPARISON:
            self.watch(self.pos(bundle, 0), lambda _new: self.add(result, BOOLEAN))
        else:
            self.edge(self.pos(bundle, 0), result)

    def concat_at_rest(self, function: int, op: ir.Compute[ir.Solved], inputs: list[NodeId], result: NodeId,
                       step: int) -> None:
        """A concatenation of operands holding only constants gives each text pico-8 makes of a pair of them, once the
        solve has nothing else to do, from what they hold then (fold_builtin), and again each time they gain more.
        While an operand holds no text or number yet it gives nothing, as it raises: what the operand gains later,
        once code the solve reaches later writes it, decides what it gives then. STRING takes the place of texts no
        number gives, which would stay once an operand widened, of more texts than CONCATENATED_TEXTS, and of the texts
        of an operand holding one this concatenation made itself, as a loop concatenating onto its own result makes a
        longer text each time round, without end."""
        # it runs no metamethod, so what follows it runs on meanwhile; an earlier step of a chain gives only the next
        # step's operand, and the chain still stops at a later step no value of whose operands it can take
        if step == len(op.inputs) - 1 and self.once(("concat at rest", function, op.result, step)):
            self.add(self.nodes.normal_operation[function, op.result], {Primitive.TRUE})
        assert isinstance(function, Context)
        # told apart by context, as a call in one context can pass a text the same concatenation made in another
        waiting = (function, op.result, step)
        if waiting in self.concats_waiting:
            return
        self.concats_waiting.add(waiting)

        def decided() -> Optional[Callable[[], None]]:
            self.concats_waiting.discard(waiting)
            held = self.constants_each(inputs)
            if held is None:
                return None
            left, right = held
            # each decision stands, so one taken on what holds nothing to concatenate yet would stand on what was
            # only the order the solve took its work in
            if not any(isinstance(value, (Str, Num)) for value in left) \
                    or not any(isinstance(value, (Str, Num)) for value in right):
                return None
            if len(left) * len(right) > CONCATENATED_TEXTS:
                return lambda: self.add(result, STRING)
            origins = {value: self.text_origins.get(value.value, frozenset()) if isinstance(value, Str) else frozenset()
                       for value in left + right}
            if any(waiting in made for made in origins.values()):
                return lambda: self.add(result, STRING)
            # a pair one of which is neither text nor a number raises, and gives nothing; one of which is the empty
            # text gives the other's text no longer, which this concatenation then hasn't made: "a".."" is the "a" a
            # later "a".."b" concatenates, which isn't a text growing round a loop
            texts = [(text, origins[first] | origins[second] | (frozenset() if EMPTY_TEXT in (first, second)
                                                                else {waiting}))
                     for first in left for second in right if (text := self.concatenated(first, second)) is not None]
            if not texts:
                return lambda: self.add(result, STRING)

            def concatenated() -> None:
                for text, made in texts:
                    self.made_texts.add(text)
                    self.text_origins[text] = self.text_origins.get(text, frozenset()) | made
                self.add(result, [Str(text) for text, _ in texts])
            return concatenated
        self.at_rest.append(decided)

    def allocate(self, function: int, op: ir.Allocate[ir.Solved]) -> None:
        result, source = op.result, op.source
        site = self.context_site(source.expression, function)
        if op.hash:
            self.keyed_sites.add(site)
        if not op.keys and not op.hash and op.array:
            # every entry positional: the length is the count, or waits on the trailing call's results
            self.dense_sites.add(site)
            if (function.function, result) not in self.appended:
                self.add(self.nodes.lengths[site], {Length(op.array)})
        self.add(self.v(function, result), {Table(site)})

    def folded_stores(self, function: int, op: ir.FoldedAllocate[ir.Solved]) -> None:
        """What a folded table's constructor stores, as its stores would: a write for each key its pieces are
        told apart by, of what every piece under such a key holds, rather than one for each piece."""
        # in the order the pieces come, as the order values are first met numbers them, whatever the hash seed
        stored: dict[AbstractValue, tuple[dict[AbstractValue, None], dict[ir.Value, None]]] = {}
        # past FOLDED_PIECES its numbers are any number, keys and values: each would be a value of its own, where
        # its strings are as few as the cart's own and each names a field
        shaped = len(op.contents) > FOLDED_PIECES
        for key, piece in op.contents.entries():
            k = constant(key)
            if shaped and isinstance(k, Num):
                k = Primitive.NUMBER
            values, held = stored.setdefault(k, ({}, {}))
            if isinstance(piece, ir.Held):
                held[op.held[piece.index]] = None
                continue
            given = constant(piece)
            values[Primitive.NUMBER if shaped and isinstance(given, Num) else given] = None
        owner = self.v(function, op.result)
        for k, (values, held) in stored.items():
            access = ("folded store", function, op.result, k)
            self.construction_stores.add(access)
            node = self.nodes.folded_stored[function, op.result, k]
            self.add(node, values)
            for value in held:
                self.edge(self.v(function, value), node)
            self.write(access, owner, self.constant_node(frozenset({k})), node, ir.IndexMode.RAW)

    def callee_node(self, function: Context, call: ir.Call[ir.Solved]) -> NodeId:
        """What the call can call."""
        match call.target:
            case ir.Indirect(value):
                return self.v(function, value)
            case ir.Method():
                return self.nodes.method[function, call.result]
            case ir.Builtin(name):
                return self.constant_node(frozenset({Native(name)}))
            case ir.Direct(callee):
                return self.constant_node(frozenset({Fn(callee)}))
        raise AssertionError(call.target)

    def start_iteration(self, function: Context, op: ir.IterationStart[ir.Solved]):
        """Finds in this context which loops the generic for is, one for each value its call and step function are
        made with on their own (walks_of), and gives its start the table such a loop walks. A builtin's loop is that
        builtin called on its own, so the loops follow how the calls are made: those the solve keeps apart are made
        once it rests, and a call merged with the megamorphic calls makes them through the merged call instead. A
        value gained later only adds its loop, so what was found stands whichever order the solve takes its work
        in."""
        lowered = self.functions[function]
        walking = self.nodes.loop_walks[function, op.loop]
        self.edge(walking, self.nodes.loop_walks[function.function, op.loop])
        call = self.iteration_call(function, op)
        called = _Made(self.nodes.called_apart[function, call.result], self.nodes.call_merged[function, call.result]) \
            if call is not None else None
        controls = self.v(function, op.control)
        # the step is a call of the function with the state and control (step_iteration), made as any call of it is
        stepping = _Made(self.nodes.called_apart[function, op.result], self.nodes.call_merged[function, op.result])
        if op.origin == ir.IterationOrigin.FOR:
            self.dispatch(("step", function, op.result), self.v(function, op.function), ANY, MEGAMORPHIC,
                          lambda callees: self.add(stepping.apart, frozenset(callees)),
                          lambda: self.add(stepping.merged, {Primitive.TRUE}))
        zero = lowered.constants.get(op.control)
        starts_first = type(zero) is int and zero == 0

        def made(nodes: _Made) -> CallsMade:
            return CallsMade(self.held(nodes.apart), bool(self.held(nodes.merged)))

        def classify(_new):
            if op.origin == ir.IterationOrigin.CALL:
                assert called is not None, "a call's loop is of the call"
                self.add(walking, call_walks(made(called)))
                return
            self.add(walking, walks_of(made(called) if called is not None else None, made(stepping),
                                       self.held(controls), starts_first))
        # a call's loop is decided by how the call is made alone
        deciding: tuple[NodeId, ...]
        if op.origin == ir.IterationOrigin.CALL:
            assert called is not None, "a call's loop is of the call"
            deciding = (called.apart, called.merged)
        else:
            deciding = (stepping.apart, stepping.merged, controls) + ((called.apart, called.merged) if called else ())
        for node in deciding:
            self.watch(node, classify)

        def walked(new):
            for walk in new:
                if walk.kind is None:
                    continue
                self.edge(self.v(function, op.argument if walk.kind.called else op.invariant), self.v(function, op.result))
                if walk.kind.metamethod is not None:
                    # compiled, the loop of pairs or ipairs walks without the control value the call gave and starts
                    # from nil, or from what __pairs or __ipairs gave where they take it over, which the call gives
                    self.add(controls, NIL_VALUE)
        self.watch(walking, walked)

    def iteration_call(self, function: Context, op: ir.IterationStart[ir.Solved]) -> Optional[ir.Call[ir.Solved]]:
        """The call whose results a generic for's expressions are, if they are one call's."""
        if op.call is None:
            return None
        lowered = self.functions[function]
        made = self.made.get(lowered.index)
        if made is None:
            made = self.made[lowered.index] = {o.result: o for block in lowered.blocks for o in block.operations
                                               if isinstance(o, ir.Call)}
        return made[op.call]

    def step_iteration(self, function: Context, op: ir.IterationStep[ir.Solved]):
        """A generic for's step: the loop of each builtin it was found to be in this context, and the call of its
        function in every context once it was found to be anything else anywhere."""
        if function.unrolled and function.unrolled[-1].loop == op.loop:
            self.run_step(function, op)
            return
        start = self.starts[self.functions[function].index, op.start]
        walking = self.nodes.loop_walks[function, op.loop]
        everywhere = self.nodes.loop_walks[function.function, op.loop]

        def walked(new):
            for walk in new:
                if walk.kind is not None and self.once(("walk", function, op.result, walk.kind)):
                    self.iterate(function, op.result, walk.kind, start.result, op.control)
        self.watch(walking, walked)
        if start.origin == ir.IterationOrigin.CALL:
            call = self.iteration_call(function, start)
            assert call is not None, "a call's loop is of the call"

            def ended(_new):
                # a call that is no loop here made all of its call already, and its loop ends before it starts; as
                # foreach's, it ends once it walked every element. Either way what follows runs once it calls
                # anything, rather than waiting for which it is to be decided (start_iteration)
                if self.once(("ended step", function, op.result)):
                    bundle = ("b", function, op.result)
                    self.add_count(bundle, VARYING)
                    for target in self.positions(bundle):
                        self.add(target, NIL_VALUE)
                    self.add(self.nodes.normal[bundle], {Primitive.TRUE})
            self.watch(self.callee_node(function, call), ended)
            return

        def calling(_new):
            found = self.held(everywhere)
            if (len(found) > 1 or CALLING in found) and self.once(("calling step", function, op.result)):
                self.call(function, ir.step_call(start, op))
                self.edge(self.pos(("b", function, op.result), 1),
                          self.nodes.iteration_value[function, op.result, 1])
        self.watch(everywhere, calling)

    def iterate(self, function: Context, result: ir.Value, kind: ir.IteratorKind, state: ir.Value, control: ir.Value):
        bundle = ("b", function, result)
        self.add_count(bundle, VARYING)
        targets = self.positions(bundle)
        self.edge(targets[0], self.v(function, result))
        for j in range(REST + 1):
            self.add(targets[j], NIL_VALUE)
        valid_second = self.nodes.iteration_value[function, result, 1]
        if kind.visit == ir.Visit.ELEMENTS:
            self.add(valid_second, NIL_VALUE)
        normal = self.nodes.normal[bundle]
        def states(values):
            # pico-8 iterates nil as an empty table, with all, ipairs and pairs alike, where next and inext refuse it
            if any(isinstance(value, Table) or value == Primitive.NIL and kind.walks_nil for value in values):
                self.add(normal, {Primitive.TRUE})
            if kind.visit == ir.Visit.ELEMENTS and any(map(walks_characters, values)):
                self.add(normal, {Primitive.TRUE})
                self.add(targets[0], STRING)
        self.watch(self.v(function, state), states)

        def tables(site):
            match kind.visit:
                case ir.Visit.ELEMENTS:
                    self.edge(self.elements(site), targets[0])
                    self.stepped(site, ("iterator", function, result))
                case ir.Visit.SEQUENCE:
                    self.add(targets[0], NUMBER)
                    self.edge(self.elements(site), targets[1])
                    self.edge_without(self.elements(site), valid_second, NIL_VALUE)
                case ir.Visit.ENTRIES:
                    self.edge(self.table_keys(site), targets[0])
                    self.edge(self.entries(site), targets[1])
                    self.edge_without(self.entries(site), valid_second, NIL_VALUE)
        self.each_table(self.v(function, state), tables)
        custom = kind.metamethod
        if custom is None:
            return
        # where __pairs or __ipairs takes the loop over, it calls the function of the triple that gives, as a generic
        # for-in would; the loop starts from the control value of the same triple, which the call starting it gave
        key = ("custom", function, result)
        triple = self.iteration_triple(key, custom, self.v(function, state))
        step = self.values_bundle(("step",) + key, [self.pos(triple, 1), self.v(function, control)])
        custom_bundle = ("custom step",) + key
        self.invoke_each(("next",) + key, self.pos(triple, 0), step, custom_bundle)
        for index in range(REST + 1):
            self.edge(self.pos(custom_bundle, index), targets[index])
        self.edge(self.pos(custom_bundle, 1), valid_second)

    def iteration_triple(self, key: tuple[object, ...], metamethod: bytes, iterated: NodeId) -> tuple[object, ...]:
        """The bundle of what __pairs or __ipairs (metamethod) gives for the tables iterated holds that have one: what
        pairs and ipairs give for those instead of their own triple, whether called or the loop they start. The
        handlers of every table are one call of it, which told apart by table would repeat each for every one."""
        triple = ("triple",) + key
        if not self.once(triple):
            return triple
        tables_node = self.nodes.custom_tables[key]
        handlers = self.nodes.custom_handlers[key]

        def tables(site: int) -> None:
            self.add(tables_node, {Table(site)})
            self.edge(self.handlers(site, metamethod), handlers)
        self.each_table(iterated, tables)
        self.invoke_each(key, handlers, self.values_bundle(key, [tables_node]), triple, FUN | TAB,
                         METAMETHODS_MEGAMORPHIC)
        return triple

    def operation(self, function: Context, op):
        match op:
            case ir.Constant(result, value):
                self.add(self.v(function, result), {constant(value)})
            case ir.Load():
                self.load(function, op)
            case ir.Store():
                self.store(function, op)
            case ir.Variadic(result):
                varargs = ("va", function.root)
                self.watch_count(varargs, lambda count: self.add_count(("b", function, result), count))
                for j in range(REST + 1):
                    self.edge(self.pos(varargs, j), self.pos(("b", function, result), j))
                self.edge(self.pos(("b", function, result), 0), self.v(function, result))
            case ir.FoldedAllocate(result, source, _):
                self.allocate(function, op)
                self.folded_stores(function, op)
            case ir.Allocate(result, source, _):
                self.allocate(function, op)
            case ir.LoadIndex(result, owner, key, mode):
                name = self.functions[function].constants.get(key)
                if mode == ir.IndexMode.LUA and isinstance(name, bytes):
                    self.field_loads[function, result] = FieldLoad(owner, name)
                access = ("load", function, result)
                found = self.field_forwarding.target(function, op)
                self.take_bound(function, result, access, lambda: self.lapse_read(
                    access, self.v(function, owner), self.v(function, key), found, mode))
                self.read(access, self.v(function, owner), self.v(function, key), found, mode)
            case ir.StoreIndex(owner, key, value, mode, slot):
                if self.stores_at_end(function.function, op):
                    self.end_stores.add(("store", function, id(op)))
                access = ("store", function, id(op))
                if slot is not None:
                    self.construction_stores.add(access)
                    self.write(access, self.v(function, owner), self.v(function, key), self.v(function, value), mode)
                    return
                self.take_bound(function, id(op), access, lambda: self.lapse_store(access))
                step = self.entry_step(function, key, value)
                if step is None:
                    self.write(access, self.v(function, owner), self.v(function, key), self.v(function, value), mode)
                    return
                self.copy_entries(access, function, step, self.v(function, owner), self.v(function, key),
                                  self.v(function, value), mode)
            case ir.Compute():
                self.compute(function, op)
            case ir.ReadMemory(result, _, _):
                self.add(self.v(function, result), NUMBER)
            case ir.Phi(result, incoming):
                for _, value in incoming:
                    self.edge(self.v(function, value), self.v(function, result))
            case ir.Alias(result, value):
                self.edge(self.v(function, value), self.v(function, result))
            case ir.Append(owner, value, position, _):
                values, inserted = self.v(function, value), position is not None

                def appended(site: int) -> None:
                    self.edge(values, self.unpositioned(site))
                    self.add(self.table_keys(site), NUMBER)
                    self.add(self.resized(site), {Primitive.TRUE})
                    if not inserted:
                        return
                    # add at a position past #t+1 leaves a hole, and moves the elements from there on up one
                    self.add(self.scattered(site), {Primitive.TRUE})
                    self.elements_moved(site)
                self.each_table(self.v(function, owner), appended)
            case ir.AppendResults(owner, start, bundle):
                # a constructor's trailing call results too, from key start on: as many as the call gives, and so a
                # known length only when that count is
                def append(site, bundle=bundle, start=start):
                    self.add(self.table_keys(site), NUMBER)
                    if (function, bundle) not in self.bundles:
                        self.edge(self.v(function, bundle), self.unpositioned(site))
                        self.add(self.nodes.lengths[site], {Length(start)})
                        return
                    def counted(count):
                        given = REST + 1 if count.value is None else min(count.value, REST + 1)
                        for j in range(given):
                            self.edge(self.bundled(function, bundle, j), self.unpositioned(site))
                            self.holes_with_nil(self.bundled(function, bundle, j), site)
                        self.add(self.nodes.lengths[site],
                                 {Length(None if count.value is None else start - 1 + count.value)})
                        if count.value is None:
                            self.add(self.resized(site), {Primitive.TRUE})
                    self.watch_count(("b", function, bundle), counted)
                self.each_table(self.v(function, owner), append)
            case ir.Random(result, owner):
                target = self.v(function, result)

                def picks(new):
                    for o in new:
                        if isinstance(o, Table):
                            self.edge(self.elements(o.site), target)
                            self.add(target, NIL_VALUE)
                            self.add_count(("b", function, result), VARYING)
                        else:
                            self.add(target, NUMBER)
                            self.add_count(("b", function, result), ResultCount(1))
                self.watch(self.v(function, owner), picks)
            case ir.SetMetatable(result, owner, metatable):
                given, installing = self.set_metatable(("setmetatable", function, result), self.v(function, owner),
                                                       self.v(function, metatable))
                self.watch(installing, _Tops(lambda _new: self.edge(given, self.v(function, result))))
            case ir.IterationPick(result, bundle, 0):
                # the loop's body only runs once a step's first value isn't the nil that ends it; the step's other
                # values can still be nil
                self.edge_without(self.bundled(function, bundle, 0), self.v(function, result), NIL_VALUE)
                self.entry_picks[self.v(function, result)] = _EntryPick(bundle, EntryPart.KEY)
            case ir.IterationPick(result, bundle, 1) if (function, bundle) in self.steps:
                self.edge(self.nodes.iteration_value[function, bundle, 1], self.v(function, result))
                self.entry_picks[self.v(function, result)] = _EntryPick(bundle, EntryPart.VALUE)
            case ir.Pick(result, bundle, index):
                self.edge(self.bundled(function, bundle, index), self.v(function, result))
            case ir.Closure(result, captures, callee):
                self.add(self.v(function, result), {Fn(callee)})
                for var, capture in zip(self.infos[callee].upvalues, captures):
                    if isinstance(capture, ir.CaptureValue):
                        self.edge(self.v(function, capture.value), self.var(var))
            case ir.Call():
                self.call(function, op)
            case ir.IterationStart():
                self.start_iteration(function, op)
            case ir.IterationStep():
                self.step_iteration(function, op)
            case ir.NumericNext(_, value, valid, loop):
                if function.unrolled and function.unrolled[-1].loop == loop:
                    self.counted_run(function, op)
                    return
                self.add(self.v(function, value), NUMBER)
                self.add(self.v(function, valid), BOOLEAN)
            case ir.CallsSelf(result, _):
                self.add(self.v(function, result), BOOLEAN)
            case ir.NumericState() | ir.Line():
                pass
            case _:
                raise AssertionError(op)

    def function(self, function: Context) -> None:
        if not self.once(("function", function)):
            return
        lowered = self.functions[function]
        if isinstance(function, Context):
            self.effect_graph.running(function)
            self.field_forwarding.running(function)
        self.operations_run(function, lowered.blocks)
        bindings = self.carried(lowered)
        _definitions, _origins, predecessors = self.function_layout(lowered)
        entry_index = lowered.blocks[0].index
        for block in lowered.blocks:
            self.block_definitions[function, block.index] = block
            # a block one other block leads to starts with what that one's variables held when it ended, which
            # activate_edge hands it, so only blocks where paths meet need nodes of their own for every variable
            if block.index != entry_index and len(set(predecessors[block.index])) == 1:
                continue
            self.block_bindings[function, block.index] = {
                binding: self.nodes.binding_at[function, block.index, binding] for binding in bindings}
        entry = self.block_bindings[function, lowered.blocks[0].index]
        for binding in bindings:
            if binding in lowered.params:
                self.edge(self.nodes.param[function, lowered.params.index(binding)], entry[binding])
            elif isinstance(binding, GlobalRef):
                self.global_input(function, binding.name, entry[binding])
            else:
                self.add(entry[binding], NIL_VALUE)
        self.activate(function, lowered.blocks[0].index)

    def operations_run(self, function: Context, blocks: Iterable[ir.Block[ir.Solved]]) -> None:
        """What the code of blocks, which function runs, gives several values at, the steps of its generic fors,
        and how many results each builtin call there whose count doesn't vary gives."""
        blocks = tuple(blocks)
        self.bundles |= {(function, op.result) for block in blocks for op in block.operations
                         if isinstance(op, (ir.Call, ir.Variadic, ir.IterationStep))}
        self.steps |= {(function, op.result) for block in blocks for op in block.operations
                       if isinstance(op, ir.IterationStep)}
        made = {result for block in blocks for op in block.operations for result in ir.results(op)}
        lowered = self.functions[function]
        for call in lowered.calls.values():
            if isinstance(call.target, ir.Builtin) and (function, call.result) not in self.bundles \
                    and (not function.unrolled or call.result in made):
                arity = ResultCount(len(call.arguments.prefix)) if call.arguments.tail is None else VARYING
                count = self.facts[call.target.name].results_for(arity, len(call.arguments.prefix))
                if count != VARYING:
                    self.watch(self.v(function, call.result),
                               lambda _new, result=call.result, known=count:
                               self.add_count(("b", function, result), known))

    def carried(self, lowered: ir.Function[ir.Solved]) -> frozenset:
        """The variables and cells the function's blocks carry from one to the next."""
        found = self.function_bindings.get(lowered.index)
        if found is not None:
            return found
        bindings = {binding for binding in lowered.params if not binding.var.boxed}
        for block in lowered.blocks:
            for op in block.operations:
                if isinstance(op, (ir.Load, ir.Store)):
                    binding = op.binding
                    if isinstance(binding, GlobalRef) and binding.name != "_ENV" or isinstance(binding, ir.Cell) or isinstance(binding, LocalRef) and not binding.var.boxed:
                        bindings.add(binding)
                    if isinstance(binding, EnvRef) and isinstance(binding.env, LocalRef) and not binding.env.var.boxed:
                        bindings.add(binding.env)
        found = self.function_bindings[lowered.index] = frozenset(bindings)
        return found

    def globals_written(self, written: frozenset, after: dict[Str, NodeId]):
        """An operation wrote the globals named in written, so each node after it in after can be what was written."""
        if Primitive.STRING in written:
            for name, target in after.items():
                self.edge(self.field(GLOBALS, name.value), target)
                self.edge(self.strings(GLOBALS), target)
            return
        for name in written:
            written_to = after.get(name)
            if written_to is not None:
                self.edge(self.field(GLOBALS, name.value), written_to)

    def activate_edge(self, function: Context, predecessor: int, target: int):
        """The edge from predecessor, which ran in function, to target, in the frame target runs in: the frame of
        the loop a run of which it starts next, the loop's first frames where it enters one whose runs are solved
        apart, or else the frame of the loops target is in."""
        if not self.once(("edge", function, predecessor, target)):
            return
        lowered = self.functions[function]
        by_header, by_loop, _starts = self.loop_layout(lowered)
        frame = function
        while frame.unrolled and target not in by_loop[frame.unrolled[-1].loop].blocks:
            frame = frame.parent
        if frame.unrolled and target == by_loop[frame.unrolled[-1].loop].header:
            self.next_run(function, predecessor, frame)
            return
        shape = by_header.get(target)
        if shape is not None and predecessor == shape.preheader:
            assert frame == function, "a loop is entered from the frame its preheader ran in"
            self.enter_loop(frame, shape)
            return
        self.take_edge(function, predecessor, frame, target)

    # ---- loops solved a run at a time ----

    def loop_layout(self, lowered: ir.Function[ir.Solved]) \
            -> tuple[dict[int, LoopShape], dict[int, LoopShape], dict[int, int]]:
        """The function's loops whose runs can be solved apart, by header block and by loop, and the block each
        generic for starts in."""
        found = self.shapes.get(lowered.index)
        if found is None:
            by_header = loop_shapes(lowered)
            starts = {op.loop: block.index for block in lowered.blocks for op in block.operations
                      if isinstance(op, ir.IterationStart)}
            found = self.shapes[lowered.index] = (by_header, {shape.loop: shape for shape in by_header.values()},
                                                  starts)
        return found

    def loop_walks(self, frame: Context, loop: int) -> NodeId:
        """What the generic for loop was found to be in the frame that started it where frame runs."""
        return self.nodes.loop_walks[self.ran_in(frame, self.loop_layout(self.functions[frame])[2][loop]), loop]

    def ran_in(self, frame: Context, block: int) -> Context:
        """The frame that runs block where frame runs: frame, or the one around it whose loop block is in."""
        if not frame.unrolled:
            return frame
        _by_header, by_loop, _starts = self.loop_layout(self.functions[frame])
        while frame.unrolled and block not in by_loop[frame.unrolled[-1].loop].blocks:
            frame = frame.parent
        return frame

    def value_frame(self, frame: Context, value: ir.Value) -> Context:
        """The frame whose node of value a frame's code reads: the frame that ran the code making it."""
        made = self.function_layout(self.functions[frame])[1].get(value)
        return frame.root if made is None else self.ran_in(frame, made)

    def frame_block(self, frame: Context, block: int) -> None:
        """A block a frame runs: with nodes of its own for each variable where paths meet."""
        lowered = self.functions[frame]
        predecessors = self.function_layout(lowered)[2]
        self.block_definitions[frame, block] = self.block_definitions[frame.root, block]
        if len(set(predecessors[block])) != 1:
            self.block_bindings[frame, block] = {
                binding: self.nodes.binding_at[frame, block, binding] for binding in self.carried(lowered)}

    def loop_frame(self, frame: Context, shape: LoopShape, index: int) -> Context:
        """The frame of the index-th run of the loop entered in frame, or of every run from there on for the last
        one solved apart."""
        made = self.frames.get((frame, shape.loop, index))
        if made is not None:
            return made
        found = self.frames[frame, shape.loop, index] = frame.run(shape.loop, index)
        self.frame_weights[found] = self.frame_weights.get(frame, 1) * max(1, self.loop_runs[frame, shape.loop])
        lowered = self.functions[frame]
        self.functions[found] = lowered
        self.infos[found] = self.infos[frame]
        self.context_frames[frame.root].append(found)
        if frame.root in self.retired:
            self.retired.add(found)
        self.operations_run(found, (self.block_definitions[frame.root, block] for block in sorted(shape.blocks)))
        # what the run's code calls yields to the coroutines the loop's frame runs in, and writes its globals
        self.edge(self.nodes.coroutines[frame], self.nodes.coroutines[found])
        self.edge(self.nodes.global_writes[found], self.nodes.global_writes[frame])
        self.field_forwarding.running(found)
        return found

    def run_counts(self, shape: LoopShape, site: int) -> list[int]:
        """How many runs the loop makes over a table of site at each length known for it."""
        if site not in self.dense_sites:
            return []
        lengths = [length.n for length in self.held(self.nodes.lengths[site]) if length.n is not None]
        if isinstance(shape.walk, Walked):
            return lengths
        first, stride = shape.walk.first, shape.walk.stride
        return [0 if n << 16 < first else ((n << 16) - first) // stride + 1 for n in lengths]

    def unknown_length(self, site: int) -> bool:
        """Whether a table of site can be of a length the solve doesn't know: not built at a known one, or resized
        since."""
        return site not in self.dense_sites or Length(None) in self.held(self.nodes.lengths[site]) \
            or bool(self.bits_held(self.resized(site)))

    def loop_tables(self, frame: Context, shape: LoopShape) -> NodeId:
        """What the loop entered in frame walks, or measures the length of."""
        if isinstance(shape.walk, Walked):
            return self.v(frame, shape.walk.start.result)
        return self.v(frame, shape.walk.measured)

    def enter_loop(self, frame: Context, shape: LoopShape) -> None:
        """The loop entered in frame runs as its own code in frame, or a run at a time in frames of its own
        (loop_frame), each taking the element at its position of each table it walks. Which of them is decided once
        the solve has nothing else to do, from what it holds then:
        the runs are solved apart where the body names something of `_ENV` or of a table that escaped
        (unrolling._named_owners), whose names the rest of the cart reads by. As many runs are solved apart as, those
        of the loops around it multiplied in, an access keeps the names of apart (MEGAMORPHIC), and the runs past
        them as one, whose names would merge anyway. A table
        escapes and a table's length grows as the solve goes on, and neither way of running the loop can be undone,
        so decided as they came, the loop would run as it does by the order the solve took its work in. A table of a
        length not known, or which a metamethod, holes or the characters of a string could give the loop other
        elements than its positions', is walked by the loop's own code in frame whatever was decided, as is
        everything for a loop that is no builtin's. A generic for is each loop it was found to be (walks_of), so its
        runs are solved apart for the builtins' that walk positions, and its own code walks it for any other."""
        if not self.once(("loop", frame, shape.loop)):
            return
        # the header runs up to its step even where the loop never finds what it walks, which then never gives
        # anything: as far as the solve of the loop's own code reaches it
        header = self.block_definitions[frame.root, shape.header]
        steps = [offset for offset, op in enumerate(header.operations) if isinstance(op, ir.IterationStep)]
        for offset in range(steps[0] + 1 if steps else len(header.operations) + 1):
            self.points.add((frame, shape.header, offset))
        weight = self.frame_weights.get(frame, 1)
        # whether the loop's own code walks it, whether its runs are solved apart, and whether a decision between
        # them waits for the solve to rest
        generic_entered = unrolled_entered = False
        waiting = False

        def generic() -> None:
            nonlocal generic_entered
            if generic_entered:
                return
            generic_entered = True
            self.take_edge(frame, shape.preheader, frame, shape.header)

        def unrolled(runs: int) -> None:
            nonlocal unrolled_entered
            unrolled_entered = True
            self.loop_runs[frame, shape.loop] = runs
            # the blocks the loop leaves to are entered from every run
            for block in shape.blocks:
                for successor in ir.successors(self.block_definitions[frame.root, block].end):
                    if successor in shape.blocks:
                        continue
                    leaving = self.ran_in(frame, successor)
                    if (leaving, successor) not in self.block_definitions:
                        self.block_definitions[leaving, successor] = self.block_definitions[frame.root, successor]
                    if (leaving, successor) not in self.block_bindings:
                        self.block_bindings[leaving, successor] = {
                            binding: self.nodes.binding_at[leaving, successor, binding]
                            for binding in self.carried(self.functions[frame])}
            self.take_edge(frame, shape.preheader, self.loop_frame(frame, shape, 1), shape.header)
        tables = self.loop_tables(frame, shape)
        sites: list[int] = []
        walks = self.nodes.loop_walks[frame, shape.loop] if isinstance(shape.walk, Walked) else None

        def walked_kinds() -> frozenset[ir.IteratorKind]:
            if walks is None:
                return frozenset()
            return frozenset(walk.kind for walk in self.held(walks)
                             if isinstance(walk, Walking) and walk.kind in UNROLLED_WALKS)

        def decide() -> Optional[Callable[[], None]]:
            nonlocal waiting
            waiting = False
            # a context retired meanwhile runs nothing more: the context its calls left it for runs the loop
            if generic_entered or unrolled_entered or frame.root in self.retired:
                return None
            # a generic for waits for a builtin's loop that walks positions, and is decided as the solve next rests
            if walks is not None and not walked_kinds():
                return None
            if not self.held(tables) or any(not self.held(self.nodes.lengths[site]) for site in sites):
                return None
            counts = [count for site in sites for count in self.run_counts(shape, site)]
            if not counts or not self.named_outside(frame, shape):
                # only what no run of the loop walks, or nothing a run names apart
                return generic
            # past the runs an access keeps the names of apart (MEGAMORPHIC), those of the loops around it
            # multiplied in, the rest of the runs are solved as one, whose names merge as they would anyway
            return partial(unrolled, min(max(counts), MEGAMORPHIC // weight))

        def wanted(_new: object = None) -> None:
            nonlocal waiting
            if waiting or generic_entered or unrolled_entered:
                return
            waiting = True
            self.unrolls_at_rest.append(decide)
        if isinstance(shape.walk, Counted):
            def counted(new: frozenset[AbstractValue]) -> None:
                if any(not isinstance(value, Table) for value in new):
                    generic()
                wanted()
            self.watch(tables, counted)

            def measured(site: int) -> None:
                sites.append(site)

                def check(_new: frozenset[AbstractValue]) -> None:
                    if self.unknown_length(site) or self.bits_held(self.handlers(site, b"__len")):
                        generic()
                    wanted()
                for node in (self.nodes.lengths[site], self.resized(site), self.handlers(site, b"__len")):
                    self.watch(node, check)
                check(frozenset())
            self.each_table(tables, measured)
            return
        assert walks is not None

        def check(site: int) -> None:
            found = walked_kinds()
            if not found:
                return
            if self.unknown_length(site):
                generic()
            elif any(kind.visit == ir.Visit.ELEMENTS for kind in found) and (
                    self.bits_held(self.scattered(site)) or self.bits_held(self.elements(site)) & self.nil_bit):
                # all() steps past a nil, so an element can be any later position's
                generic()
            elif any(kind.metamethod is not None
                     and kinds(self.held(self.handlers(site, kind.metamethod))) & (FUN | TAB) for kind in found):
                # __ipairs takes the loop over with what it gives
                generic()
            wanted()

        def values(held: frozenset[AbstractValue]) -> None:
            found = walked_kinds()
            if not found:
                return
            if any(kind.visit == ir.Visit.ELEMENTS for kind in found) and any(map(walks_characters, held)):
                generic()
            wanted()

        def walked(new: frozenset[AbstractValue]) -> None:
            # the loops of anything else it was found to be are walked by its own code, beside the runs
            if any(not isinstance(walk, Walking) or walk.kind not in UNROLLED_WALKS for walk in new):
                generic()
            values(self.held(tables))
            for site in sites:
                check(site)
        self.watch(walks, walked)
        # a table the loop walks is checked as it comes (table), and when what walks it is found (walked)
        self.watch(tables, values)

        def table(site: int) -> None:
            sites.append(site)
            for node in (self.nodes.lengths[site], self.resized(site), self.scattered(site), self.elements(site),
                         self.handlers(site, b"__ipairs")):
                self.watch(node, lambda _new, site=site: check(site))
            check(site)
        self.each_table(tables, table)

    def named_outside(self, frame: Context, shape: LoopShape) -> bool:
        """Whether a table the loop entered in frame names something of by what a run takes is `_ENV` or one that
        escaped (a table the root holds), as the solve has them now."""
        globals_bit = self.bits({Table(GLOBALS)})
        escaped = self.bits_held(self.top_root) & self.table_bits if self.top_root is not None else 0
        for owner in shape.owners:
            match owner:
                case Environment():
                    return True
                case Outside(value):
                    node = self.v(frame, value)
                case AtEntry(binding):
                    bound = self.exit_bindings[frame, shape.preheader].get(binding)
                    node = bound if bound is not None else self.binding_node(frame, binding)
                    assert node is not None, "a variable the body reads is held where the loop is entered"
            if self.bits_held(node) & (globals_bit | escaped):
                return True
        return False

    def next_run(self, source: Context, predecessor: int, frame: Context) -> None:
        """The edge from predecessor, which ran in source, back to the header of the loop of frame's run: to the
        next run's frame while a table it walks can reach this run's position, the frame of the rest past the last run solved
        apart, which goes on in its own."""
        iteration = frame.unrolled[-1]
        outer = frame.parent
        _by_header, by_loop, _starts = self.loop_layout(self.functions[frame])
        shape = by_loop[iteration.loop]
        runs = self.loop_runs[outer, shape.loop]
        if iteration.index > runs:
            self.take_edge(source, predecessor, frame, shape.header)
            return

        def onward(site: int) -> None:
            def check(_new: frozenset[AbstractValue]) -> None:
                # the run past a table's last element is the one that finds it ended
                if any(count >= iteration.index for count in self.run_counts(shape, site)):
                    following = self.loop_frame(outer, shape, iteration.index + 1)
                    self.take_edge(source, predecessor, following, shape.header)
            self.watch(self.nodes.lengths[site], check)
            check(frozenset())
        self.each_table(self.loop_tables(outer, shape), onward)

    def run_step(self, frame: Context, op: ir.IterationStep[ir.Solved]) -> None:
        """The step of a run of a generic for solved apart: the element at the run's position of each table the
        loop walks whose length is known, or nil where the tables can end before it."""
        bundle = ("b", frame, op.result)
        self.add_count(bundle, VARYING)
        self.edge(self.pos(bundle, 0), self.v(frame, op.result))
        _by_header, by_loop, _starts = self.loop_layout(self.functions[frame])
        shape = by_loop[op.loop]

        def walked(new: frozenset[AbstractValue]) -> None:
            for walk in new:
                if isinstance(walk, Walking) and walk.kind in UNROLLED_WALKS \
                        and self.once(("run walk", frame, op.result, walk.kind)):
                    self.walk_run(frame, op, shape, walk.kind)
        self.watch(self.nodes.loop_walks[frame.parent, op.loop], walked)

    def walk_run(self, frame: Context, op: ir.IterationStep[ir.Solved], shape: LoopShape,
                 kind: ir.IteratorKind) -> None:
        outer = frame.parent
        index = frame.unrolled[-1].index
        runs = self.loop_runs[outer, shape.loop]
        rest = index > runs
        bundle = ("b", frame, op.result)
        targets = self.positions(bundle)
        valid_second = self.nodes.iteration_value[frame, op.result, 1]
        normal = self.nodes.normal[bundle]
        if kind.visit == ir.Visit.ELEMENTS:
            self.add(valid_second, NIL_VALUE)

        def ended() -> None:
            if self.once(("run ended", frame, op.result)):
                for target in targets:
                    self.add(target, NIL_VALUE)
        tables = self.loop_tables(outer, shape)

        def states(values: frozenset[AbstractValue]) -> None:
            if any(isinstance(value, Table) for value in values) or Primitive.NIL in values and kind.walks_nil:
                self.add(normal, {Primitive.TRUE})
            if Primitive.NIL in values and kind.walks_nil:
                ended()
        self.watch(tables, states)

        def walked(site: int) -> None:
            if site not in self.dense_sites:
                return
            # the rest past the last run solved apart take what positions past it hold, and what the table's
            # elements at no known position do
            elements = [self.position(site, index)] if not rest else \
                [self.position(site, at) for at in range(runs + 1, POSITION_KEYS + 1)] + [self.beyond(site)]

            def check(_new: frozenset[AbstractValue]) -> None:
                counts = self.run_counts(shape, site)
                if any(count >= index for count in counts) and self.once(("run element", frame, op.result, site)):
                    for element in elements:
                        if kind.visit == ir.Visit.SEQUENCE:
                            self.edge(element, targets[1])
                            self.edge_without(element, valid_second, NIL_VALUE)
                        else:
                            self.edge_without(element, targets[0], NIL_VALUE)
                    if kind.visit == ir.Visit.SEQUENCE:
                        self.add(targets[0], {Num(index << 16)} if not rest else NUMBER)
                    else:
                        self.stepped(site, ("iterator", frame, op.result))
                if rest or any(count < index for count in counts) or \
                        kind.visit == ir.Visit.SEQUENCE and self.bits_held(elements[0]) & self.nil_bit:
                    ended()
            self.watch(self.nodes.lengths[site], check)
            if kind.visit == ir.Visit.SEQUENCE and not rest:
                self.watch(elements[0], check)
            check(frozenset())
        self.each_table(tables, walked)

    def counted_run(self, frame: Context, op: ir.NumericNext[ir.Solved]) -> None:
        """The step of a run of a numeric for solved apart: its variable's value in that run, while a table whose
        length the loop counts to can be that long."""
        outer = frame.parent
        index = frame.unrolled[-1].index
        _by_header, by_loop, _starts = self.loop_layout(self.functions[frame])
        shape = by_loop[op.loop]
        walk = shape.walk
        assert isinstance(walk, Counted)
        runs = self.loop_runs[outer, shape.loop]
        rest = index > runs
        value, valid = self.v(frame, op.value), self.v(frame, op.valid)
        counter = NUMBER if rest else {Num(Fix32.wrapping(walk.first + (index - 1) * walk.stride).bits)}

        def measured(site: int) -> None:
            def check(_new: frozenset[AbstractValue]) -> None:
                counts = self.run_counts(shape, site)
                if any(count >= index for count in counts):
                    self.add(value, counter)
                    self.add(valid, {Primitive.TRUE})
                if rest or any(count < index for count in counts):
                    self.add(valid, {Primitive.FALSE})
            self.watch(self.nodes.lengths[site], check)
            check(frozenset())
        self.each_table(self.loop_tables(outer, shape), measured)

    def take_edge(self, leaving: Context, predecessor: int, function: Context, target: int):
        """The edge from predecessor, which ran in the frame leaving, to target in the frame function."""
        if not self.once(("cfg edge", leaving, predecessor, function, target)):
            return
        if function.unrolled and (function, target) not in self.block_definitions:
            self.frame_block(function, target)
        block = self.block_definitions[function, target]
        previous = self.exit_bindings[leaving, predecessor]
        # a block only this edge leads to takes the predecessor's nodes, and a node of its own only where the
        # branch narrows a variable
        shared = (function, target) not in self.block_bindings
        if shared:
            self.block_bindings[function, target] = {}
        incoming = self.block_bindings[function, target]
        restrictions = self.branch_restriction(leaving, predecessor, target)
        correlated: dict[LocalRef, tuple[Origin, ...]] = {}
        branch = self.block_definitions[leaving, predecessor].end
        if isinstance(branch, ir.Branch) and branch.yes != branch.no:
            lowered = self.functions[function]
            correlations = self.correlations.get(lowered.index)
            if correlations is None:
                correlations = self.correlations[lowered.index] = arm_narrowings(lowered)
            if correlations:
                correlated = dict(correlations.get(Arm(predecessor, target), ()))
        # the variables the branch narrows, each of which must hold something of a kind it lets through for the
        # branch to be taken: a branch narrowing one to nothing is never taken, and its block would otherwise run
        # with values that never come
        narrowed: list[tuple[NodeId, int]] = []
        for binding, origins in correlated.items():
            # a branch narrows only the variable it tests, never one the arm's correlations are of
            assert binding not in restrictions
            met = self.correlated(leaving, predecessor, target, binding, previous[binding], origins)
            if shared:
                incoming[binding] = met
            else:
                self.edge(met, incoming[binding])
        for binding, source in previous.items() if not correlated else \
                [(binding, source) for binding, source in previous.items() if binding not in correlated]:
            restriction = restrictions.get(binding)
            if restriction is None:
                if shared:
                    incoming[binding] = source
                else:
                    self.edge(source, incoming[binding])
                continue
            original, allowed = restriction
            current = source
            writes = []
            while current != original and current in self.global_previous:
                prior, changed, owner = self.global_previous[current]
                if owner != binding:
                    break
                writes.extend(changed)
                current = prior
            if current != original:
                if shared:
                    incoming[binding] = source
                else:
                    self.edge(source, incoming[binding])
                continue
            if shared:
                incoming[binding] = self.nodes.binding_at[function, target, binding]
            self.narrow(original, incoming[binding], allowed)
            narrowed.append((original, allowed.mask))
            if isinstance(binding, GlobalRef):
                name = self.global_name(binding.name)
                for changed in writes:
                    self.watch(changed, lambda new, dest=incoming[binding], name=name:
                               self.edge(self.field(GLOBALS, name.value), dest)
                               if name in new or Primitive.STRING in new else None)
                    self.watch(changed, lambda new, dest=incoming[binding]:
                               self.edge(self.strings(GLOBALS), dest) if Primitive.STRING in new else None)
        for op in block.operations:
            if isinstance(op, ir.Phi):
                for incoming_block, value in op.incoming:
                    if incoming_block != predecessor:
                        continue
                    branch = self.block_definitions[leaving, predecessor].end
                    if isinstance(branch, ir.Branch) and branch.value == value and branch.yes != branch.no:
                        falsy = NIL_VALUE if branch.condition == ir.Condition.NON_NIL else NIL_VALUE | {Primitive.FALSE}
                        self.watch(self.v(leaving, value),
                                   lambda new, dest=self.v(function, op.result), allowed=target == branch.yes, excluded=falsy:
                                   self.add(dest, new - excluded if allowed else new & excluded))
                    else:
                        self.edge(self.v(leaving, value), self.v(function, op.result))
        def taken():
            self.done.add(("taken edge", leaving, predecessor, target))
            self.effect_graph.edge_taken(function.function, predecessor, block)
            taken = self.taken.setdefault(function.function, set())
            if (predecessor, target) not in taken:
                taken.add((predecessor, target))
                self.field_forwarding.edge_taken(function.function, predecessor, target)
                self.absence.changed(function.function, predecessor)
                self.absence.changed(function.function, target)
            self.activate(function, target)
        if not narrowed:
            self.reactions.append((lambda _: taken(), self.bits({Primitive.TRUE})))
            return
        waiting = set(range(len(narrowed)))

        def passed(index: int, mask: int, new: frozenset):
            if index not in waiting or not any(kind(value) & mask for value in new):
                return
            waiting.discard(index)
            if not waiting:
                taken()
        for index, (original, mask) in enumerate(narrowed):
            self.watch(original, lambda new, index=index, mask=mask: passed(index, mask, new))

    def correlated(self, function: Context, predecessor: int, target: int, binding: LocalRef, source: NodeId,
                   origins: tuple[Origin, ...]) -> NodeId:
        """The node of what binding holds entering target from predecessor: what source holds that origins can give."""
        given = self.nodes.correlated_origins[function, predecessor, target, binding]
        for origin in origins:
            if isinstance(origin.source, Unset):
                self.add(given, NIL_VALUE)
                continue
            # the store the correlation found can be in any run of a loop solved apart, whose frames each hold
            # their own run's
            node = self.nodes.param[function.root, origin.source.index] if isinstance(origin.source, Parameter) \
                else self.root_value(function, origin.source)
            if origin.kinds == ANY:
                self.edge(node, given)
            else:
                self.watch(node, _Kinds(given, origin.kinds))
        met = self.nodes.correlated[function, predecessor, target, binding]
        self.edge_meet(source, given, met)
        return met

    def narrow(self, source: NodeId, dest: NodeId, narrowing: Narrowing):
        """dest gets what source holds that narrowing lets through."""
        if not narrowing.tests:
            self.watch(source, _Kinds(dest, narrowing.mask))
            return
        watched: set[int] = set()

        def refilter(_new):
            self.add(dest, {value for value in self.held(source) if kind(value) & narrowing.mask
                            and all(self.passes(test, value) for test in narrowing.tests)})

        def tables(new):
            # a test of a table reads its site's metatables and their __eq, and what each test compares with
            for value in new:
                if isinstance(value, Table) and value.site not in watched:
                    watched.add(value.site)
                    self.watch(self.shown(value.site), tables)
                    self.watch(self.handlers(value.site, b"__eq"), refilter)
            refilter(new)
        self.watch(source, tables)
        for test in narrowing.tests:
            self.watch(test.compared, tables)

    def passes(self, test: MetatableTest, value: AbstractValue) -> bool:
        """Whether getmetatable(value) == what test compares with can come out as the branch has it. Until both
        sides hold something, nothing does, and each value they gain can only let more through."""
        if isinstance(value, Table):
            metatables = self.held(self.shown(value.site))
        else:
            metatables = NIL_VALUE
        compared = self.held(test.compared)
        if any(isinstance(t, Table) and self.bits_held(self.handlers(t.site, b"__eq")) for t in metatables | compared):
            # an __eq can make tables equal or not whatever they are
            return bool(metatables) and bool(compared)
        if not metatables or not compared:
            return False
        # a value is surely the one it's compared with only when it is one Lua value, such as nil or the one table of
        # its site; a __metatable can be a string computed as the one compared with
        outcomes = raw_equality(metatables, compared, self.single_sites)
        return (Primitive.TRUE if test.equal else Primitive.FALSE) in outcomes

    def function_layout(self, lowered: ir.Function[ir.Solved]):
        """Each value's operation and block, and each block's predecessors, made once for every context of the
        function and every branch in it."""
        layout = self.layouts.get(lowered.index)
        if layout is None:
            definitions = {result: op for block in lowered.blocks for op in block.operations for result in ir.results(op)}
            origins = {result: block.index for block in lowered.blocks for op in block.operations for result in ir.results(op)}
            predecessors = {block.index: [] for block in lowered.blocks}
            for block in lowered.blocks:
                for successor in ir.successors(block.end):
                    predecessors[successor].append(block.index)
            layout = self.layouts[lowered.index] = (definitions, origins, predecessors)
        return layout

    def branch_restriction(self, function: Context, predecessor: int, target: int):
        lowered = self.functions[function]
        end = self.block_definitions[function, predecessor].end
        if not isinstance(end, ir.Branch) or end.yes == end.no:
            return {}
        definitions, origins, predecessors = self.function_layout(lowered)

        def tested(value: ir.Value, truth: bool, condition: ir.Condition) -> tuple[ir.Value, bool]:
            # a not is true exactly where its operand is falsy, so a branch on it tests the operand with the edges
            # swapped; a not is never nil, so only a truthiness test sees through it
            op = definitions.get(value)
            while condition == ir.Condition.TRUTHY and isinstance(op, ir.Compute) and op.operator == ir.Operator.NOT:
                value, truth = op.inputs[0], not truth
                op = definitions.get(value)
            return value, truth

        def predicate(value, truth, condition=ir.Condition.TRUTHY):
            value, truth = tested(value, truth, condition)
            mask = ~(NIL if condition == ir.Condition.NON_NIL else NIL | FALSE) if truth else (
                NIL if condition == ir.Condition.NON_NIL else NIL | FALSE)
            op = definitions.get(value)
            if isinstance(op, ir.Compute) and op.operator in (ir.Operator.EQUAL, ir.Operator.NOT_EQUAL):
                equal = truth == (op.operator == ir.Operator.EQUAL)
                tags = {b'nil': NIL, b'boolean': BOOL, b'number': NUM, b'string': STR,
                        b'table': TAB, b'function': FUN, b'thread': THREAD}
                for candidate, literal in (op.inputs, op.inputs[::-1]):
                    if literal not in lowered.constants:
                        continue
                    constant = lowered.constants[literal]
                    tag = tags.get(constant) if isinstance(constant, bytes) else None
                    picked = definitions.get(candidate)
                    if isinstance(picked, ir.Pick) and picked.index == 0:
                        candidate = picked.bundle
                    call = definitions.get(candidate)
                    if tag is not None and isinstance(call, ir.Call) and isinstance(call.target, ir.Builtin) \
                            and call.target.name == 'type' and len(call.arguments.prefix) == 1 and call.arguments.tail is None:
                        value = call.arguments.prefix[0]
                        mask = tag if equal else ~tag
                        break
                    if constant is None or isinstance(constant, bool):
                        value = candidate
                        tag = NIL if constant is None else TRUE if constant else FALSE
                        mask = tag if equal else ~tag
                        break
                else:
                    for candidate, compared in (op.inputs, op.inputs[::-1]):
                        picked = definitions.get(candidate)
                        if isinstance(picked, ir.Pick) and picked.index == 0:
                            candidate = picked.bundle
                        call = definitions.get(candidate)
                        if isinstance(call, ir.Call) and isinstance(call.target, ir.Builtin) \
                                and call.target.name == 'getmetatable' and len(call.arguments.prefix) == 1 \
                                and call.arguments.tail is None:
                            value = call.arguments.prefix[0]
                            loaded = self.load_bindings.get((function, value))
                            if loaded is None:
                                return None
                            test = MetatableTest(self.v(function, compared), equal)
                            return (*loaded, Narrowing(~0, (test,)), origins[value])
            loaded = self.load_bindings.get((function, value))
            return (*loaded, Narrowing(mask), origins[value]) if loaded is not None else None

        value, truth = tested(end.value, end.yes == target, end.condition)
        op = definitions.get(value)
        if not isinstance(op, ir.Phi):
            found = predicate(value, truth, end.condition)
            if found is None:
                return {}
            binding, source, mask, _origin = found
            return {binding: (source, mask)}

        candidates = []
        for source, value in op.incoming:
            incoming_end = self.block_definitions[function.root, source].end
            if isinstance(incoming_end, ir.Branch) and incoming_end.value == value and incoming_end.yes != incoming_end.no:
                taken = incoming_end.yes == predecessor
                known = taken if incoming_end.condition == end.condition else (
                    False if incoming_end.condition == ir.Condition.NON_NIL and not taken else
                    True if incoming_end.condition == ir.Condition.TRUTHY and taken else None)
                if known is not None and known != truth:
                    continue
            candidates.append((source, value))
        if len(candidates) != 1:
            return {}
        source, value = candidates[0]
        path = [predecessor, source]
        found = [predicate(value, truth, end.condition)]
        seen = set(path)
        while len(predecessors[source]) == 1:
            prior = predecessors[source][0]
            if prior in seen:
                break
            prior_end = self.block_definitions[function.root, prior].end
            if isinstance(prior_end, ir.Branch) and prior_end.yes != prior_end.no:
                found.append(predicate(prior_end.value, prior_end.yes == source, prior_end.condition))
            path.append(prior)
            seen.add(prior)
            source = prior
        path.reverse()
        restrictions = {}
        for constraint in found:
            if constraint is None:
                continue
            binding, original, mask, origin = constraint
            if origin not in path or self.exit_bindings.get((function, origin), {}).get(binding) != original:
                continue
            later = path[path.index(origin) + 1:]
            # a block of the path another frame ran has no nodes of its own here
            if any((function, block) not in self.block_bindings or self.exit_bindings.get((function, block), {}).get(binding) !=
                   self.block_bindings[function, block].get(binding) for block in later):
                continue
            current = self.exit_bindings[function, predecessor][binding]
            previous = restrictions.get(binding)
            restrictions[binding] = (current, mask if previous is None else previous[1] & mask)
        return restrictions

    def activate(self, function: int, index: int):
        if not self.once(("block", function, index)):
            return
        bindings = self.block_bindings[function, index].copy()
        self.continue_block(function, index, 0, bindings)

    def continue_block(self, function: Context, index: int, position: int, bindings: dict):
        block = self.block_definitions[function, index]
        for offset, op in enumerate(block.operations[position:], position):
            def suspend(signal):
                def resume(_values):
                    if self.once(("continuation", function, index, offset)):
                        self.continue_block(function, index, offset + 1, bindings)
                self.watch(signal, resume)

            self.points.add((function, index, offset))
            self.effect_graph.operation(function.root, op)
            ran = self.ran.setdefault(function.function, {})
            if id(op) not in ran:
                ran[id(op)] = op
                self.absence.changed(function.function, index)
            if isinstance(op, (ir.Call, ir.IterationStep, ir.LoadIndex, ir.StoreIndex, ir.Compute, ir.Load, ir.Store)):
                marker = id(op) if isinstance(op, (ir.StoreIndex, ir.Store)) else op.result
                point = (function, index, offset)
                self.operation_points[function, marker] = point
                writes = self.nodes.operation_writes[point]
                # reading or writing a variable runs no code, so only one through an _ENV table can change a global
                runs_code = not isinstance(op, (ir.Load, ir.Store)) or isinstance(op.binding, EnvRef)
                after: dict[Str, int] = {}
                for binding, source in list(bindings.items()) if runs_code else ():
                    if not isinstance(binding, GlobalRef):
                        continue
                    # nothing told the node after the last such operation apart from this one's, so it can be both
                    if source in self.unread_globals:
                        self.global_previous[source][1].append(writes)
                        after[self.global_name(binding.name)] = source
                        continue
                    target = self.nodes.global_after[function, index, offset, binding]
                    self.global_previous[target] = (source, [writes], binding)
                    self.unread_globals.add(target)
                    self.edge(source, target)
                    after[self.global_name(binding.name)] = target
                    bindings[binding] = target
                if after:
                    # one watcher for every global here: a function can use hundreds, at each of its operations
                    self.watch(writes, lambda new, after=after: self.globals_written(new, after))
            if isinstance(op, ir.Load) and isinstance(op.binding, EnvRef) and op.binding.env in bindings:
                self.read(("env", function, op.result), bindings[op.binding.env],
                          self.constant_node(frozenset({self.global_name(op.binding.name)})),
                          self.v(function, op.result), ir.IndexMode.LUA)
                suspend(self.nodes.normal_access[("env", function, op.result)])
                return
            if isinstance(op, ir.Store) and isinstance(op.binding, EnvRef) and op.binding.env in bindings:
                self.write(("env", function, id(op)), bindings[op.binding.env],
                           self.constant_node(frozenset({self.global_name(op.binding.name)})),
                           self.v(function, op.value), ir.IndexMode.LUA)
                suspend(self.nodes.normal_access[("env", function, id(op))])
                return
            if isinstance(op, ir.Load) and op.binding in bindings:
                self.unread_globals.discard(bindings[op.binding])
                self.edge(bindings[op.binding], self.v(function, op.result))
                self.load_bindings[function, op.result] = (op.binding, bindings[op.binding])
                continue
            if isinstance(op, ir.Store) and op.binding in bindings:
                bindings[op.binding] = self.v(function, op.value)
                if isinstance(op.binding, LocalRef):
                    self.edge(bindings[op.binding], self.var(op.binding.var))
                elif isinstance(op.binding, GlobalRef):
                    self.store(function, op)
                    self.add(self.nodes.global_writes[function], {self.global_name(op.binding.name)})
                continue
            if not isinstance(op, ir.Phi):
                self.operation(function, op)
            if isinstance(op, ir.Load) and isinstance(op.binding, EnvRef):
                suspend(self.nodes.normal_access[("env", function, op.result)])
                return
            if isinstance(op, ir.Store) and isinstance(op.binding, EnvRef):
                suspend(self.nodes.normal_access[("env", function, id(op))])
                return
            if isinstance(op, (ir.Call, ir.IterationStep)):
                suspend(self.nodes.normal[("b", function, op.result)])
                return
            if isinstance(op, ir.LoadIndex):
                suspend(self.nodes.normal_access[("load", function, op.result)])
                return
            if isinstance(op, ir.StoreIndex):
                suspend(self.nodes.normal_access[("store", function, id(op))])
                return
            if isinstance(op, (ir.Compute, ir.Random, ir.SetMetatable)):
                signal = self.nodes.normal_operation[function, op.result]
                self.watch(self.v(function, op.result), lambda _new: self.add(signal, {Primitive.TRUE}))
                suspend(signal)
                return
        self.points.add((function, index, len(block.operations)))
        self.absence.ended_block(function.function, index)
        self.exit_bindings[function, index] = bindings
        # the blocks after this one start from these nodes, which their operations mustn't add to
        self.unread_globals.difference_update(bindings.values())
        match block.end:
            case ir.Jump(following):
                self.activate_edge(function, index, following)
            case ir.Branch(value, yes, no, condition):
                def branch(values):
                    falsy = NIL_VALUE if condition == ir.Condition.NON_NIL else NIL_VALUE | {Primitive.FALSE}
                    if values - falsy:
                        self.activate_edge(function, index, yes)
                    if values & falsy:
                        self.activate_edge(function, index, no)
                self.watch(self.v(function, value), branch)
            case ir.Return(values, _):
                # a frame's return is its context's
                self.spread(function, values, ("ret", function.root))
                self.add(self.nodes.normal_return[function.root], {Primitive.TRUE})

    # ---- builtins ----

    def cart_named(self, new: frozenset):
        for value in new:
            if isinstance(value, Str):
                self.cart_names.add(value.value)
            # reload() without a cart reads its own, and load() of nil fails without loading anything
            elif value != Primitive.NIL:
                self.cart_names_unknown = True

    def split_pieces(self, site: int, args: list[NodeId], arity: tuple) -> None:
        """The pieces split gives of each choice of what its arguments hold and how many there are: of a constant
        text by a constant separator each piece the evaluator splits it into, at its position, and of anything else
        pieces of their kinds at any position."""
        lengths = self.nodes.lengths[site]
        unknown_length = self.bits({Length(None)})

        # what an argument gains is split with everything the others hold: what it held before was split with them
        # already
        def react(position: int, new: frozenset[AbstractValue]) -> None:
            held = [new if i == position else self.held(node) for i, node in enumerate(args)]
            passed = self.counts.get(arity)
            if passed is None:
                return
            # split converts unless the call passes false or nil for it: a nil it doesn't pass converts
            nil_converts = {True, False} if passed.value is None else {passed.value < 3}
            conversions = {flag for convert in held[2]
                           for flag in (nil_converts if convert == Primitive.NIL else {convert != Primitive.FALSE})}
            every_kind = NUMBER | STRING if True in conversions else STRING
            # an unknown length is any length, and every position holds what any position does then
            # (ArrayFacts.within): what a choice adds then changes no answer, so a cart splitting many texts by many
            # separators stops early
            open_kinds = self.bits_held(self.unpositioned(site)) & self.bits(every_kind) != self.bits(every_kind)
            open_lengths = not self.bits_held(lengths) & unknown_length
            if not open_kinds and not open_lengths:
                return
            # the pieces in the order of the texts and separators, as the order values are first met numbers them
            anywhere: dict[AbstractValue, None] = {}
            placed: dict[int, dict[AbstractValue, None]] = defaultdict(dict)
            found: set[Length] = set()
            for text in self.met_order(held[0]):
                if not splits(text):
                    continue
                for separator in self.met_order(held[1]):
                    for converting in sorted(conversions):
                        pieces = self.split_shape(text, separator, converting)
                        if pieces is None:
                            anywhere.update(dict.fromkeys(NUMBER | STRING if converting else STRING))
                            found.add(Length(None))
                            continue
                        found.add(Length(len(pieces)))
                        for index, piece in enumerate(pieces, 1):
                            (placed[index] if index <= POSITION_KEYS else anywhere)[piece] = None
                if Length(None) in found and anywhere.keys() >= every_kind:
                    break
            self.add(self.unpositioned(site), anywhere)
            for index, there in placed.items():
                self.add(self.position(site, index), there)
            self.add(lengths, frozenset(found))
        for position, node in enumerate(args):
            self.watch(node, partial(react, position))
        self.watch_count(arity, lambda _count: react(0, self.held(args[0])))

    def split_shape(self, text: AbstractValue, separator: AbstractValue, converting: bool) \
            -> Optional[tuple[AbstractValue, ...]]:
        """The pieces split gives of text by separator, converting those reading as numbers if converting, or None
        where they aren't constants."""
        # each choice comes again for every value another argument gains
        if (text, separator, converting) in self.split_shapes:
            return self.split_shapes[text, separator, converting]
        found: Optional[tuple[AbstractValue, ...]] = None
        if text not in (Primitive.NUMBER, Primitive.STRING) and separator not in (Primitive.NUMBER, Primitive.STRING):
            # pico-8 splits at commas by anything that is neither text nor a number
            by = folded(separator) if isinstance(separator, (Num, Str)) else None
            evaluation = self.folder.fold("split", (folded(text), by, converting))
            if evaluation is not None and isinstance(evaluation.results[0], FoldedTable):
                pieces = evaluation.results[0].array
                # past FOLDED_PIECES its numbers are any number, as folded_value has a folded table's
                shaped = len(pieces) > FOLDED_PIECES
                found = tuple(Primitive.NUMBER if shaped and isinstance(piece, int) else constant(piece)
                              for piece in pieces if not isinstance(piece, FoldedTable))
                assert len(found) == len(pieces), "split gives a table of strings and numbers"
                self.made_texts.update(piece.value for piece in found if isinstance(piece, Str))
        self.split_shapes[text, separator, converting] = found
        return found

    def key_value(self, value: AbstractValue) -> KeyValue:
        """A value as a context's key names it: a table, iterator or coroutine a context keyed by facts made as what
        made it, its constructor or the builtin call, once that context is KEY_DEPTH deep, so that a context can't
        be keyed by what a context keyed by it made, and so on without end; a number as any number, as an argument
        holding one now can hold any later; anything else as itself."""
        match value:
            case Num():
                return Primitive.NUMBER
            case Table(site) | Iterator(site) | Coroutine(site) if self.fact_sites.get(site, -1) >= KEY_DEPTH:
                if site in self.builtin_names:
                    return BuiltinMade(type(value), self.builtin_names[site])
                return Table(self.constructors[site])
        return value

    def syntactic_value(self, value: AbstractValue) -> AbstractValue:
        """A value as the source has it: a context's table as its constructor's. How many values a call or a chain
        reaches before it's merged counts these, as the tables of more contexts are no more for it to follow apart."""
        if isinstance(value, Table) and value.site in self.constructors:
            return Table(self.constructors[value.site])
        return value

    def context_site(self, constructor: int, context: Context) -> int:
        # the runs of a loop solved apart build their tables at one site, as the loop does: a table each run built
        # apart would be as many tables to everything the loop hands them to
        context = context.root
        found = self.context_sites.get((constructor, context))
        if found is not None:
            return found
        found = self.context_sites[constructor, context] = self.first_context_site + self.later_sites
        self.later_sites += 1
        self.constructors[found] = constructor
        if context.site[0] == "facts":
            self.fact_sites[found] = self.context_depth[context]
            if context.function in self.relevance.factories:
                self.made_sites[found] = context
                self.guarded |= self.bits((Table(found),))
        if constructor in self.single_constructors:
            self.single_sites.add(found)
        return found

    def builtin_site(self, key: tuple) -> int:
        key = tuple(part.root if isinstance(part, Context) else part for part in key)
        found = self.builtin_sites.get(key)
        if found is None:
            found = self.builtin_sites[key] = self.first_builtin_site - len(self.builtin_sites)
            self.builtin_names[found] = tuple(part.function if isinstance(part, Context) else part for part in key)
            maker = _fact_context(key)
            if maker is not None:
                self.fact_sites[found] = self.context_depth[maker]
        return found

    def converted_with_tostr(self, key: tuple, argument: NodeId) -> None:
        """A builtin call turning argument into text with the global tostr calls what the cart stores there."""
        converter = self.pos(("tostr",) + key, 0)
        stored = self.field(GLOBALS, b"tostr")
        self.edge(stored, converter)

        # once the cart stores into tostr by its name, a store by a computed key can reach it too (ValueFlow.tostr_replaced)
        def replaced(new):
            if any(value != Native("tostr") for value in new) and self.once(("tostr replaced", key)):
                self.edge(self.strings(GLOBALS), converter)
        self.watch(stored, replaced)
        self.invoke_each(key, converter, self.values_bundle(("tostr",) + key, [argument]), ("ignored",) + key)

    def builtin(self, name: str, args: list[NodeId], result: tuple, key: tuple, arity: ResultCount, fewest: int,
                called: BuiltinCall = BuiltinCall.THROUGH_VALUE):
        """A call of builtin `name`, passing `arity` arguments, at least `fewest` of them where that varies."""
        if self.facts[name].array_writes:
            self.each_table(args[0], lambda s: self.add(self.resized(s), {Primitive.TRUE}))
            # del and deli move the elements after the one they remove down, and leave no hole
            if name not in ("del", "deli"):
                self.each_table(args[0], lambda s: self.add(self.scattered(s), {Primitive.TRUE}))
        out = self.positions(result)
        normal = self.nodes.normal[result]
        builtin_count = self.facts[name].results_for(arity, fewest)
        entries = self.direct.get(name, ())
        needed = max((len(entry.entry.params) for entry in entries), default=0)
        tracked_args = [args[min(index, REST)] for index in range(needed)]
        def publish_count(_new):
            if not self.bits_held(normal):
                return
            if builtin_count != VARYING:
                self.add_count(result, builtin_count)
                return
            arity_found = self.counts.get(self.bundle_of(args[0]))
            if arity_found is None:
                return
            # what the call passes can settle a count that varies with it
            settled = self.facts[name].results_for(arity_found, fewest)
            if settled != VARYING:
                self.add_count(result, settled)
                return
            if any(not self.bits_held(node) for node in tracked_args):
                return
            types = [kinds(self.held(node)) for node in tracked_args]
            # an entry taking words is only for builtins whose results don't vary (builtins_from)
            entry = next((entry for entry in entries if entry.fits(arity_found, types, [False] * len(types))), None)
            if entry is None or entry.entry.nil_for_none:
                self.add_count(result, VARYING)
                return
            self.add_count(result, ResultCount(int(entry.entry.result.name != "NONE")))
        if name not in ("assert", "coresume", "yield", "setmetatable", "pairs", "ipairs"):
            self.add(normal, {Primitive.TRUE})
        # a call in the cart is a site of its own; a builtin the cart's values make run elsewhere (as __index, from
        # foreach) shares one per builtin, so the tables it makes can't make it run somewhere new forever
        site = self.builtin_site(key if key[0] == "call" else ("native", name))

        def gives(values: Iterable[AbstractValue], first: int = 0, last: int = REST) -> None:
            for j in range(first, last + 1):
                self.add(out[j], values)

        def nil_after(count):
            gives(NIL_VALUE, count)

        def generic() -> None:
            # split's and count's follow what they're given, which their own cases publish, and a folded call's is as
            # many as the evaluator gave (give_folded)
            if name not in ("split", "count", "pairs", "ipairs"):
                self.watch(normal, publish_count)
                self.watch_count(self.bundle_of(args[0]), publish_count)
                for argument in set(tracked_args):
                    self.watch(argument, publish_count)
            if self.facts[name].calls == Calls.TOSTR:
                self.converted_with_tostr(key, args[0])
            # load() names the cart to start first, reload() the one to read from fourth
            named = {"load": 0, "reload": 3}.get(name)
            if named is not None:
                self.watch(args[named], self.cart_named)
            match name:
                case "setmetatable":
                    given, installing = self.set_metatable(key, args[0], args[1])

                    def installed(_new: int) -> None:
                        if self.bits_held(given) and self.bits_held(installing) and self.once(("set result", key)):
                            self.edge(given, out[0])
                            self.add(normal, {Primitive.TRUE})
                    self.watch(given, _Tops(installed))
                    self.watch(installing, _Tops(installed))
                    nil_after(1)
                case "getmetatable":
                    def unset(new):
                        if any(not isinstance(value, Table) for value in new):
                            self.add(out[0], NIL_VALUE)
                    self.watch(args[0], unset)
                    self.each_table(args[0], lambda s: self.edge(self.shown(s), out[0]))
                    gives(NIL_VALUE, 1)
                case "rawget":
                    self.read(key, args[0], args[1], out[0], ir.IndexMode.RAW)
                    nil_after(1)
                case "rawset":
                    self.write(key, args[0], args[1], args[2], ir.IndexMode.RAW)
                    self.edge(args[0], out[0])
                    nil_after(1)
                case "next" | "inext":
                    def tables(s):
                        if name == "next":
                            self.edge(self.table_keys(s), out[0])
                            self.edge(self.entries(s), out[1])
                        else:
                            self.add(out[0], NUMBER)
                            self.edge(self.elements(s), out[1])
                    self.each_table(args[0], tables)
                    gives(NIL_VALUE)
                case "unpack":
                    unpacked = self.nodes.unpacked[result]
                    # unpack(t) gives t[1] to t[#t], so a position is nil only where a table can miss that element;
                    # given more arguments, it can start or end anywhere
                    for j in range(REST):
                        position = Range(j + 1, False, j + 1, False, 1, False, False)
                        self.each_table(args[0], partial(self.unpacked_missing, position, out[j]))
                    gives(NIL_VALUE, REST)

                    def bounded(count: ResultCount) -> None:
                        # each of the first results of unpack(t) is what t can hold at its position
                        if count == ResultCount(1):
                            if self.once(("unpacked at positions", result)):
                                self.each_table(args[0], partial(self.unpacked_at_positions, out, unpacked))
                            return
                        gives(NIL_VALUE)
                        # started anywhere, every element can be at any position: gathered first, a table's elements
                        # are one edge rather than one for each position
                        if self.once(("unpacked anywhere", result)):
                            for j in range(REST + 1):
                                self.edge(unpacked, out[j])
                            self.each_table(args[0], lambda s: self.edge(self.elements(s), unpacked))
                    self.watch_count(self.bundle_of(args[0]), bounded)
                case "select":
                    for j in range(REST + 1):
                        for source in args[1:]:
                            self.edge(source, out[j])
                    gives(NUMBER | NIL_VALUE)
                case "assert":
                    def asserted(values):
                        if values - (NIL_VALUE | {Primitive.FALSE}):
                            self.add(normal, {Primitive.TRUE})
                    self.watch(args[0], asserted)
                    for j in range(REST + 1):
                        self.edge(args[j], out[j])
                case "pack":
                    table = Table(site)
                    self.absence.made_with(site, (b"n",))
                    for source in args:
                        self.edge(source, self.unpositioned(site))
                    self.add(self.written_field(site, b"n"), NUMBER)
                    self.add(self.table_keys(site), NUMBER)
                    self.add(out[0], {table})
                    nil_after(1)
                case "ls":
                    self.add(self.unpositioned(site), STRING)
                    self.add(self.table_keys(site), NUMBER)
                    self.add(out[0], {Table(site)} | NIL_VALUE)
                    nil_after(1)
                case "split":
                    # what it gives for constants is the evaluator's (fold_builtin): this is what it gives for
                    # anything else
                    self.dense_sites.add(site)
                    self.add(self.table_keys(site), NUMBER)
                    self.split_pieces(site, args[:3], self.bundle_of(args[0]))

                    def split_result(texts):
                        if any(splits(text) for text in texts):
                            self.add(out[0], {Table(site)})
                            self.add_count(result, ResultCount(1))
                        if not all(splits(text) for text in texts):
                            self.add(out[0], NIL_VALUE)
                            self.add_count(result, ResultCount(0))
                    self.watch(args[0], split_result)
                    nil_after(1)
                case "all":
                    self.edge(args[0], self.nodes.iterated[site])
                    self.add(out[0], {Iterator(site)})
                    nil_after(1)
                case "pairs" | "ipairs":
                    iteration = ir.IteratorKind[name.upper()]

                    # a table gives the step, itself and the control value before its first key; nil gives one
                    # function of the builtin's own that gives nothing, and anything else is refused
                    def walked(new: frozenset[AbstractValue]) -> None:
                        if any(isinstance(value, Table) for value in new):
                            self.add(out[0], {Native("next" if name == "pairs" else "inext")})
                            self.add(out[2], NIL_VALUE if name == "pairs" else NUMBER)
                            self.add_count(result, ResultCount(3))
                            self.add(normal, {Primitive.TRUE})
                        if Primitive.NIL in new:
                            self.add(out[0], {EmptyIterator(iteration)})
                            gives(NIL_VALUE, 1, 2)
                            self.add_count(result, ResultCount(1))
                            self.add(normal, {Primitive.TRUE})
                    self.watch(args[0], walked)
                    self.each_table(args[0], lambda s: self.add(out[1], {Table(s)}))
                    metamethod = iteration.metamethod
                    assert metamethod is not None, "pairs and ipairs can be taken over"
                    triple = self.iteration_triple(("custom",) + key, metamethod, args[0])
                    for index in range(3):
                        self.edge(self.pos(triple, index), out[index])
                    nil_after(3)
                case "foreach":
                    each = self.positions(("each",) + key)
                    # a call is entered once it is known how many arguments it passes (_Solver.call_facts)
                    self.add_count(("each",) + key, ResultCount(1))
                    self.each_table(args[0], lambda s: (self.edge(self.elements(s), each[0]), self.stepped(s, key)))
                    def characters(new):
                        if any(map(walks_characters, new)):
                            self.add(each[0], STRING)
                    self.watch(args[0], characters)
                    gives(NIL_VALUE)
                    self.invoke_each(key, args[1], each, ("ignored",) + key)
                case "menuitem":
                    pressed = self.values_bundle(("menuitem",) + key, [NUMBER])
                    self.invoke_each(key, args[2], pressed, ("ignored",) + key)
                    gives(NIL_VALUE)
                case "add":
                    positioned = arity.value is None or arity.value > 2

                    def added(site: int) -> None:
                        self.edge(args[1], self.unpositioned(site))
                        self.add(self.table_keys(site), NUMBER)
                        if positioned:
                            # given a position too, it moves the elements from there on up one
                            self.elements_moved(site)
                    self.each_table(args[0], added)
                    self.edge(args[1], out[0])
                    nil_after(1)
                    gives(NIL_VALUE, 0, 0)
                case "del" | "count":
                    searched = self.nodes.searched[key]
                    self.edge(args[1], searched)
                    self.each_table(args[0], lambda s: self.edge(self.elements(s), searched))
                    if name == "del":
                        self.each_table(args[0], self.elements_moved)
                    self.compared(key, searched)
                    if name == "count":
                        # a table's count, or nothing for anything else
                        def counted(held):
                            if any(isinstance(value, Table) for value in held):
                                self.add(out[0], NUMBER)
                                self.add_count(result, ResultCount(1))
                            if any(not isinstance(value, Table) for value in held):
                                self.add(out[0], NIL_VALUE)
                                self.add_count(result, ResultCount(0))
                        self.watch(args[0], counted)
                        nil_after(1)
                        return
                    self.edge(args[1], out[0])
                    gives(NIL_VALUE)
                case "deli":
                    self.each_table(args[0], lambda s: self.edge(self.elements(s), out[0]))
                    self.each_table(args[0], self.elements_moved)
                    gives(NIL_VALUE)
                case "rnd":
                    def picks(new):
                        for o in new:
                            if isinstance(o, Table):
                                self.edge(self.elements(o.site), out[0])
                                self.add(out[0], NIL_VALUE)
                            else:
                                self.add(out[0], NUMBER)
                    self.watch(args[0], picks)
                    nil_after(1)
                case "cocreate":
                    # its body starts in a context of its own for each coroutine, so beyond a few contexts of the maker,
                    # those after share one coroutine rather than multiplying the maker's contexts into the body's
                    made = site
                    if key[0] == "call":
                        kept = self.coroutine_sites.setdefault((key[1].function, key[2]), set())
                        if site not in kept and len(kept) >= COROUTINE_CONTEXTS:
                            made = self.builtin_site(("cocreate", key[1].function, key[2]))
                        else:
                            kept.add(site)
                    self.edge(args[0], self.nodes.coroutine_body[made])
                    self.add(out[0], {Coroutine(made)})
                    nil_after(1)
                case "coresume":
                    resumed = self.shifted(key, args, 1)
                    # an error ending the coroutine comes back from coresume too, so the call always continues; the
                    # coroutine's yields continue only once it can suspend or finish
                    self.add(normal, {Primitive.TRUE})
                    suspended = self.nodes.suspended_or_finished[result]

                    def coroutines(new):
                        for c in new:
                            if not isinstance(c, Coroutine):
                                continue
                            finished = ("finished", c.site, key)
                            self.invoke_each(("start", c.site) + key, self.nodes.coroutine_body[c.site], resumed,
                                             finished)
                            self.edge(self.nodes.normal[finished], suspended)
                            self.edge(self.nodes.yield_control[c.site], suspended)
                            self.watch(suspended, lambda _new, site=c.site:
                                       self.add(self.nodes.resume_control[site], {Primitive.TRUE}))
                            for j in range(REST + 1):
                                self.edge(resumed[j], self.pos(("resumed", c.site), j))
                                self.edge(self.pos(("yielded", c.site), j), out[min(j + 1, REST)])
                                if j < REST:
                                    self.edge(self.pos(finished, j), out[j + 1])
                    self.watch(args[0], coroutines)
                    self.add(out[0], BOOLEAN)
                    gives(STRING | NIL_VALUE, 1)
                case "yield":
                    context = self.frame(key)
                    if context is not None:
                        def yielding(coroutines):
                            for coroutine in coroutines:
                                if not isinstance(coroutine, Coroutine):
                                    continue
                                self.add(self.nodes.yield_control[coroutine.site], {Primitive.TRUE})
                                self.edge(self.nodes.resume_control[coroutine.site], normal)
                                for j in range(REST + 1):
                                    self.edge(args[j], self.pos(("yielded", coroutine.site), j))
                                    self.edge(self.pos(("resumed", coroutine.site), j), out[j])
                        self.watch(self.nodes.coroutines[context], yielding)
                    gives(NIL_VALUE)
                case "trace":
                    # a message that isn't text comes back as it is, from the first argument or, after a coroutine, the
                    # second
                    self.add(out[0], STRING)
                    self.edge(args[0], out[0])
                    self.edge(args[1], out[0])
                    nil_after(1)
                case "costatus" | "type" | "tostr" | "tostring" | "chr" | "sub":
                    # type() gives nothing
                    if builtin_count != ResultCount(0):
                        self.add(out[0], STRING)
                    nil_after(1)
                    if name == "sub" or builtin_count != ResultCount(1):
                        gives(NIL_VALUE, 0, 0)
                case "tonum":
                    gives(NUMBER | NIL_VALUE, 0, 0)
                    nil_after(1)
                case "ord":
                    gives(NUMBER | NIL_VALUE)
                case "rawequal":
                    def compared(_new):
                        if self.bits_held(args[0]) and self.bits_held(args[1]):
                            self.add(out[0], raw_equality(self.held(args[0]), self.held(args[1]), self.single_sites))
                    self.watch(args[0], compared)
                    self.watch(args[1], compared)
                    nil_after(1)
                case "rawlen":
                    self.add(out[0], NUMBER)
                    nil_after(1)
                case _ if name in NUMERIC:
                    self.add(out[0], NUMBER)
                    nil_after(1)
                case _:
                    self.console(name, out, arity, fewest)

        if called != BuiltinCall.BY_NAME or not self.folder.folds(name):
            generic()
            return
        modelled = False

        def model() -> None:
            nonlocal modelled
            if not modelled:
                modelled = True
                self.generic_builtins.add(key)
                generic()
                for widen in self.handed_to[key]:
                    widen()
        if arity.value is not None:
            if arity.value > REST:
                model()
                return
            self.fold_builtin(name, args[:arity.value], key, result, site, model)
            return
        # the arguments end with a call's results, as many as it gives: taken once the solve has nothing else to
        # do, so a count that later varies leaves no folds it was taken for behind (fold_builtin)
        bundle = self.bundle_of(args[0])
        taken: Optional[ResultCount] = None

        def counted(count: ResultCount) -> None:
            if taken is not None and count != taken:
                model()
            if taken is not None or modelled:
                return
            if count.value is None or count.value > REST:
                model()
                return
            self.at_rest.append(lambda: None if taken is not None or modelled or self.counts[bundle] != count
                                else lambda: take(count))

        def take(count: ResultCount) -> None:
            nonlocal taken
            if taken is not None:
                return
            taken = count
            assert count.value is not None
            self.fold_builtin(name, args[:count.value], key, result, site, model)
        self.watch_count(bundle, counted)

    def handed_calls(self, function: int) -> frozenset[ir.Value]:
        found = self.handed_results.get(function)
        if found is not None:
            return found
        lowered = self.functions[function]
        builtin_calls = {op.result for block in lowered.blocks for op in block.operations
                         if isinstance(op, ir.Call) and isinstance(op.target, ir.Builtin)}
        uses: Counter[ir.Value] = Counter()
        tails: set[ir.Value] = set()
        for block in lowered.blocks:
            for item in [*block.operations, block.end]:
                uses.update(ir.operands(item))
                if isinstance(item, ir.Call) and isinstance(item.target, ir.Builtin) and item.arguments.tail is not None:
                    tails.add(item.arguments.tail)
        found = self.handed_results[function] = frozenset(value for value in tails & builtin_calls if uses[value] == 1)
        return found

    def handed_table(self, key: tuple[object, ...]) -> Optional[FoldedTable]:
        """The table the call of key is passed as all of another builtin call's results, if that call gave the one
        table everywhere it ran so far and never took its own model."""
        handed = self.handed.get(key)
        if handed is None or handed in self.generic_builtins or handed not in self.builtin_folds:
            return None
        results = self.builtin_folds[handed].results
        if len(results) != 1 or not isinstance(results[0], FoldedTable):
            return None
        return results[0]

    def folded_arguments(self, key: tuple[object, ...], nodes: list[NodeId]) -> Optional[tuple[Folded, ...]]:
        """The arguments of the call of key as the evaluator takes them, if each holds one constant, or is the
        table of a call handed to it (handed_table)."""
        found: list[Folded] = []
        table = self.handed_table(key)
        for node in nodes:
            bits = self.bits_held(node)
            if not bits or bits & (bits - 1):
                return None
            value = self.values[bits.bit_length() - 1]
            if isinstance(value, Table) and table is not None and value.site == self.builtin_site(self.handed[key]):
                found.append(table)
                continue
            if one_constant(frozenset({value})) is None:
                return None
            found.append(folded(value))
        return tuple(found)

    def met_order(self, values: Iterable[AbstractValue]) -> list[AbstractValue]:
        """Values the solve holds, in the order it first met them, which no hash seed changes."""
        return sorted(values, key=self.index.__getitem__)

    def constants_each(self, nodes: Iterable[NodeId]) -> Optional[list[list[AbstractValue]]]:
        """The constants each node holds, in the order the solve met them, if each holds only constants and no more
        than CONCATENATED_TEXTS of them."""
        found = []
        for node in nodes:
            bits = self.bits_held(node)
            if not bits or bits.bit_count() > CONCATENATED_TEXTS:
                return None
            values = self.met_order(self.decode_bits(bits))
            if any(one_constant(frozenset({value})) is None for value in values):
                return None
            found.append(values)
        return found

    def constants_held(self, nodes: Iterable[NodeId]) -> Optional[tuple[AbstractValue, ...]]:
        """The constant each node holds, if each holds one and nothing else."""
        found = []
        for node in nodes:
            bits = self.bits_held(node)
            if not bits or bits & (bits - 1):
                return None
            value = one_constant(frozenset({self.values[bits.bit_length() - 1]}))
            if value is None:
                return None
            found.append(value)
        return tuple(found)

    def fold_builtin(self, name: str, args: list[NodeId], key: tuple[object, ...], result: tuple[object, ...],
                     site: int, generic: Callable[[], None]) -> None:
        """A builtin call whose arguments each hold one constant gives what the evaluator does with them, and once
        one holds anything else what the builtin's own model gives. What the evaluator gave is taken only once the
        solve has nothing else to do and the arguments still hold the same, as every decision taken then is taken
        from the same sets whatever order the solve went in: taken as they came, the results of arguments that
        widen later would stay beside the model's, their count joined with its."""
        widened = False

        def widen() -> None:
            nonlocal widened
            if widened:
                return
            widened = True
            generic()
        handed = self.handed.get(key)
        if handed is not None:
            self.handed_to[handed].append(widen)
        evaluated = False

        def single(_new: frozenset[AbstractValue]) -> None:
            nonlocal evaluated
            if widened or not all(self.bits_held(node) for node in args):
                return
            constants = self.folded_arguments(key, args)
            if constants is None:
                widen()
                return
            # an argument only comes to hold more, so these are the constants taken before
            if evaluated:
                return
            evaluated = True
            evaluation = self.folder.fold(name, constants)
            if evaluation is None or any(isinstance(item, FoldedTable) and _nested(item)
                                         for item in evaluation.results):
                widen()
                return
            shaped = len(evaluation.results) > FOLDED_PIECES
            if shaped and any(isinstance(item, FoldedTable) for item in evaluation.results):
                widen()
                return
            found = evaluation

            # a table handed to it is no constant either once the call handing it takes its own model
            def decided() -> Optional[Callable[[], None]]:
                if self.folded_arguments(key, args) != constants:
                    return None
                if shaped:
                    return lambda: self.give_shaped(result, found)
                return lambda: self.give_folded(key, result, site, found)
            self.at_rest.append(decided)
        for node in set(args):
            self.watch(node, single)
        if not args:
            single(frozenset())

    def give_folded(self, key: tuple[object, ...], result: tuple[object, ...], site: int, evaluation: Evaluation) -> None:
        """What the evaluator gave a builtin call, a table it gave as a table of the call's own site."""
        previous = self.builtin_folds.setdefault(key, evaluation)
        assert previous == evaluation, f"{key} folded two ways"
        out = self.positions(result)
        # the evaluator gave what it returned: a builtin that can fail, as assert, didn't
        self.add(self.nodes.normal[result], {Primitive.TRUE})
        self.add_count(result, ResultCount(len(evaluation.results)))
        for index, item in enumerate(evaluation.results):
            self.add(out[min(index, REST)], {self.folded_value(site, item)})
        for index in range(len(evaluation.results), REST + 1):
            self.add(out[index], NIL_VALUE)

    def give_shaped(self, result: tuple[object, ...], evaluation: Evaluation) -> None:
        """What the evaluator gave a call of more results than FOLDED_PIECES, as their count and each result, but any
        number for a number, as folded_value has a folded table's: the call stays one the cart makes, as a constant
        for each result would only be code."""
        out = self.positions(result)
        self.add(self.nodes.normal[result], {Primitive.TRUE})
        self.add_count(result, ResultCount(len(evaluation.results)))
        for index, item in enumerate(evaluation.results):
            assert not isinstance(item, FoldedTable), "a call of that many results giving a table takes its model"
            given = constant(item)
            self.add(out[min(index, REST)], {Primitive.NUMBER if isinstance(given, Num) else given})
        for index in range(len(evaluation.results), REST + 1):
            self.add(out[index], NIL_VALUE)

    def folded_value(self, site: int, item: Folded) -> AbstractValue:
        """A constant, or a table as the constructor the call becomes (_folded_calls) builds it."""
        if not isinstance(item, FoldedTable):
            return constant(item)
        contents = ir.flat_contents(item)
        allocation = ir.folded_allocation(ir.Value(0), ir.Source(0, ()), contents, item.sizes, ir.Construction.CODE)
        if allocation.hash:
            self.keyed_sites.add(site)
        if not allocation.keys and not allocation.hash and allocation.array:
            self.dense_sites.add(site)
            self.add(self.nodes.lengths[site], {Length(allocation.array)})
        self.absence.made_with(site, (k for k, _ in item.hash if isinstance(k, bytes)))
        # past FOLDED_PIECES its numbers are any number, as folded_stores has them
        shaped = len(item.array) + len(item.hash) > FOLDED_PIECES
        for k, v in contents.entries():
            assert not isinstance(v, ir.Held), "a nested table isn't folded"
            given = constant(v)
            held = {Primitive.NUMBER if shaped and isinstance(given, Num) else given}
            match k:
                case bytes(name):
                    self.add(self.written_field(site, name), held)
                case int() if not isinstance(k, bool):
                    self.add(self.table_keys(site), NUMBER)
                    position = _position(Num(k))
                    if position is not None:
                        self.add(self.position(site, position), held)
                    else:
                        self.add(self.beyond(site) if k > POSITION_KEYS << 16 else self.elements(site), held)
                case _:
                    self.add(self.table_keys(site), {constant(k)})
                    self.add(self.others(site), held)
        return Table(site)

    def concatenated(self, left: AbstractValue, right: AbstractValue) -> Optional[bytes]:
        """What .. gives two constants, a number as pico-8 writes it: None for one that isn't text or a number."""
        texts = []
        for operand in (left, right):
            match operand:
                case Str(text):
                    texts.append(text)
                case Num(bits):
                    written = self.folder.fold("tostr", (bits,))
                    if written is None:
                        return None
                    (number,) = written.results
                    assert isinstance(number, bytes), number
                    texts.append(number)
                case _:
                    return None
        return texts[0] + texts[1]

    def console(self, name: str, out: list[NodeId], arity: ResultCount, fewest: int):
        """A builtin that only talks to the console: what its direct entries or facts say it gives, from the entries
        a call passing arity arguments, at least fewest of them, can reach when that's known; a call no entry takes
        goes through the builtin's generic entry, which its facts describe."""
        # a call takes the first entry, in order of preference, that fits it (DirectCall.fits); one that needs
        # number arguments may be passed over for a later one, or for the generic entry, but one that takes
        # whatever is passed is always taken
        builtin = self.facts[name]
        t, count, settled, optional = NONE, ResultCount(1), False, False
        for entry in self.direct.get(name, ()):
            params = entry.entry.params if arity.value is None else entry.entry.params[:arity.value]
            if arity.value is None and not (entry.fewest == 0 and entry.most is None and NUM not in params):
                continue
            if arity.value is not None and not arity.fits(entry.fewest, entry.most):
                continue
            # one whose nil stands for no result gives the generic entry's one value or none
            t |= builtin.type if entry.entry.nil_for_none else entry.entry.result.type
            optional |= entry.entry.nil_for_none
            if NUM not in params:
                settled = True
                break
        if not settled:
            t |= builtin.type
            count = builtin.results_for(arity, fewest)
        if optional:
            count = VARYING
        values = primitives(t & CONSOLE_KINDS) | NIL_VALUE if t & ~CONSOLE_KINDS else primitives(t)
        if count.value is None:
            for node in out:
                self.add(node, values | NIL_VALUE)
            return
        # an entry gives only the first of the results a builtin with a fixed count gives; its facts say the rest
        later = primitives(builtin.type & CONSOLE_KINDS)
        if settled and builtin.results_for(arity, fewest) != VARYING:
            count = builtin.results_for(arity, fewest)
        for j, node in enumerate(out):
            self.add(node, NIL_VALUE if j >= count.value else values if j == 0 else later)


def defined_metamethods(metatables: Iterable[int], field_defines: Callable[[int, bytes], bool],
                        strings_define: Callable[[int], bool]) -> frozenset[str]:
    """The metamethods the tables of metatables' sites can hold a function or table under, by whether a site's field
    of a name, or what it holds under unknown strings, can hold one."""
    found: set[str] = set()
    for meta in metatables:
        if strings_define(meta):
            return frozenset(METAMETHODS)
        found.update(name for name in METAMETHODS if name not in found and field_defines(meta, p8scii.encode(name)))
    return frozenset(found)


def _infos(res: Resolution) -> dict[int, FunctionInfo]:
    found, pending = {}, [res.main]
    while pending:
        info = pending.pop()
        found[info.index] = info
        pending.extend(info.children)
    return found


def _start_order(res: Resolution, functions: dict[int, ir.Function[ir.Solved]], facts: dict[str, Builtin],
                 metamethods: frozenset[str], tostr_replaced: bool, callees: dict[tuple[int, ir.Value], Reached],
                 handled: dict[tuple[int, ir.Value | int], Reached]) -> "_StartOrder":
    """The globals that hold what they were assigned by the time anything but the main chunk reads them, asked once
    the solve settles each round, where operators and builtins can run the metamethods the solve found some
    metatable can define."""
    from .types import _StartOrder
    summaries = TypeSummaries(metamethods=metamethods, facts=facts, tostr_replaced=tostr_replaced)
    return _StartOrder(functions, summaries, frozenset(res.assigned_globals), callees, handled)


def solve(res: Resolution, functions: dict[int, ir.Function[ir.Solved]], is_builtin: Callable[[str], bool],
          direct: dict, facts: dict[str, Builtin], folder: Folder, entry_points: Iterable[str],
          init: Optional[FunctionInfo] = None, host_calls: Iterable[str] = (), order: WorklistOrder = Worklist.QUEUED,
          forwarding: Forwarding = Forwarding.NONE) -> ValueFlow:
    """Every set in the cart; entry_points are the globals the engine calls, with no arguments, after the main
    chunk has run, and host_calls those the compiler's evaluator calls then with any number of scalars and
    strings. forwarding says whether a read of a field can take an earlier access's value (forwarding.py)."""
    infos = _infos(res)
    solver = _Solver(res, functions, infos, is_builtin, direct, facts, set(res.assigned_globals), folder, order,
                     forwarding)
    built = Counter(op.source.expression for function in functions.values() for block in function.blocks
                    for op in block.operations if isinstance(op, ir.Allocate))
    solver.single_constructors = frozenset(op.source.expression for op in loop_free_allocations(functions[res.main.index])
                                           if built[op.source.expression] == 1)
    nothing = solver.values_bundle(("engine",), [])
    solver.invoke(("main",), Fn(res.main.index), nothing, ("main result",), through_value=False)
    entries = tuple(entry_points)
    hosted = tuple(host_calls)

    def start_host_calls():
        given = solver.positions(("host",))
        solver.add_count(("host",), VARYING)
        for position in given:
            solver.add(position, primitives(CONSOLE_KINDS))
        for name in hosted:
            solver.invoke_each(("host call", name), solver.field(GLOBALS, p8scii.encode(name)), given,
                               ("host call result", name))

    def start_entries(_values):
        if not solver.once(("engine entries",)):
            return
        for name in entries:
            if init is not None and name == "_init":
                continue
            solver.invoke_each(("entry", name), solver.field(GLOBALS, p8scii.encode(name)), nothing,
                               ("entry result", name))

    def start_engine(_values):
        if not solver.once(("engine startup",)):
            return
        start_host_calls()
        if init is None or "_init" not in entries:
            start_entries(_values)
            return
        solver.invoke_each(("entry", "_init"), solver.field(GLOBALS, p8scii.encode("_init")), nothing,
                           ("entry result", "_init"))
        solver.watch(solver.nodes.normal[("entry result", "_init")], start_entries)

    solver.watch(solver.nodes.normal[("main result",)], start_engine)
    # the start order follows calls through values to what the solve found they reach, which depends on which
    # globals start nil: so every global starts out initialized, and those the start order then finds read
    # first gain nil, until nothing changes. Up to the first read of a global still taken to be initialized that
    # finds it nil, every value the cart handles is one the solve found, so every call reaches what the start
    # order followed, which shows that global assigned before that read: no such read exists
    # what operators and builtins can run is what the solve finds metatables can define, which a round can only grow:
    # the start order is asked again from those whenever they grew, so a round can only find fewer globals initialized
    start_order: Optional[_StartOrder] = None
    reach = _GlobalsReach(solver)
    while True:
        solver.run()
        metamethods = solver.defined_metamethods()
        tostr_replaced = solver.tostr_replaced()
        if start_order is None or start_order.summaries.metamethods != metamethods \
                or start_order.summaries.tostr_replaced != tostr_replaced:
            start_order = _start_order(res, functions, facts, metamethods, tostr_replaced, solver.callees,
                                       solver.handled)
        initialized = start_order.initialized(res.main.index, init.index if init is not None else None,
                                              solver.table_global_reads(reach))
        if initialized == solver.initialized:
            break
        if not initialized <= solver.initialized:
            raise AssertionError(f"the start order initialized more as calls reached more: "
                                 f"{sorted(initialized - solver.initialized)}")
        solver.uninitialize(solver.initialized - initialized)
    return _finish(solver)


def solve_roots(res: Resolution, functions: dict[int, ir.Function[ir.Solved]], is_builtin: Callable[[str], bool],
                direct: dict, facts: dict[str, Builtin], roots: tuple[ExplicitRoot, ...],
                initialized: frozenset[str], folder: Folder) -> ValueFlow:
    infos = _infos(res)
    solver = _Solver(res, functions, infos, is_builtin, direct, facts, set(initialized), folder)
    for index, root in enumerate(roots):
        if root.function not in functions or root.function not in infos:
            raise ValueError("root function is not in the supplied program")
        args = solver.values_bundle(("explicit root", index), list(root.arguments))
        solver.add_count(("vals", "explicit root", index), root.count)
        solver.invoke(("explicit root", index), Fn(root.function), args, ("explicit root result", index),
                      through_value=root.mode == EntryMode.GENERIC)
    return _finish(solver)


def _targets(targets: None | NodeId | set[NodeId], find: Callable[[NodeId], NodeId]) -> Iterable[NodeId]:
    if targets is None:
        return ()
    if isinstance(targets, int):
        return (find(targets),)
    return (find(target) for target in targets)


@dataclass(frozen=True)
class FoldedCall:
    """What a builtin call the solve folded the same in every context that reached it becomes: the operations
    making its results, and the value of each of them, and the stores of them a constructor whose trailing call it
    is makes in place of appending its results; and of the values those make, those the solved code had none of."""
    operations: tuple[ir.Operation[ir.Solved], ...]
    results: tuple[ir.Value, ...]
    appended: tuple[ir.Operation[ir.Solved], ...]
    fresh: frozenset[ir.Value]


UseOf = ir.Operation[ir.Solved] | ir.Terminator


def _uses(function: ir.Function[ir.Solved]) -> dict[ir.Value, list[UseOf]]:
    """The operations and block ends using each value of the function."""
    found: dict[ir.Value, list[UseOf]] = defaultdict(list)
    for block in function.blocks:
        for item in (*block.operations, block.end):
            for value in set(ir.operands(item)):
                found[value].append(item)
    return found


def _bundle_uses(uses: list[UseOf], bundle: ir.Value) -> bool:
    """Whether every use of a call's results picks one or passes them all on as the arguments of a call, an add or
    a return, or as a constructor's last elements, the uses a folded call's results can take the place of."""
    for use in uses:
        if isinstance(use, (ir.Pick, ir.AppendResults)) and use.bundle == bundle:
            continue
        arguments = use.arguments if isinstance(use, (ir.Call, ir.Append)) \
            else use.values if isinstance(use, ir.Return) else None
        if arguments is None or arguments.tail != bundle or bundle in arguments.prefix:
            return False
    return True


def _folded_calls(solver: _Solver) \
        -> tuple[dict[tuple[int, ir.Value], FoldedCall], dict[tuple[Context, ir.Value], int], dict[int, int]]:
    """The builtin calls folded the same in every context that reached them, as the operations each becomes, the
    bits of the values those make, and the site of each table they make as the constructor of the call's own."""
    by_call: dict[tuple[int, ir.Value], list[tuple[object, ...]]] = defaultdict(list)
    for key in solver.builtin_folds:
        context = key[1]
        assert isinstance(context, Context)
        if context not in solver.retired:
            by_call[context.function, key[2]].append(key)
    calls: dict[tuple[int, ir.Value], FoldedCall] = {}
    bits: dict[tuple[Context, ir.Value], int] = {}
    sites: dict[int, int] = {}
    next_value: dict[int, int] = {}
    # the uses of each value, by function, found once for every call folded in it
    uses: dict[int, dict[ir.Value, list[UseOf]]] = {}
    # a call some context took the builtin's own model for runs as the builtin in every context
    generic = {(key[1].function, key[2]) for key in solver.generic_builtins}
    for (fid, result), keys in sorted(by_call.items(), key=lambda item: (item[0][0], item[0][1].index)):
        evaluation = solver.builtin_folds[keys[0]]
        if (fid, result) in generic or any(solver.builtin_folds[key] != evaluation for key in keys):
            continue
        function = solver.functions[fid]
        call = next(op for block in function.blocks for op in block.operations
                    if isinstance(op, ir.Call) and op.result == result)
        assert isinstance(call.target, ir.Builtin), "only a call of a builtin by its name folds"
        if fid not in uses:
            uses[fid] = _uses(function)
        if not _bundle_uses(uses[fid][result], result):
            continue
        # a call given a table another call handed it folds only where that call folds as well
        handing = {solver.handed[key] for key in keys if key in solver.handed}
        if any((fid, handed[2]) not in calls for handed in handing if handed in solver.builtin_folds):
            continue
        if fid not in next_value:
            next_value[fid] = 1 + max((value.index for block in function.blocks + function.unreachable
                                       for value in [*(found for op in block.operations
                                                       for found in ir.operands(op) + ir.results(op)),
                                                     *ir.operands(block.end)]),
                                      default=0)

        made_fresh: list[ir.Value] = []

        def fresh(index: Optional[int] = None) -> ir.Value:
            if index is not None and not passed_on and len(picks[index]) == 1:
                return picks[index][0]
            value = ir.Value(next_value[fid])
            next_value[fid] += 1
            made_fresh.append(value)
            return value
        construction = ir.Construction.DATA if fid == solver.res.main.index and not call.source.repeated \
            else ir.Construction.CODE
        # a result picked once and used no other way is made as the value picking it, as lowering a constant
        # there would make it
        picks: dict[int, list[ir.Value]] = defaultdict(list)
        for use in uses[fid][result]:
            if isinstance(use, ir.Pick):
                picks[use.index].append(use.result)
        passed_on = any(not isinstance(use, ir.Pick) for use in uses[fid][result])
        operations: list[ir.Operation[ir.Solved]] = []
        # None for a table the call makes
        values: dict[ir.Value, Optional[AbstractValue]] = {}
        results: list[ir.Value] = []

        def made(item: Folded, index: Optional[int] = None) -> ir.Value:
            assert not isinstance(item, FoldedTable), "a nested table isn't folded"
            value = fresh(index)
            operations.append(ir.Constant(value, item))
            values[value] = constant(item)
            return value
        for index, item in enumerate(evaluation.results):
            if not isinstance(item, FoldedTable):
                results.append(made(item, index))
                continue
            table = fresh(index)
            operations.append(ir.folded_allocation(table, call.source, ir.flat_contents(item), item.sizes,
                                                   construction))
            for key in keys:
                sites[solver.builtin_site(key)] = call.source.expression
            values[table] = None
            results.append(table)
        appended = [ir.StoreIndex(op.owner, made((op.start + offset) << 16), value, ir.IndexMode.RAW)
                    for block in function.blocks for op in block.operations
                    if isinstance(op, ir.AppendResults) and op.bundle == result
                    for offset, value in enumerate(results)]
        calls[fid, result] = FoldedCall(tuple(operations), tuple(results), tuple(appended), frozenset(made_fresh))
        for value, held in values.items():
            # a table is each context's own site, the call's constructor once solved, as any constructor's
            by_context = {key[1]: solver.bits((Table(solver.builtin_site(key)) if held is None else held,))
                          for key in keys}
            for context, encoded in by_context.items():
                assert isinstance(context, Context)
                bits[context, value] = encoded
    return calls, bits, sites


def _escaped_kinds(solver: _Solver, held: int) -> int:
    """The kinds some of whose escaped values held, a node's bits_held, holds."""
    # by what the node holds rather than by the bits of escaped values it holds: a value that reached it before
    # escaping is held by itself, so which nodes take the bit depends on the order of the solve
    return sum(escaping for escaping, bit in solver.top_bit.items() if held & solver.escaped_values(bit))


def _published(solver: _Solver, constructors: Mapping[int, int], retired: Set[Context],
               held_escaped: dict[tuple[str, object], int]) -> SolvedSets:
    """What the passes after the solve read of its nodes, a site by its constructor's site, and into held_escaped,
    those holding escaped values (Escapes.held)."""
    sets = SolvedSets()
    escaping = bool(solver.top_bits)
    # a retired context is in no fact: what it found, the context its call left it for found as well
    retired_nodes = {node for context in retired for node in solver.context_nodes[context]}
    read_escaped = _read_escaped(solver)
    for node, key in zip(cast("Iterable[NodeId]", range(len(solver.keys))), solver.keys):
        if type(key) is Lookup and read_escaped(key.site, key.k, key.mode):
            continue
        if type(key) is Position:
            bundle = key.bundle
            if bundle[0] != "b" and bundle[0] != "ret" or node in retired_nodes:
                continue
            held = solver.bits_held(node)
            if not held:
                continue
            context = bundle[1]
            if type(context) is not Context:
                continue
            if bundle[0] == "b":
                # a frame's facts are its context's
                at = (context.root, bundle[2], key.position)
                sets.bundle_positions[at] = solver.joined(sets.bundle_positions.get(at, 0), held)
            else:
                sets.context_results[context, key.position] = held
            if escaping and (tops := _escaped_kinds(solver, held)):
                fact: tuple[str, object] = ("bundle_positions", (context.function, bundle[2], key.position)) \
                    if bundle[0] == "b" else ("function_results", (context.function, key.position))
                held_escaped[fact] = held_escaped.get(fact, 0) | tops
            continue
        if type(key) not in _PUBLISHED or node in retired_nodes:
            continue
        held = solver.bits_held(node)
        if not held:
            continue
        if escaping and (tops := _escaped_kinds(solver, held)):
            named = _published_key(key, constructors)
            if named is not None:
                held_escaped[named] = held_escaped.get(named, 0) | tops
        match key:
            # a function's values are joined from its contexts' (_finish), as only some are joined as the solve runs
            case V(function, value):
                if type(function) is Context:
                    found = (function.root, value)
                    sets.context_values[found] = solver.joined(sets.context_values.get(found, 0), held)
            case Field(site, name):
                published = (constructors.get(site, site), name)
                sets.fields[published] = sets.fields.get(published, 0) | held
            case Lookup(site, k, mode):
                looked_up = (constructors.get(site, site), k, mode)
                sets.lookups[looked_up] = sets.lookups.get(looked_up, 0) | held
            case EscapedLookup(k, mode):
                sets.escaped_lookups[k, mode] = held
            case Param(function, parameter):
                if type(function) is Context:
                    sets.parameters[function, parameter] = held
            case Variable(var):
                sets.variables[var] = held
            case Method(function, result):
                if isinstance(function, int):
                    sets.methods[function, result] = held
            case Operator(function, result):
                if isinstance(function, int):
                    sets.operators[function, result] = held
            case LoopWalks(function, loop):
                if isinstance(function, int):
                    sets.walks[function, loop] = held
            case Coroutines(Context() as frame):
                sets.coroutine_contexts.add(frame.root)
            case AccessHandlers((access, context, at)):
                name = b"__index" if isinstance(key, IndexHandlers) else b"__newindex"
                handled = (name, access, context.root if type(context) is Context else context, at)
                sets.access_handlers[handled] = solver.joined(sets.access_handlers.get(handled, 0), held)
            case Elem(site) | Strings(site) | Others(site) | Keys(site) | Meta(site) | Lengths(site) | Resized(site) \
                    | Scattered(site) | CoroutineBody(site):
                family = (_SITE_SETS[type(key)], constructors.get(site, site))
                sets.site_sets[family] = sets.site_sets.get(family, 0) | held
    for bundle, count in solver.counts.items():
        if bundle[0] == "ret" and type(bundle[1]) is Context and bundle[1] not in retired:
            sets.return_counts[bundle[1]] = count
        elif bundle[0] == "b" and type(bundle[1]) is Context and bundle[1] not in retired:
            counted = (bundle[1].root, bundle[2])
            joined = sets.call_counts.get(counted)
            sets.call_counts[counted] = count if joined is None else joined.join(count)
    return sets


# the set of each published family of a site's nodes
_SITE_SETS: dict[type[NodeKey], SiteSet] = {
    Elem: SiteSet.ELEMENTS, Strings: SiteSet.STRINGS, Others: SiteSet.OTHERS, Keys: SiteSet.KEYS,
    Meta: SiteSet.METATABLES, Lengths: SiteSet.LENGTHS, Resized: SiteSet.RESIZED, Scattered: SiteSet.SCATTERED,
    CoroutineBody: SiteSet.BODIES}


def _published_key(key: NodeKey, constructors: Mapping[int, int]) -> Optional[tuple[str, object]]:
    """The published fact a node of a family _PUBLISHED names is part of, as Escapes.held names it."""
    match key:
        case V(Context() as context, value):
            return "function_values", (context.function, value)
        case Field(site, name):
            return "fields", (constructors.get(site, site), name)
        case Lookup(site, k, mode):
            return "lookups", (constructors.get(site, site), k, mode)
        case EscapedLookup(k, mode):
            return "escaped_lookups", (k, mode)
        case Param(Context() as context, index):
            return "parameters", (context.function, index)
        case Variable(variable):
            return "variables", variable
        case Elem(site) | Strings(site) | Others(site) | Keys(site) | Meta(site) | Lengths(site) | Resized(site) \
                | Scattered(site) | CoroutineBody(site):
            return "site_sets", (_SITE_SETS[type(key)], constructors.get(site, site))
    return None


def _escape_sources(solver: _Solver) -> frozenset[tuple[int, int]]:
    """Escapes.sources: each escaping write's function and the source line of its operation."""
    found = set()
    for key in solver.escaping_writes:
        point = solver.write_point(key)
        if point is None:
            continue
        context, block, offset = point
        function = solver.functions[context.function]
        line = 0
        for index, at in enumerate(function.blocks):
            for position, op in enumerate(at.operations):
                if index == block and position == offset:
                    break
                if isinstance(op, ir.Line):
                    line = op.number
            else:
                continue
            break
        found.add((context.function, line))
    return frozenset(found)


def _read_escaped(solver: _Solver) -> Callable[[int, Keyed | str, ir.IndexMode], bool]:
    """Whether a site's lookup of a key is one every read of the key from any escaped table takes (escaped_lookup):
    only the reads naming the site's tables make its own, and whether one did before the site escaped hangs on the
    order the solve takes its work in, so the escaped lookup is the fact of what reading the key gives."""
    if solver.top_root is None:
        return lambda _site, _k, _mode: False
    escaped = solver.bits_table_sites(solver.escaped_values(solver.escaped_tables_bit))
    read = solver.nodes.escaped_lookup
    return lambda site, k, mode: site in escaped and (k, mode) in read


def _index_asking(solver: _Solver) -> dict[tuple[int, int], int]:
    """By the tables and keys of __index calls of accesses (index_summaries), what they give."""
    # the accesses asking the same tables for the same keys give their results together: once their tables can be
    # every escaped one, most of the cart's accesses do, and each would match every escaped table's names again
    asking: dict[tuple[int, int], int] = {}
    for tables, keys, results in solver.index_summaries:
        asked, gave = solver.bits_held(keys), solver.bits_held(results)
        if not asked or not gave:
            continue
        held = solver.bits_held(tables)
        asking[held, asked] = asking.get((held, asked), 0) | gave
    return asking


def _escaped_index_lookups(solver: _Solver, asking: Mapping[tuple[int, int], int]) -> dict[Str, int]:
    """By name read from any escaped table in Lua's mode, what the __index calls of accesses give for it from the
    escaped tables, as _index_lookups gives a table's field."""
    if solver.top_root is None:
        return {}
    escaped = solver.escaped_values(solver.escaped_tables_bit)
    named = {bit: k for k, mode in solver.nodes.escaped_lookup
             if mode == ir.IndexMode.LUA and isinstance(k, Str) and (bit := solver.index.get(k)) is not None}
    mask = sum(1 << bit for bit in named)
    found: dict[Str, int] = {}
    for (held, asked), gave in asking.items():
        if not held & escaped:
            continue
        matched = asked & mask
        while matched:
            low = matched & -matched
            k = named[low.bit_length() - 1]
            found[k] = found.get(k, 0) | gave
            matched ^= low
    return found


def _index_lookups(solver: _Solver, asking: Mapping[tuple[int, int], int]) -> dict[tuple[int, bytes], int]:
    """By site and name, what the __index calls of accesses give for its tables' field of that name (index_summaries)."""
    fields: dict[int, list[bytes]] = defaultdict(list)
    for site, name in solver.nodes.field:
        fields[site].append(name)
    # by site, its names by the bit of each name's string: each access's keys are matched with all of them at once
    names: dict[int, tuple[int, dict[int, bytes]]] = {}
    for site, held_names in fields.items():
        named = {bit: name for name in held_names if (bit := solver.index.get(Str(name))) is not None}
        names[site] = (sum(1 << bit for bit in named), named)
    found: dict[tuple[int, bytes], int] = {}
    for (held, asked), gave in asking.items():
        for table in solver.decode(held):
            if not isinstance(table, Table) or table.site not in names:
                continue
            mask, named = names[table.site]
            matched = asked & mask
            while matched:
                low = matched & -matched
                name = named[low.bit_length() - 1]
                found[table.site, name] = found.get((table.site, name), 0) | gave
                matched ^= low
    return found


def _finish(solver: _Solver) -> ValueFlow:
    solver.run()
    folded_calls, folded_values, folded_sites = _folded_calls(solver)
    asking = _index_asking(solver)
    found = _index_lookups(solver, asking)
    escaped_found = _escaped_index_lookups(solver, asking)
    constructors = solver.constructors | folded_sites
    retired = solver.retired
    held_escaped: dict[tuple[str, object], int] = {}
    sets = _published(solver, constructors, retired, held_escaped)
    escapes = Escapes({escaping: solver.escaped_values(bit) for escaping, bit in solver.top_bit.items()},
                      _escape_sources(solver), held_escaped)
    read_escaped = _read_escaped(solver)
    for (site, name), gave in found.items():
        if read_escaped(site, Str(name), ir.IndexMode.LUA):
            continue
        key = (constructors.get(site, site), Str(name), ir.IndexMode.LUA)
        sets.lookups[key] = sets.lookups.get(key, 0) | gave
    for k, gave in escaped_found.items():
        sets.escaped_lookups[k, ir.IndexMode.LUA] = sets.escaped_lookups.get((k, ir.IndexMode.LUA), 0) | gave
    # a call folded the same in every frame of a context, as in every context: the tables it makes, each the
    # frame's own site, are its constructor's
    folded_roots: dict[tuple[Context, ir.Value], int] = {}
    for (context, value), held in folded_values.items():
        folded_roots[context.root, value] = folded_roots.get((context.root, value), 0) | held
    sets.context_values.update(folded_roots)
    for (context, value), held in sets.context_values.items():
        joined = (context.function, value)
        sets.function_values[joined] = sets.function_values.get(joined, 0) | held
    for (context, position), held in sets.context_results.items():
        returned = (context.function, position)
        sets.function_results[returned] = sets.function_results.get(returned, 0) | held
    # a set's bits stay as the solve left them: a context's site decodes to its constructor's, so the sets of
    # several contexts' sites decode to the one site
    values = [Table(constructors[value.site]) if isinstance(value, Table) and value.site in constructors else value
              for value in solver.values]
    # a write's site is its constructor's already, but for the builtin calls folded into constructors of their own
    escaped_sites = solver.bits_table_sites(solver.escaped_values(solver.escaped_tables_bit)) \
        if solver.escaped_tables_bit else frozenset()
    effect_flow = solver.effect_graph.flow(lambda context: context not in retired,
                                           lambda site: folded_sites.get(site, site),
                                           frozenset(constructors.get(site, site) for site in escaped_sites))
    flow = ValueFlow(sets, values, frozenset(solver.through_values),
                     solver.absence.finished(folded_sites), frozenset(solver.initialized),
                     frozenset(solver.invoked), CartNames(frozenset(solver.cart_names), solver.cart_names_unknown),
                     frozenset(key[1] for key in solver.done if key[0] == "function" and key[1] not in retired),
                     frozenset((key[1].root, key[2], key[3]) for key in solver.done
                               if key[0] == "taken edge" and key[1] not in retired),
                     frozenset((point[0].root, point[1], point[2]) for point in solver.points if point[0] not in retired),
                     frozenset((function.root, value) for function, value in solver.bundles),
                     frozenset(constructors.get(site, site) for site in solver.dense_sites),
                     frozenset(constructors.get(site, site) for site in solver.keyed_sites),
                     {site: tuple(part.function if isinstance(part, Context) else part for part in key)
                      for key, site in solver.builtin_sites.items() if site not in folded_sites},
                     *_own_calls(solver), dict(constructors), folded_calls, _made_texts(solver, folded_calls),
                     effect_flow, solver.field_forwarding.forwarded(), escapes)
    # the reactions close over the solver, so it would wait for a collection, which compile_cart pauses, to free all
    # it built: without them it goes as soon as it's done
    solver.release()
    return flow


def _made_texts(solver: _Solver, folded_calls: dict[tuple[int, ir.Value], "FoldedCall"]) -> frozenset[bytes]:
    """ValueFlow.made_texts."""
    texts = set(solver.made_texts)
    pending: list[Folded] = []
    for key, evaluation in solver.builtin_folds.items():
        context = key[1]
        assert isinstance(context, Context)
        if context in solver.retired or (context.function, key[2]) in folded_calls:
            continue
        pending.extend(evaluation.results)
    while pending:
        item = pending.pop()
        if isinstance(item, FoldedTable):
            pending.extend(item.array)
            pending.extend(part for pair in item.hash for part in pair)
        elif isinstance(item, bytes):
            texts.add(item)
    return frozenset(texts)


def _own_calls(solver: _Solver) -> tuple[dict[tuple[Context, ir.Value], OwnCall],
                                         dict[tuple[Context, ir.Value], frozenset[Context]]]:
    """Each own call's arguments and callees, and the contexts it entered, as the solve's solution has them."""
    # one object for each set of functions calls call, and of contexts they enter: a megamorphic call's set is
    # large and many calls share it
    shared_functions: dict[frozenset[int], frozenset[int]] = {}
    shared_contexts: dict[frozenset[Context], frozenset[Context]] = {}
    merged: dict[frozenset[int], frozenset[Context]] = {}
    calls: dict[tuple[Context, ir.Value], OwnCall] = {}
    # by the bits of what calls hold as callees, the functions and builtins among them: once calls are merged, most of
    # them hold the same few sets of every escaped function
    callees: dict[int, tuple[frozenset[int], tuple[str, ...]]] = {}
    for key, call in solver.own_calls.items():
        if call.builtin is not None:
            calls[key] = OwnCall(call.arguments, frozenset(), (call.builtin,))
            continue
        if call.callees is None:
            calls[key] = OwnCall(call.arguments, None, ())
            continue
        # following the call made the node
        bits = solver.bits_held(call.callees)
        found = callees.get(bits)
        if found is None:
            called = _called(solver.decode(bits))
            reached = frozenset(called.functions)
            found = callees[bits] = (shared_functions.setdefault(reached, reached), tuple(sorted(called.natives)))
        calls[key] = OwnCall(call.arguments, found[0], found[1])
    # a frame's calls are its context's, calling all that each frame's calls
    for (frame, result), own in [(key, own) for key, own in calls.items() if key[0].unrolled]:
        del calls[frame, result]
        joined = calls.get((frame.root, result))
        if joined is not None:
            functions = own.functions
            if functions is not None:
                assert joined.functions is not None, "an operation calls through a value in every frame alike"
                union = joined.functions | functions
                functions = shared_functions.setdefault(union, union)
            own = OwnCall(own.arguments, functions, tuple(sorted(set(joined.builtins) | set(own.builtins))))
        calls[frame.root, result] = own
    entered: dict[tuple[Context, ir.Value], set[Context]] = {}
    for frame, result, callee in solver.links:
        caller = frame.root
        functions = calls[caller, result].functions
        if callee == MERGED:
            # a merged call reaches each function in the one context of its own (megamorphic), whose effects are
            # those of every call merged there: only those its code calls are this call's own
            assert functions is not None, "a direct call is never merged"
            contexts = merged.get(functions)
            if contexts is None:
                contexts = merged[functions] = frozenset(Context(function, MERGED, EntryMode.GENERIC)
                                                         for function in functions)
            if contexts:
                entered.setdefault((caller, result), set()).update(contexts)
            continue
        assert isinstance(callee, Context)
        # a builtin a call calls can call others with the call's key
        if functions is None or callee.function in functions:
            entered.setdefault((caller, result), set()).add(callee)
    links = {key: shared_contexts.setdefault(frozenset(callees), frozenset(callees)) for key, callees in entered.items()}
    return calls, links


def _contents(values: frozenset) -> Contents:
    return Contents(kinds(values), Shapes(frozenset(v.site for v in values if isinstance(v, Table))))


@dataclass(frozen=True)
class Called:
    """What calling a set of values calls: the cart's functions among them, the builtins, and whether any is a table
    or an iterator, which runs code of its own."""
    functions: tuple[int, ...]
    natives: tuple[str, ...]
    other: bool


def _called(values: Iterable[AbstractValue]) -> Called:
    functions: list[int] = []
    natives: list[str] = []
    other = False
    for value in values:
        if isinstance(value, Fn):
            functions.append(value.function)
        elif isinstance(value, Native):
            natives.append(value.name)
        elif isinstance(value, (Table, Iterator)):
            other = True
    return Called(tuple(functions), tuple(natives), other)


def slot_contents(flow: ValueFlow, shape_keys: dict[int, tuple[bytes, ...]]) -> dict[int, tuple[frozenset, ...]]:
    """For each constructor site, the values each of its keys can hold in the table itself, nil among them if a read
    can find it absent. What __index gives isn't held there, so it's left out."""
    return {site: tuple(flow.field(site, name) | flow.string_writes(site)
                        | (NIL_VALUE if flow.absent(site, name) else frozenset())
                        for name in keys)
            for site, keys in shape_keys.items()}


def element_contents(flow: ValueFlow) -> dict[int, frozenset]:
    """For each table site, the values its number keys are written."""
    return {site: flow.elements(site) for family, site in flow.sets.site_sets if family is SiteSet.ELEMENTS}


def type_summaries(flow: ValueFlow, res: Resolution, functions: dict[int, ir.Function[ir.Lowered]],
                   direct: dict, facts: dict[str, Builtin]) -> TypeSummaries:
    """The solved sets in the form the per-function flow and the backend read. They are coarser than the sets
    themselves, which the flow narrows each value to (TypeSummaries.flow)."""
    from .types import constructor_keys
    infos = _infos(res)
    held_sites = (SiteSet.ELEMENTS, SiteSet.STRINGS, SiteSet.OTHERS, SiteSet.KEYS)
    sites = {site for site, _ in flow.sets.fields} | {site for family, site in flow.sets.site_sets if family in held_sites}
    fields: dict[str, int] = {}
    any_field = NONE
    for site, field_name in flow.sets.fields:
        # what reading it gives, __index included, which a read of a field this table lacks asks
        read = flow.kinds(flow.field(site, field_name)) | flow.kinds(flow.string_writes(site)) \
            | (NIL if flow.absent(site, field_name) else NONE) \
            | flow.kinds(flow.lookup(site, Str(field_name), ir.IndexMode.LUA))
        text = field_name.decode("latin1")
        fields[text] = fields.get(text, NIL) | read
    for site in sites:
        any_field |= flow.kinds(flow.string_writes(site))
    metatables = {m.site for family, site in flow.sets.site_sets if family is SiteSet.METATABLES
                  for m in flow.metatable(site) if isinstance(m, Table)}
    metamethods = defined_metamethods(
        metatables, lambda site, name: bool(flow.kinds(flow.field(site, name)) & (FUN | TAB)),
        lambda site: bool(flow.kinds(flow.string_writes(site)) & (FUN | TAB)))
    index_functions = any((flow.kinds(flow.field(m, b"__index")) | flow.kinds(flow.string_writes(m))) & FUN
                          for m in metatables)

    def parameters(function: int, body: Body) -> Optional[Parameters]:
        contexts = flow.body_contexts(function, body)
        if not contexts:
            return None
        found = [[flow.context_parameter(context, index) for context in contexts]
                 for index in range(len(infos[function].params))]
        return Parameters(tuple(reduce(operator.or_, map(flow.kinds, sets)) for sets in found),
                          tuple(Shapes(frozenset().union(*map(flow.table_sites, sets))) for sets in found))

    def call_count(function: int, call: ir.Invocation) -> Optional[ResultCount]:
        counts = [count for context in flow.body_contexts(function, Body.GENERIC)
                  if (count := flow.call_count(context, call.result)) is not None]
        if not counts:
            return None
        count = counts[0]
        for other in counts[1:]:
            count = count.join(other)
        return count

    globals_ = {}
    for name in res.assigned_globals:
        values = flow.global_(name) | flow.string_writes(GLOBALS)
        globals_[name] = kinds(values) | (NONE if name in flow.initialized else kinds(_Solver.unassigned(name, facts)))
    records = {}
    for fid in infos:
        counts = tuple((source, count) for source, call in sorted(functions[fid].calls.items())
                       if (count := call_count(fid, call)) is not None) if fid in functions else ()
        records[fid] = FunctionRecord(
            direct=parameters(fid, Body.DIRECT), generic=parameters(fid, Body.GENERIC),
            indirect=fid in flow.through_values, result=flow.contents(flow.result(fid, 0)),
            result_count=flow.return_count(fid, Body.GENERIC), counts=counts)
    return TypeSummaries(
        functions=records, globals=globals_, fields=fields, any_field=any_field, metamethods=metamethods,
        shape_keys=constructor_keys(functions), direct=dict(direct), facts=facts,
        elements={site: flow.contents(flow.elements(site)) for site in sites}, index_functions=index_functions,
        tostr_replaced=flow.tostr_replaced(), flow=flow)
