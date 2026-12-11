import operator
from dataclasses import dataclass, field, replace
from enum import Enum, auto
from functools import cached_property
from typing import TYPE_CHECKING, Callable, Generic, Iterator, NoReturn, Optional, Sequence, TypeVar, Union

from . import ast, p8scii
from .evaluate import Evaluation, Folded, FoldedTable, LuaSizes, Scalar, constructor_sizes
from .startfold import StartFold
from .fix32 import ARITHMETIC, COMPARISON, Fix32, negate
from .folding import Folder
from .layout import MAX_ELEMENTS, MAX_KEYS
from .lexer import GLYPH_GLOBALS
from .resolve import Binding, EnvRef, FunctionInfo, GlobalRef, HeaderRef, LocalRef, Resolution, UpvalueRef, Var, \
    is_constant_glyph
from .results import ResultCount


# What IR code is, as a type only: the code lowering the syntax gives, which value flow solves, or the code compiling
# makes of that, which drops, folds and rewrites operations. A fact found on one is wrong on the other wherever an
# operation moved, so a pass names the one it reads.
class Solved:
    pass


class Lowered:
    pass


Stage = TypeVar("Stage", Solved, Lowered)


# a tuple underneath, so hashing one, as every dict and set of values does, runs no Python. Its hash is hash((index,)),
# which the order sets of values are walked in follows. Only a Value equals a Value, and what a tuple does but a value
# can't raises
class Value(tuple[int]):
    __slots__ = ()
    __match_args__ = ("index",)

    def __new__(cls, index: int) -> "Value":
        return tuple.__new__(cls, (index,))

    if TYPE_CHECKING:
        @property
        def index(self) -> int: ...  # type: ignore[override]
    else:
        index = property(operator.itemgetter(0))

    __hash__ = tuple.__hash__

    def __eq__(self, other: object) -> bool:
        return self is other or type(other) is Value and tuple.__eq__(self, other)

    def __ne__(self, other: object) -> bool:
        return not self.__eq__(other)

    def __lt__(self, other: object) -> bool:
        return NotImplemented

    __le__ = __gt__ = __ge__ = __lt__

    def __iter__(self) -> NoReturn:
        raise TypeError("a Value isn't a sequence")

    def __contains__(self, item: object) -> NoReturn:
        raise TypeError("a Value isn't a sequence")

    def __getnewargs__(self) -> tuple[int]:
        return (self[0],)

    def __repr__(self) -> str:
        return f"Value(index={self[0]})"


@dataclass(frozen=True)
class Cell:
    index: int


@dataclass(frozen=True)
class Source:
    expression: int
    region: tuple[int, ...]
    repeated: bool = False


class IndexMode(Enum):
    RAW = auto()
    LUA = auto()

    # each member is the one object equal to it, so its hash only tells it from the other. Enum's own hashes the
    # member's name, which like object's (its address) changes from one process to the next, and so would the order
    # sets keyed by modes are walked in; and it runs more Python code on every lookup of a field known by its mode
    def __hash__(self) -> int:
        return self._value_


class Condition(Enum):
    TRUTHY = auto()
    NON_NIL = auto()


class Visit(Enum):
    """The keys a loop visits, in order."""
    # a numeric for: start, then each step up to stop, with no table
    COUNT = auto()
    # all(t): 1 to #t, finding the next element again where the body removed the current one
    ELEMENTS = auto()
    # ipairs(t): 1 on, up to the first missing element
    SEQUENCE = auto()
    # pairs(t): the array part, the fields, then the hash part, in the runtime's order
    ENTRIES = auto()


class IteratorKind(Enum):
    ALL = auto()
    PAIRS = auto()
    IPAIRS = auto()
    # `for k, v in next, t` and `inext, t`: pairs and ipairs that never ask a metamethod, and refuse nil as next and
    # inext do
    NEXT = auto()
    INEXT = auto()

    @property
    def visit(self) -> Visit:
        return _VISITS[self]

    @property
    def metamethod(self) -> Optional[bytes]:
        """The metamethod a table can take the loop over with, giving the triple it iterates instead."""
        return _ITERATION_METAMETHODS.get(self)

    @property
    def builtin(self) -> str:
        """The builtin whose effects and errors starting the loop has."""
        return self.name.lower()

    @property
    def walks_nil(self) -> bool:
        """Whether nil walks as an empty table, as pico-8's all, pairs and ipairs take it."""
        return self.called

    @property
    def called(self) -> bool:
        """Whether a call of the builtin starts the loop, which walks the call's first argument (all, pairs and
        ipairs), rather than the builtin being the step each turn calls (next and inext)."""
        return self not in (IteratorKind.NEXT, IteratorKind.INEXT)

    @property
    def each(self) -> Optional[str]:
        # pico-8 defines foreach(t, f) as `for v in all(t) do f(v) end`
        return _EACH_BUILTINS.get(self)


_EACH_BUILTINS = {IteratorKind.ALL: "foreach"}
# the builtins whose call is a loop of one kind calling their second argument with each value it gives
EACH_WALKS = {builtin: kind for kind, builtin in _EACH_BUILTINS.items()}


class IterationOrigin(Enum):
    # a generic for, which calls its function at each step unless it is a builtin's loop
    FOR = auto()
    # a call whose results nothing reads, which is the loop of the builtin it calls if that is foreach, and else
    # only the call, which leaves the loop as soon as it starts
    CALL = auto()


_VISITS = {IteratorKind.ALL: Visit.ELEMENTS, IteratorKind.PAIRS: Visit.ENTRIES, IteratorKind.IPAIRS: Visit.SEQUENCE,
           IteratorKind.NEXT: Visit.ENTRIES, IteratorKind.INEXT: Visit.SEQUENCE}
_ITERATION_METAMETHODS = {IteratorKind.PAIRS: b"__pairs", IteratorKind.IPAIRS: b"__ipairs"}


class MemoryWidth(Enum):
    BYTE = 1
    HALF = 2
    WORD = 4


class Operator(Enum):
    ADD = "+"
    SUBTRACT = "-"
    MULTIPLY = "*"
    DIVIDE = "/"
    REMAINDER = "%"
    FLOOR_DIVIDE = "\\"
    POWER = "^"
    EQUAL = "=="
    NOT_EQUAL = "!="
    LESS = "<"
    LESS_EQUAL = "<="
    GREATER = ">"
    GREATER_EQUAL = ">="
    BIT_AND = "&"
    BIT_OR = "|"
    BIT_XOR = "^^"
    BIT_NOT = "~"
    SHIFT_LEFT = "<<"
    SHIFT_RIGHT = ">>"
    LOGICAL_RIGHT = ">>>"
    ROTATE_LEFT = "<<>"
    ROTATE_RIGHT = ">><"
    CONCATENATE = ".."
    LENGTH = "#"
    NOT = "not"


@dataclass(frozen=True)
class Arguments:
    prefix: tuple[Value, ...]
    tail: Optional[Value] = None

    def values(self) -> tuple[Value, ...]:
        return self.prefix + ((self.tail,) if self.tail is not None else ())

    def count(self, tail: ResultCount) -> ResultCount:
        if self.tail is None:
            return ResultCount(len(self.prefix))
        return tail.with_prefix(len(self.prefix))


@dataclass(frozen=True)
class Constant(Generic[Stage]):
    result: Value
    value: bytes | int | bool | None


@dataclass(frozen=True)
class Load(Generic[Stage]):
    result: Value
    binding: Binding | Cell


@dataclass(frozen=True)
class Store(Generic[Stage]):
    binding: Binding | Cell
    value: Value
    # a declaration starts a new instance of the variable: a closure made earlier keeps the old one
    fresh: bool = False


@dataclass(frozen=True)
class Line(Generic[Stage]):
    number: int


@dataclass(frozen=True)
class Variadic(Generic[Stage]):
    result: Value


@dataclass(frozen=True)
class HeapStorage:
    pass


@dataclass(frozen=True)
class FrameStorage:
    index: int
    fields: int

    def __post_init__(self) -> None:
        assert self.index >= 0 and 1 <= self.fields <= MAX_KEYS


@dataclass(frozen=True)
class CallerStorage:
    fields: int

    def __post_init__(self) -> None:
        assert 1 <= self.fields <= MAX_KEYS


@dataclass(frozen=True)
class ArenaStorage:
    # taken anew each time the table is built, as tables outliving an iteration of the loop building them are all
    # alive at once until the frame returns
    fields: int

    def __post_init__(self) -> None:
        assert 1 <= self.fields <= MAX_KEYS


StorageTarget = HeapStorage | FrameStorage | CallerStorage | ArenaStorage
HEAP_STORAGE = HeapStorage()


class Construction(Enum):
    # its stores written out as code, for a constructor that may run often
    CODE = auto()
    # a folded table built once, whose stores right after it give constants and other such tables: the backend
    # builds a run of these from the cart's data (tabledata.py)
    DATA = auto()


@dataclass(frozen=True)
class Allocate(Generic[Stage]):
    result: Value
    source: Source
    fields: int
    storage: StorageTarget = HEAP_STORAGE
    # a constructor of only constant string keys: its keys in slot order, whose values are the stores naming their slot
    keys: tuple[bytes, ...] = ()
    # the array and hash entries a constructor of any other keys starts with
    array: int = 0
    hash: int = 0
    # keys written after construction to every table this constructor builds, given slots after its own keys
    # that start nil, so those writes and the reads after them use the slot instead of a hash part
    grown: tuple[bytes, ...] = ()
    construction: Construction = Construction.CODE
    # the sizes Lua gives its parts as it begins it, which a table of a site keeping them starts from
    sizes: LuaSizes = field(kw_only=True)

    @property
    def positional(self) -> bool:
        # a constructor of only positional values, whose stores name their element like a layout's name their slot
        return not self.keys and self.array == self.fields > 0


@dataclass(frozen=True)
class Held:
    """A piece of a folded table that is a table: its FoldedAllocate's held value at index."""
    index: int


Piece = Union[Scalar, Held]


# compared by identity: a folded table can hold very many pieces, and operations are hashed often. Hashed by its
# size rather than its address, which changes from one process to the next, and so would the order sets of
# operations are walked in
@dataclass(frozen=True, eq=False)
class Contents:
    """What a folded table holds once built: its elements from 1, then its other entries in the order the runtime
    iterates them. Kept apart from the operation's fields, which operands goes through, as no piece is a value but
    the held ones."""
    array: tuple[Piece, ...]
    hash: tuple[tuple[Scalar, Piece], ...]

    def __len__(self) -> int:
        return len(self.array) + len(self.hash)

    def __hash__(self) -> int:
        return hash((len(self.array), len(self.hash)))

    def entries(self) -> Iterator[tuple[Scalar, Piece]]:
        """Each key and what it holds, in the order the constructor stores them."""
        for index, piece in enumerate(self.array):
            yield (index + 1) << 16, piece
        yield from self.hash


@dataclass(frozen=True)
class FoldedAllocate(Allocate[Stage]):
    """A table a fold gave, built with what it holds: one operation however many pieces it holds, where a
    constructor of the cart's makes a store of each. A layout or positional one stores its entries in their slots,
    in order."""
    held: tuple[Value, ...] = field(kw_only=True)
    contents: Contents = field(kw_only=True)

    def slot(self, entry: int) -> Optional[int]:
        """The slot the constructor's entry at this place among its entries stores into, if it has slots."""
        return entry if self.fields else None


@dataclass(frozen=True)
class LoadIndex(Generic[Stage]):
    result: Value
    owner: Value
    key: Value
    mode: IndexMode


@dataclass(frozen=True)
class StoreIndex(Generic[Stage]):
    owner: Value
    key: Value
    value: Value
    mode: IndexMode
    # a constructor's own store into the slot of this index among its keys or elements; a later rawset isn't one
    slot: Optional[int] = None


@dataclass(frozen=True)
class Compute(Generic[Stage]):
    result: Value
    operator: Operator
    inputs: tuple[Value, ...]
    # the operator's expression, which names the table a metamethod it calls directly builds, and the
    # storage that table takes
    source: Source
    result_storage: StorageTarget = HEAP_STORAGE

    def handler_arguments(self) -> Optional[Arguments]:
        """What the metamethod the operator may call is passed, as the runtime passes it: a unary minus's operand
        twice, > and >= their operands the other way round, as < and <= of them; None for a chain of
        concatenations, whose later steps pass what the steps before them gave."""
        match self.operator, self.inputs:
            case Operator.SUBTRACT, (operand,):
                return Arguments((operand, operand))
            case Operator.GREATER | Operator.GREATER_EQUAL, (left, right):
                return Arguments((right, left))
            case Operator.CONCATENATE, (_, _, _, *_):
                return None
        return Arguments(self.inputs)


@dataclass(frozen=True)
class ReadMemory(Generic[Stage]):
    result: Value
    address: Value
    width: MemoryWidth


@dataclass(frozen=True)
class Phi(Generic[Stage]):
    result: Value
    incoming: tuple[tuple[int, Value], ...]


@dataclass(frozen=True)
class Alias(Generic[Stage]):
    result: Value
    value: Value


@dataclass(frozen=True)
class Append(Generic[Stage]):
    owner: Value
    value: Value
    position: Optional[Value] = None
    arguments: Optional[Arguments] = None


@dataclass(frozen=True)
class AppendResults(Generic[Stage]):
    owner: Value
    start: int
    bundle: Value


@dataclass(frozen=True)
class Random(Generic[Stage]):
    result: Value
    owner: Value


@dataclass(frozen=True)
class SetMetatable(Generic[Stage]):
    result: Value
    owner: Value
    metatable: Value


@dataclass(frozen=True)
class Pick(Generic[Stage]):
    result: Value
    bundle: Value
    index: int


# A value of a for-in step taken inside the loop's body, which only runs once the step's first value passed the
# end test: none of its values is the nil that ends iteration. The header's own pick, the one tested, can be.
@dataclass(frozen=True)
class IterationPick(Pick[Stage]):
    pass


@dataclass(frozen=True)
class CaptureValue:
    value: Value


@dataclass(frozen=True)
class CaptureCell:
    binding: Binding


@dataclass(frozen=True)
class Closure(Generic[Stage]):
    result: Value
    captures: tuple[CaptureValue | CaptureCell, ...]
    function: int


@dataclass(frozen=True)
class Retain(Generic[Stage]):
    values: tuple[Value, ...]


@dataclass(frozen=True)
class Direct:
    function: int


@dataclass(frozen=True)
class Indirect:
    value: Value


@dataclass(frozen=True)
class Method:
    # looked up on the call's first argument, which the method then receives as its self
    name: bytes


@dataclass(frozen=True)
class Builtin:
    name: str


@dataclass(frozen=True)
class Call(Generic[Stage]):
    result: Value
    target: Direct | Indirect | Method | Builtin
    arguments: Arguments
    source: Source
    result_storage: StorageTarget = HEAP_STORAGE


@dataclass(frozen=True)
class IteratorNext(Generic[Stage]):
    result: Value
    kind: IteratorKind
    state: Value
    control: Value
    invokes_equality: bool
    loop: int


@dataclass(frozen=True)
class IteratorState(Generic[Stage]):
    result: Value
    kind: IteratorKind
    table: Value
    # the value the loop's builtin is called through or steps with, where it may be another value: the loop is the
    # builtin's only when the value is that builtin, and anything else it can be is no function the loop calls
    # (ValueFlow.walks_of), which calling errors for before the loop starts, as the generic loop's call would
    called: Optional[Value]
    origin: IterationOrigin

    @property
    def builtin(self) -> str:
        """The builtin whose loop this is: foreach for a call's, else the one starting or stepping the loop."""
        if self.origin == IterationOrigin.CALL:
            each = self.kind.each
            assert each is not None, "a call's loop is a builtin's that calls a function with each value"
            return each
        return self.kind.builtin


# whether calling the value runs the function this operation is in, with the same upvalues: a tail call of it is
# then a jump back to the function's start (resolve.Resolution.self_tail_calls)
@dataclass(frozen=True)
class CallsSelf(Generic[Stage]):
    result: Value
    function: Value


# the control value a pairs or ipairs loop starts from: the third of what pairs or ipairs gave
@dataclass(frozen=True)
class IteratorControl(Generic[Stage]):
    result: Value
    kind: IteratorKind
    state: Value


# A generic for's start, as the IR builder lowers every one: the function, state and control its expressions gave,
# and when those are one call's results, that call and its first argument. What the function is decides the loop
# (ValueFlow.walk): all, pairs and ipairs called there walk that argument without the call being made, next and
# inext as the function walk the state, and any other is called at each step. controlflow.executable makes the start
# and its steps that loop's operations.
# A call's start (IterationOrigin.CALL) has the function its loop calls with each value, the table it walks as
# invariant and argument, and nil as control.
@dataclass(frozen=True)
class IterationStart(Generic[Stage]):
    result: Value
    function: Value
    invariant: Value
    control: Value
    call: Optional[Value]
    argument: Optional[Value]
    loop: int
    origin: IterationOrigin


# A generic for's step, from its start and the control value the step before left, at the for statement's source
@dataclass(frozen=True)
class IterationStep(Generic[Stage]):
    result: Value
    start: Value
    control: Value
    may_equal: bool
    loop: int
    source: Source


def step_call(start: IterationStart[Solved], step: IterationStep[Solved]) -> Call[Stage]:
    """The call a generic for's step makes when its function is no builtin's loop."""
    return Call(step.result, Indirect(start.function), Arguments((start.invariant, step.control)), step.source)


@dataclass(frozen=True)
class NumericState(Generic[Stage]):
    result: Value
    start: Value
    stop: Value
    step: Value


@dataclass(frozen=True)
class NumericNext(Generic[Stage]):
    state: Value
    value: Value
    valid: Value
    loop: int


Operation = (Line[Stage] | Constant[Stage] | Load[Stage] | Store[Stage] | Variadic[Stage] | Allocate[Stage] |
             LoadIndex[Stage] | StoreIndex[Stage] | Compute[Stage] | ReadMemory[Stage] | Phi[Stage] | Alias[Stage] |
             Append[Stage] | AppendResults[Stage] | Random[Stage] | SetMetatable[Stage] | Pick[Stage] | Closure[Stage] |
             Retain[Stage] | Call[Stage] | IteratorNext[Stage] | IteratorState[Stage] | IteratorControl[Stage] |
             IterationStart[Stage] | IterationStep[Stage] | NumericState[Stage] | NumericNext[Stage] | CallsSelf[Stage])


def _operand_values(x: object, produced: set[Value], found: list[Value]) -> None:
    if isinstance(x, Value):
        if x not in produced:
            found.append(x)
    elif isinstance(x, (tuple, list)):
        for y in x:
            _operand_values(y, produced, found)
    elif isinstance(x, Arguments):
        _operand_values(x.values(), produced, found)
    elif isinstance(x, (Indirect, CaptureValue)):
        _operand_values(x.value, produced, found)


def operands(item: Union[Operation[Stage], "Terminator"]) -> tuple[Value, ...]:
    produced = set(results(item)) if not isinstance(item, (Jump, Branch, Return, Unreachable)) else set()
    found: list[Value] = []
    for name in item.__dataclass_fields__:
        _operand_values(getattr(item, name), produced, found)
    return tuple(found)


def results(op: Operation[Stage]) -> tuple[Value, ...]:
    match op:
        case Line() | Store() | StoreIndex() | Append() | AppendResults() | Retain():
            return ()
        case NumericNext(_, value, valid):
            return value, valid
    return (op.result,)


@dataclass(frozen=True)
class Jump:
    target: int


@dataclass(frozen=True)
class Branch:
    value: Value
    yes: int
    no: int
    condition: Condition = Condition.TRUTHY


@dataclass(frozen=True)
class Return:
    values: Arguments
    source: Optional[int] = None


@dataclass(frozen=True)
class Unreachable:
    pass


def successors(end: Jump | Branch | Return | Unreachable) -> tuple[int, ...]:
    match end:
        case Jump(target):
            return (target,)
        case Branch(_, yes, no, _):
            return (yes, no)
    return ()


Terminator = Jump | Branch | Return | Unreachable


@dataclass(frozen=True)
class Block(Generic[Stage]):
    index: int
    operations: tuple[Operation[Stage], ...]
    end: Terminator


@dataclass(frozen=True)
class Invocation:
    result: Value
    target: Direct | Indirect | Method | Builtin
    arguments: Arguments


@dataclass(frozen=True)
class Function(Generic[Stage]):
    index: int
    params: tuple[LocalRef, ...]
    variadic: bool
    blocks: tuple[Block[Stage], ...]
    regions: dict[Binding | Cell, tuple[int, ...]]
    has_goto: bool
    expressions: dict[int, Value] = field(default_factory=dict)
    calls: dict[int, Invocation] = field(default_factory=dict)
    unreachable: tuple[Block[Stage], ...] = ()
    frame_storage: tuple[FrameStorage, ...] = ()
    result_storage: Optional[CallerStorage] = None

    @cached_property
    def constants(self) -> dict[Value, bytes | int | bool | None]:
        return {op.result: op.value for block in self.blocks + self.unreachable for op in block.operations
                if isinstance(op, Constant)}


# positions, (block index, operation index), in code of one stage: compiling drops and moves operations, so a
# position read against code of another stage names some other operation
class Points(Generic[Stage]):
    __slots__ = ("positions",)

    def __init__(self, positions: frozenset[tuple[int, int]]):
        self.positions = positions

    def at(self, block: Block[Stage], position: int) -> bool:
        return (block.index, position) in self.positions

    def operations(self, function: Function[Stage]) -> list[Operation[Stage]]:
        blocks = {block.index: block for block in function.blocks}
        return [blocks[index].operations[position] for index, position in sorted(self.positions)
                if position < len(blocks[index].operations)]


class BuiltinAction(Enum):
    RAW_GET = auto()
    RAW_SET = auto()
    ADD = auto()
    RANDOM = auto()
    SET_METATABLE = auto()


BUILTIN_ACTIONS = {"rawget": BuiltinAction.RAW_GET, "rawset": BuiltinAction.RAW_SET,
                   "add": BuiltinAction.ADD, "rnd": BuiltinAction.RANDOM,
                   "setmetatable": BuiltinAction.SET_METATABLE}
# the arguments an action reads that the builtin tells apart from nil when a call doesn't pass them: rawget, rawset and
# setmetatable fail, and rnd() is rnd(1)
ACTION_ARGUMENTS = {BuiltinAction.RAW_GET: 2, BuiltinAction.RAW_SET: 3, BuiltinAction.RANDOM: 1,
                    BuiltinAction.SET_METATABLE: 2}


def may_walk(target: Direct | Indirect | Method | Builtin) -> bool:
    # only a call that can reach foreach gets the blocks of its loop: a cart function called directly, or another
    # builtin, never can
    match target:
        case Direct():
            return False
        case Builtin(name):
            return name in EACH_WALKS
    return True


def literal_string(e: ast.Expr) -> Optional[bytes]:
    if isinstance(e, ast.Paren):
        return literal_string(e.expr)
    if isinstance(e, ast.String):
        return e.value
    if isinstance(e, ast.BinOp) and e.op == "..":
        left, right = literal_string(e.left), literal_string(e.right)
        return left + right if left is not None and right is not None else None
    return None


class _Block:
    def __init__(self, index: int):
        self.index = index
        self.operations: list[Operation[Solved]] = []
        self.end: Optional[Jump | Branch | Return] = None


# a constant's value: nil, a boolean, a number's fix32 bits or a string's bytes
ConstantValue = bytes | int | bool | None


def folded_allocation(result: Value, source: Source, contents: Contents, sizes: LuaSizes, construction: Construction,
                      held: tuple[Value, ...] = ()) -> "FoldedAllocate[Solved]":
    """The allocation making a folded table with what it holds, laid out as the cart's own constructor of those
    constants would be: a layout of its names, or slots for its elements, when it has few."""
    keys = [key for key, _ in contents.hash]
    names = tuple(key for key in keys if type(key) is bytes)
    layout = not contents.array and 0 < len(keys) <= MAX_KEYS and len(names) == len(keys)
    elements = 0 < len(contents.array) <= MAX_ELEMENTS and not contents.hash
    slotted = len(keys) if layout else len(contents.array) if elements else 0
    return FoldedAllocate(result, source, slotted, keys=names if layout else (),
                          array=0 if layout else len(contents.array), hash=0 if layout else len(keys),
                          construction=construction, sizes=sizes, held=held, contents=contents)


def flat_contents(table: FoldedTable) -> Contents:
    """What a folded table holding no table holds."""
    def scalar(item: Folded) -> Scalar:
        assert not isinstance(item, FoldedTable), "a nested table isn't folded"
        return item
    return Contents(tuple(map(scalar, table.array)), tuple((scalar(key), scalar(item)) for key, item in table.hash))


def spread_allocation(allocate: "Allocate[Stage]", start: int, count: int) -> "Allocate[Stage]":
    """A constructor whose trailing call gave count results, stored from key start on."""
    # SETLIST grows Lua's array part to hold what the call gave
    listed = start - 1 + count
    return replace(allocate, array=listed, sizes=replace(allocate.sizes, array=max(allocate.sizes.array, listed)))


class Lowerer:
    def __init__(self, res: Resolution, info: FunctionInfo, known_globals: dict[str, FunctionInfo],
                 is_builtin: Callable[[str], bool], folder: Folder, may_equal: bool):
        self.res, self.info = res, info
        self.known_globals, self.is_builtin = known_globals, is_builtin
        self.folder = folder
        # a folded call's results, each a constant or a folded table, which whatever takes its results takes
        self.spread: dict[Value, tuple[Value, ...]] = {}
        # what the evaluator gives each builtin call whose arguments are constants, by its results, for the calls of
        # cart functions folded here alone: the flow folds the builtin calls themselves (valueflow.fold_builtin)
        self.evaluated: dict[Value, tuple[Folded, ...]] = {}
        # the call and the position each value picked from a call's results is
        self.picked: dict[Value, tuple[Value, int]] = {}
        # folded tables, made where their call was only if something other than another fold takes them
        self.folded_tables: dict[Value, tuple[FoldedTable, Source, int, int]] = {}
        # locals assigned a constant once and never again
        self.local_constants: dict[Var, bytes | int | bool | None] = {}
        self.may_equal = may_equal
        self.blocks = [_Block(0)]
        self.current = self.blocks[0]
        self.values = 0
        self.cells = 0
        self.region: tuple[int, ...] = ()
        self.repeated = False
        self.regions: dict[Binding | Cell, tuple[int, ...]] = {LocalRef(var): () for var in info.params}
        self.breaks: list[int] = []
        self.labels: dict[int, int] = {}
        self.has_goto = False
        self.expressions: dict[int, Value] = {}
        self.calls: dict[int, Invocation] = {}
        self.constants: dict[Value, bytes | int | bool | None] = {}
        self.whole_results = False
        # set for the call a statement makes, whose results nothing reads
        self.discarded = False
        # where the body starts again for a self tail call, if it makes one
        self.restart: Optional[_Block] = None

    def value(self) -> Value:
        self.values += 1
        return Value(self.values)

    def emit(self, operation: Operation[Solved]) -> None:
        self.current.operations.append(operation)

    def constant(self, value: ConstantValue = None) -> Value:
        result = self.value()
        self.emit(Constant(result, value))
        self.constants[result] = value
        return result

    def number(self, value: Value) -> Optional[int]:
        constant = self.constants.get(value)
        return constant if type(constant) is int else None

    def folded(self, op: str, inputs: tuple[Value, ...]) -> Optional[Value]:
        if op == "-" and len(inputs) == 1 and (operand := self.number(inputs[0])) is not None:
            return self.constant(negate(Fix32(operand)).bits)
        if len(inputs) != 2:
            return None
        a, b = self.number(inputs[0]), self.number(inputs[1])
        if a is not None and b is not None:
            if op in ARITHMETIC and not (op in ("/", "%", "\\") and b == 0):
                return self.constant(ARITHMETIC[op](Fix32(a), Fix32(b)).bits)
            if op in COMPARISON:
                return self.constant(COMPARISON[op](Fix32(a), Fix32(b)))
        return None

    def block(self) -> _Block:
        result = _Block(len(self.blocks))
        self.blocks.append(result)
        return result

    def jump(self, target: _Block) -> None:
        if self.current.end is None:
            self.current.end = Jump(target.index)

    def load(self, binding: Binding | Cell) -> Value:
        if isinstance(binding, EnvRef):
            owner = self.load(binding.env)
            key = self.constant(p8scii.encode(binding.name))
            result = self.value()
            self.emit(LoadIndex(result, owner, key, IndexMode.LUA))
            return result
        if isinstance(binding, LocalRef) and binding.var in self.local_constants:
            return self.constant(self.local_constants[binding.var])
        if isinstance(binding, HeaderRef) and not self.is_builtin(binding.name):
            # its global held nil at startup: rand, which pico-8's header names but has no builtin for
            return self.constant()
        result = self.value()
        self.emit(Load(result, binding))
        return result

    def source(self, e: ast.Syntax) -> Source:
        return Source(self.res.ordinal(e), self.region, self.repeated)

    def arguments(self, exprs: Sequence[ast.Expr], every: bool = True) -> Arguments:
        if exprs and isinstance(exprs[-1], (ast.Call, ast.MethodCall, ast.Vararg)):
            prefix = tuple(self.expr(e) for e in exprs[:-1])
            tail = self.every_result(exprs[-1]) if every else self.expression(exprs[-1])
            if tail in self.spread:
                return Arguments(prefix + self.spread[tail])
            return Arguments(prefix, tail)
        return Arguments(tuple(self.expr(e) for e in exprs))

    def every_result(self, e: ast.Expr) -> Value:
        # a call whose every result is taken: a builtin that can give none must stay a call
        self.whole_results = True
        return self.expression(e)

    def pick(self, args: Arguments, index: int) -> Value:
        if index < len(args.prefix):
            return args.prefix[index]
        if args.tail in self.spread:
            return self.pick(Arguments(args.prefix + self.spread[args.tail]), index)
        if args.tail is None:
            return self.constant()
        result = self.value()
        self.emit(Pick(result, args.tail, index - len(args.prefix)))
        self.picked[result] = (args.tail, index - len(args.prefix))
        return result

    def expr(self, e: ast.Expr) -> Value:
        value = self.expression(e)
        if isinstance(e, (ast.Call, ast.MethodCall, ast.Vararg)):
            return self.pick(Arguments((), value), 0)
        return value

    def expression(self, e: ast.Expr) -> Value:
        result = self._expression(e)
        self.expressions[self.res.ordinal(e)] = result
        return result

    def _expression(self, e: ast.Expr) -> Value:
        match e:
            case ast.Nil():
                return self.constant()
            case ast.Number(_, literal) | ast.String(_, literal) | ast.Bool(_, literal):
                return self.constant(literal)
            case ast.Name():
                binding = self.res.binding(e)
                if isinstance(binding, GlobalRef) and is_constant_glyph(self.res, binding.name):
                    return self.constant(GLYPH_GLOBALS[binding.name])
                return self.load(binding)
            case ast.Paren(_, inner):
                return self.expr(inner)
            case ast.Vararg():
                result = self.value()
                self.emit(Variadic(result))
                return result
            case ast.Index(_, owner, indexed):
                obj, index = self.expr(owner), self.expr(indexed)
                result = self.value()
                self.emit(LoadIndex(result, obj, index, IndexMode.LUA))
                return result
            case ast.Table(_, fields, given_sizes):
                result = self.value()
                keys = [f.key.value for f in fields if isinstance(f.key, ast.String)]
                layout = keys and len(keys) == len(fields) and len(set(keys)) == len(keys) and len(keys) <= MAX_KEYS
                positional = sum(1 for f in fields if f.key is None)
                # every element stored as it is, which a trailing call or ... expanding into several would not be
                elements = 0 < positional == len(fields) <= MAX_ELEMENTS \
                    and not isinstance(fields[-1].value, (ast.Call, ast.MethodCall, ast.Vararg))
                slotted = len(keys) if layout else positional if elements else 0
                spreading = positional and fields[-1].key is None \
                    and isinstance(fields[-1].value, (ast.Call, ast.MethodCall, ast.Vararg))
                allocate = Allocate(result, self.source(e), slotted, keys=tuple(keys) if layout else (),
                                    array=0 if layout else positional, hash=0 if layout else len(fields) - positional,
                                    sizes=constructor_sizes(positional - spreading, len(fields) - positional)
                                    if given_sizes is None else given_sizes)
                allocated_in, allocated_at = self.current, len(self.current.operations)
                self.emit(allocate)
                position = 1
                slots = iter(range(slotted)) if slotted else None
                for i, item in enumerate(fields):
                    key = self.expr(item.key) if item.key is not None else self.constant(position << 16)
                    expanded = item.key is None and i == len(fields) - 1 and isinstance(item.value, (ast.Call, ast.MethodCall, ast.Vararg))
                    value = self.every_result(item.value) if expanded else self.expr(item.value)
                    if item.key is None:
                        position += 1
                        if expanded and value in self.spread:
                            for offset, spread in enumerate(self.spread[value]):
                                self.emit(StoreIndex(result, self.constant((position - 1 + offset) << 16), spread, IndexMode.RAW))
                            allocated_in.operations[allocated_at] = spread_allocation(allocate, position - 1,
                                                                                      len(self.spread[value]))
                            continue
                        if expanded:
                            self.emit(AppendResults(result, position - 1, value))
                            continue
                    self.emit(StoreIndex(result, key, value, IndexMode.RAW, next(slots) if slots else None))
                return result
            case ast.Function():
                captures = []
                for var in self.res.function(e).upvalues:
                    binding = LocalRef(var) if var.func is self.info else UpvalueRef(var, self.info.upvalues.index(var))
                    captures.append(CaptureCell(binding) if var.boxed else CaptureValue(self.load(binding)))
                result = self.value()
                self.emit(Closure(result, tuple(captures), self.res.function(e).index))
                return result
            case ast.Call():
                return self.call(e)
            case ast.MethodCall(_, owner, method, args):
                discarded, self.discarded = self.discarded, False
                obj = self.expr(owner)
                arguments = self.arguments(args)
                result = self.value()
                arguments = Arguments((obj,) + arguments.prefix, arguments.tail)
                self.calls[self.res.ordinal(e)] = Invocation(result, Method(p8scii.encode(method)), arguments)
                self.emit(Call(result, Method(p8scii.encode(method)), arguments, self.source(e)))
                if discarded:
                    self.each(result, arguments, self.res.ordinal(e))
                return result
            case ast.BinOp(_, op, left, right) if op in ("and", "or"):
                lhs = self.expr(left)
                before = self.current.index
                rhs, merge = self.block(), self.block()
                self.current.end = Branch(lhs, rhs.index if op == "and" else merge.index,
                                          merge.index if op == "and" else rhs.index)
                self.current = rhs
                value = self.expr(right)
                after = self.current.index
                self.jump(merge)
                self.current = merge
                result = self.value()
                self.emit(Phi(result, ((before, lhs), (after, value))))
                return result
            case ast.BinOp(_, "..", _, _):
                parts: list[Value] = []
                self.concatenated(e, parts)
                if len(parts) == 1:
                    return parts[0]
                result = self.value()
                self.emit(Compute(result, Operator.CONCATENATE, tuple(parts), self.source(e)))
                return result
            case ast.BinOp(_, op, left, right):
                inputs = (self.expr(left), self.expr(right))
                op = "!=" if op == "~=" else op
                folded = self.folded(op, inputs)
                if folded is not None:
                    return folded
                result = self.value()
                self.emit(Compute(result, Operator(op), inputs, self.source(e)))
                return result
            case ast.UnOp(_, op, operand):
                value = self.expr(operand)
                result = self.value()
                if op in ("@", "%", "$"):
                    self.emit(ReadMemory(result, value, {"@": MemoryWidth.BYTE, "%": MemoryWidth.HALF, "$": MemoryWidth.WORD}[op]))
                elif (folded := self.folded(op, (value,))) is not None:
                    return folded
                else:
                    self.emit(Compute(result, Operator(op), (value,), self.source(e)))
                return result
        raise AssertionError(f"unhandled lowered expression {e!r}")

    def concatenated(self, e: ast.Expr, parts: list[Value]) -> None:
        # only a chain of nothing but string literals joins here: with any other operand, __concat must see
        # each piece in the order Lua evaluates them
        literal = literal_string(e)
        if literal is not None:
            parts.append(self.constant(literal))
        elif isinstance(e, ast.BinOp) and e.op == "..":
            self.concatenated(e.left, parts)
            self.concatenated(e.right, parts)
        else:
            parts.append(self.expr(e))

    def call(self, e: ast.Call) -> Value:
        whole_results, self.whole_results = self.whole_results, False
        discarded, self.discarded = self.discarded, False
        global_name = e.func.name \
            if isinstance(e.func, ast.Name) and isinstance(self.res.binding(e.func), GlobalRef) else None
        callee = self.known_globals.get(global_name) if global_name is not None else None
        function = self.expr(e.func)
        args = self.arguments(e.args)
        result = self.value()
        builtin = self.res.builtin_name(e.func, self.is_builtin)
        start = self.folder.start_fold(id(e))
        if start is not None:
            self.started(start, result)
            return result
        if builtin is not None:
            self.evaluate_builtin(builtin, args, result)
        if global_name is not None and callee is not None and self.folder.folds_function(global_name) \
                and self.fold(e, args, result, lambda inputs: self.folder.fold_function(global_name, inputs)):
            return result
        action = BUILTIN_ACTIONS.get(builtin) if builtin is not None else None
        # where every result counts, these give nothing back in cases an action's single result can't show:
        # rnd({}) and add() with no table, which the builtins themselves handle
        if action in (BuiltinAction.RANDOM, BuiltinAction.ADD) and whole_results:
            action = None
        # the action would read an argument the call may not pass as nil, so the builtin, which sees how many it
        # passes, decides; rnd() passes none at all, which is rnd(1)
        absent = action in ACTION_ARGUMENTS and len(args.prefix) < ACTION_ARGUMENTS[action]
        if absent and not (action == BuiltinAction.RANDOM and args == Arguments(())):
            action = None
        target = Direct(callee.index) if callee is not None else Builtin(builtin) if builtin is not None else Indirect(function)
        self.calls[self.res.ordinal(e)] = Invocation(result, target, args)
        if action == BuiltinAction.RAW_GET:
            owner = self.pick(args, 0)
            key = self.pick(args, 1)
            self.emit(LoadIndex(result, owner, key, IndexMode.RAW))
        elif action == BuiltinAction.RANDOM:
            self.emit(Random(result, self.constant(1 << 16) if absent else self.pick(args, 0)))
        elif action == BuiltinAction.RAW_SET:
            owner = self.pick(args, 0)
            key = self.pick(args, 1)
            value = self.pick(args, 2)
            self.emit(StoreIndex(owner, key, value, IndexMode.RAW))
            self.emit(Alias(result, owner))
        elif action == BuiltinAction.ADD:
            owner, value = self.pick(args, 0), self.pick(args, 1)
            position = self.pick(args, 2) if len(args.prefix) >= 3 or args.tail is not None else None
            self.emit(Append(owner, value, position, args))
            # the value added, or nil with no table to add it to: `owner and value`, since any other owner is an
            # error in add itself; a statement's add needs no result, nor the branch that makes it
            if discarded:
                self.emit(Alias(result, value))
                return result
            before = self.current.index
            present, merge = self.block(), self.block()
            self.current.end = Branch(owner, present.index, merge.index)
            self.current = present
            self.jump(merge)
            self.current = merge
            self.emit(Phi(result, ((before, owner), (present.index, value))))
        elif action == BuiltinAction.SET_METATABLE:
            self.emit(SetMetatable(result, self.pick(args, 0), self.pick(args, 1)))
        else:
            self.emit(Call(result, target, args, self.source(e)))
            if discarded and may_walk(target):
                self.each(result, args, self.res.ordinal(e))
        return result

    def fold(self, e: ast.Call, args: Arguments, result: Value,
             evaluate: Callable[[tuple[Folded, ...]], Optional[Evaluation]]) -> bool:
        """Works the call out at compile time with `evaluate` if every argument is a constant, giving result as a
        bundle of its results; a table among the arguments is a folded call's own, which nothing else can have
        changed."""
        inputs = self.folded_inputs(args)
        evaluation = None if inputs is None else evaluate(inputs)
        if evaluation is None:
            return False
        # a table as a key would be a new one, which no lookup with the cart's own table finds
        if any(isinstance(item, FoldedTable) and table_keyed_by_table(item)
               for item in evaluation.results + tuple(arg for _, args in evaluation.console for arg in args)):
            return False
        # the console calls the call made, made again where it was
        for name, console_args in evaluation.console:
            source = Source(self.folder.nested_site(), self.region, self.repeated)
            arguments = Arguments(tuple(self.folded_value(source, item) for item in console_args))
            made = self.value()
            self.calls[source.expression] = Invocation(made, Builtin(name), arguments)
            self.emit(Call(made, Builtin(name), arguments, source))
        self.spread[result] = tuple(self.folded_value(self.source(e), item) for item in evaluation.results)
        return True

    def folded_inputs(self, args: Arguments) -> Optional[tuple[Folded, ...]]:
        """The arguments as the evaluator takes them, if each is a constant, a folded call's table or a result of a
        builtin call the evaluator worked out."""
        inputs: list[Folded] = []
        for value in args.prefix:
            if value in self.constants:
                inputs.append(self.constants[value])
            elif value in self.folded_tables:
                inputs.append(self.folded_tables[value][0])
            elif value in self.picked and self.picked[value][0] in self.evaluated:
                call, index = self.picked[value]
                results = self.evaluated[call]
                inputs.append(results[index] if index < len(results) else None)
            else:
                return None
        if args.tail is None:
            return tuple(inputs)
        if args.tail not in self.evaluated:
            return None
        return tuple(inputs) + self.evaluated[args.tail]

    def evaluate_builtin(self, name: str, args: Arguments, result: Value) -> None:
        inputs = self.folded_inputs(args)
        evaluation = None if inputs is None else self.folder.fold(name, inputs)
        if evaluation is not None:
            self.evaluated[result] = evaluation.results

    def folded_value(self, source: Source, item: Folded) -> Value:
        """A value of what a folded call gave: a constant, or a table built here by a constructor of `source`."""
        if not isinstance(item, FoldedTable):
            return self.constant(item)
        table = self.value()
        self.folded_tables[table] = (item, source, self.current.index, len(self.current.operations))
        return table

    def started(self, start: StartFold, result: Value) -> None:
        """What a call at the start of _init worked out leaves where it was: the console calls it made, the
        globals it changed and its results, each table among them built once wherever it is held."""
        items = [arg for _, args in start.evaluation.console for arg in args] \
            + [value for _, value in start.written] + list(start.evaluation.results)
        held: dict[int, int] = {}
        given: list[FoldedTable] = []
        new: list[FoldedTable] = []

        def count(item: Folded) -> None:
            if not isinstance(item, FoldedTable):
                return
            held[id(item)] = held.get(id(item), 0) + 1
            if held[id(item)] > 1:
                return
            if id(item) in start.paths:
                given.append(item)
                return
            for inner in list(item.array) + [x for pair in item.hash for x in pair]:
                count(inner)
            new.append(item)

        for item in items:
            count(item)
        built: dict[int, Value] = {}
        # the tables the call was given, read from where they are before the stores below change them
        for table in given:
            name, keys = start.paths[id(table)]
            value = self.value()
            self.emit(Load(value, GlobalRef(name)))
            for key in keys:
                inner = self.value()
                self.emit(LoadIndex(inner, value, self.constant(key), IndexMode.RAW))
                value = inner
            built[id(table)] = value
        # new is in the order tables finish, so a table is built before what holds it; all of them before anything
        # takes one, a run the backend builds from data
        for table in new:
            value = self.value()
            source = Source(self.folder.nested_site(), self.region, self.repeated)
            for op in self.constructor(value, source, table, Construction.DATA, built):
                self.emit(op)
            built[id(table)] = value

        def value_of(item: Folded) -> Value:
            if not isinstance(item, FoldedTable):
                return self.constant(item)
            return built[id(item)]

        for name, console_args in start.evaluation.console:
            source = Source(self.folder.nested_site(), self.region, self.repeated)
            arguments = Arguments(tuple(value_of(item) for item in console_args))
            made = self.value()
            self.calls[source.expression] = Invocation(made, Builtin(name), arguments)
            self.emit(Call(made, Builtin(name), arguments, source))
        for name, item in start.written:
            self.emit(Store(GlobalRef(name), value_of(item)))
        self.spread[result] = tuple(value_of(item) for item in start.evaluation.results)

    def constructor(self, result: Value, source: Source, table: FoldedTable, construction: Construction,
                    built: Optional[dict[int, Value]] = None) -> list[Operation[Solved]]:
        """The operations of a constructor that makes a folded table: its FoldedAllocate, after those of the tables
        within it; a table within it that is in `built` is the value there."""
        operations: list[Operation[Solved]] = []
        held: list[Value] = []

        def piece(item: Folded) -> Piece:
            if not isinstance(item, FoldedTable):
                return item
            if built is not None and id(item) in built:
                value = built[id(item)]
            else:
                # made just before the table holding it, a constructor of its own
                value = self.value()
                nested = Source(self.folder.nested_site(), source.region, source.repeated)
                operations.extend(self.constructor(value, nested, item, construction, built))
            held.append(value)
            return Held(len(held) - 1)

        def scalar(key: Folded) -> Scalar:
            assert not isinstance(key, FoldedTable), "a fold giving a table keyed by a table isn't taken"
            return key

        contents = Contents(tuple(piece(item) for item in table.array),
                            tuple((scalar(key), piece(item)) for key, item in table.hash))
        operations.append(folded_allocation(result, source, contents, table.sizes, construction, tuple(held)))
        return operations

    def make_folded_tables(self) -> None:
        used = {value for block in self.blocks for item in list(block.operations) + ([block.end] if block.end else [])
                for value in operands(item)}
        made = [(index, position, table) for table, (_, _, index, position) in self.folded_tables.items() if table in used]
        # from the end of each block, so the positions still to come stay where they were
        for index, position, table in sorted(made, key=lambda m: (m[0], -m[1])):
            folded, source, _, _ = self.folded_tables[table]
            # the main chunk runs once, but for its loops
            construction = Construction.DATA if self.info.node is None and not source.repeated else Construction.CODE
            self.blocks[index].operations[position:position] = self.constructor(table, source, folded, construction)

    def prepare(self, target: ast.Target) -> Union[Binding, tuple[Value, Value]]:
        """Where an assignment stores: a variable, or a table and key evaluated before the values assigned."""
        if isinstance(target, ast.Name):
            binding = self.res.binding(target)
            if isinstance(binding, EnvRef):
                return self.load(binding.env), self.constant(p8scii.encode(binding.name))
            return binding
        return self.expr(target.obj), self.expr(target.key)

    def store(self, target: Union[Binding, tuple[Value, Value]], value: Value) -> None:
        if isinstance(target, tuple):
            owner, key = target
            self.emit(StoreIndex(owner, key, value, IndexMode.LUA))
        else:
            self.emit(Store(target, value))

    def statements(self, body: ast.Block) -> None:
        for stmt in body.stmts:
            if self.current.end is not None:
                self.current = self.block()
            self.emit(Line(stmt.line))
            match stmt:
                case ast.Local(_, _, values):
                    args = self.arguments(values, every=False)
                    for i, var in enumerate(self.res.declarations[id(stmt)]):
                        binding = LocalRef(var)
                        self.regions[binding] = self.region
                        value = self.pick(args, i)
                        self.emit(Store(binding, value, fresh=True))
                        if value in self.constants and not var.reassigned:
                            self.local_constants[var] = self.constants[value]
                case ast.LocalFunction(_, _, function):
                    binding = LocalRef(self.res.declarations[id(stmt)][0])
                    self.regions[binding] = self.region
                    self.emit(Store(binding, self.constant(), fresh=True))
                    self.emit(Store(binding, self.expr(function)))
                case ast.Assign(_, targets, values):
                    stored = [self.prepare(t) for t in targets]
                    args = self.arguments(values, every=False)
                    for i, target in enumerate(stored):
                        self.store(target, self.pick(args, i))
                case ast.CompoundAssign(_, target, op, value):
                    prepared = self.prepare(target)
                    current = self.value()
                    if isinstance(prepared, tuple):
                        owner, key = prepared
                        self.emit(LoadIndex(current, owner, key, IndexMode.LUA))
                    else:
                        self.emit(Load(current, prepared))
                    self.expressions[self.res.ordinal(target)] = current
                    rhs = self.expr(value)
                    result = self.value()
                    self.emit(Compute(result, Operator(op), (current, rhs), self.source(stmt)))
                    self.store(prepared, result)
                case ast.CallStmt(_, call):
                    # the call takes it first thing, before its arguments could see it
                    self.discarded = True
                    self.expr(call)
                case ast.Return(_, (ast.Call() as call,)) if id(stmt) in self.res.self_tail_calls:
                    self.restart_if_self(call)
                    self.current.end = Return(self.arguments((call,)), self.res.ordinal(call))
                case ast.Return(_, values):
                    args = self.arguments(values)
                    source = values[0] if len(values) == 1 else None
                    while isinstance(source, ast.Paren):
                        source = source.expr
                    self.current.end = Return(args, self.res.ordinal(source) if source is not None else None)
                case ast.Do(_, nested):
                    self.statements(nested)
                case ast.If(_, clauses, other):
                    merge = self.block()
                    for cond, nested in clauses:
                        value = self.expr(cond)
                        yes, no = self.block(), self.block()
                        self.current.end = Branch(value, yes.index, no.index)
                        self.current = yes
                        self.statements(nested)
                        self.jump(merge)
                        self.current = no
                    if other is not None:
                        self.statements(other)
                    self.jump(merge)
                    self.current = merge
                case ast.While(_, cond, nested):
                    header, body_block, end = self.block(), self.block(), self.block()
                    self.jump(header)
                    self.current = header
                    self.repeated = True
                    value = self.expr(cond)
                    self.repeated = False
                    self.current.end = Branch(value, body_block.index, end.index)
                    self.loop_body(stmt, nested, body_block, header, end)
                case ast.Repeat(_, nested, cond):
                    body_block, end = self.block(), self.block()
                    self.jump(body_block)
                    self.current = body_block
                    region = self.region
                    self.region += (self.res.ordinal(stmt),)
                    self.breaks.append(end.index)
                    self.statements(nested)
                    value = self.expr(cond)
                    self.current.end = Branch(value, end.index, body_block.index)
                    self.breaks.pop()
                    self.region = region
                    self.current = end
                case ast.NumericFor(_, _, start, stop, step, nested):
                    first, last = self.expr(start), self.expr(stop)
                    stride = self.expr(step) if step else self.constant(65536)
                    state = self.value()
                    self.emit(NumericState(state, first, last, stride))
                    header, body_block, end = self.block(), self.block(), self.block()
                    self.jump(header)
                    self.current = header
                    value, valid = self.value(), self.value()
                    self.emit(NumericNext(state, value, valid, self.res.ordinal(stmt)))
                    self.current.end = Branch(valid, body_block.index, end.index)
                    self.current = body_block
                    binding = LocalRef(self.res.declarations[id(stmt)][0])
                    self.regions[binding] = self.region + (self.res.ordinal(stmt),)
                    self.emit(Store(binding, value, fresh=True))
                    self.loop_body(stmt, nested, body_block, header, end)
                case ast.GenericFor(_, _, exprs, nested):
                    self.iterator(stmt, exprs, nested)
                case ast.Break():
                    self.current.end = Jump(self.breaks[-1])
                case ast.Goto():
                    self.has_goto = True
                    label = self.res.goto_targets[id(stmt)]
                    if id(label) not in self.labels:
                        self.labels[id(label)] = self.block().index
                    self.current.end = Jump(self.labels[id(label)])
                case ast.Label():
                    if id(stmt) not in self.labels:
                        self.labels[id(stmt)] = self.block().index
                    landing = self.blocks[self.labels[id(stmt)]]
                    self.jump(landing)
                    self.current = landing

    def loop_body(self, stmt: ast.Stmt, nested: ast.Block, body: _Block, header: _Block, end: _Block) -> None:
        self.current = body
        region = self.region
        self.region += (self.res.ordinal(stmt),)
        self.breaks.append(end.index)
        self.statements(nested)
        self.jump(header)
        self.breaks.pop()
        self.region = region
        self.current = end

    def iterator(self, stmt: ast.GenericFor, exprs: tuple[ast.Expr, ...], nested: ast.Block) -> None:
        lone = exprs[0] if len(exprs) == 1 and isinstance(exprs[0], (ast.Call, ast.MethodCall)) else None
        args = self.arguments(exprs, every=False)

        def body(step: Value) -> None:
            for i, var in enumerate(self.res.declarations[id(stmt)]):
                binding = LocalRef(var)
                self.regions[binding] = self.region
                value = self.value()
                self.emit(IterationPick(value, step, i))
                self.emit(Store(binding, value, fresh=True))
            self.statements(nested)
        self.walk(self.res.ordinal(stmt), args, self.made_call(lone, args), body, IterationOrigin.FOR)

    def made_call(self, lone: Optional[ast.Expr], args: Arguments) -> Optional[tuple[Value, Value]]:
        """The call whose results a for's expressions are, and its first argument: the lone call they are, unless
        an action or a fold made it something else."""
        if lone is None or args.prefix or args.tail is None or not self.current.operations:
            return None
        last = self.current.operations[-1]
        if not isinstance(last, Call) or last.result != args.tail:
            return None
        return last.result, self.pick(last.arguments, 0)

    def each(self, call: Value, args: Arguments, loop: int) -> None:
        """The loop the call just made is where value-flow finds it calls foreach: what follows the call in its
        block, and the blocks after it, are that loop's, which controlflow.walked drops where it is any other."""
        table, function = self.pick(args, 0), self.pick(args, 1)

        def body(step: Value) -> None:
            element = self.value()
            self.emit(IterationPick(element, step, 0))
            self.emit(Call(self.value(), Indirect(function), Arguments((element,)),
                           Source(loop, self.region, self.repeated)))
        self.walk(loop, Arguments((function, table)), (call, table), body, IterationOrigin.CALL)

    def walk(self, loop: int, args: Arguments, call: Optional[tuple[Value, Value]], body: Callable[[Value], None],
             origin: IterationOrigin) -> None:
        """A generic for over what args give, whose body `body` lowers from the step's results."""
        function, invariant, control = (self.pick(args, i) for i in range(3))
        start = self.value()
        made, argument = call if call is not None else (None, None)
        self.emit(IterationStart(start, function, invariant, control, made, argument, loop, origin))
        self.cells += 1
        cell = Cell(self.cells)
        self.regions[cell] = self.region
        self.emit(Store(cell, control, fresh=True))
        header, block, end = self.block(), self.block(), self.block()
        self.jump(header)
        self.current = header
        result = self.value()
        self.emit(IterationStep(result, start, self.load(cell), self.may_equal, loop,
                                Source(loop, self.region, self.repeated)))
        first = self.pick(Arguments((), result), 0)
        self.emit(Store(cell, first))
        self.current.end = Branch(first, block.index, end.index, Condition.NON_NIL)
        self.current = block
        region = self.region
        self.region += (loop,)
        self.breaks.append(end.index)
        body(result)
        self.jump(header)
        self.breaks.pop()
        self.region = region
        self.current = end

    def restart_if_self(self, call: ast.Call) -> None:
        """`return f(...)` where f holds the function it's in: its arguments become the parameters and the
        function starts again, as Lua's tail call would leave no frame behind; otherwise the call is made.
        Reading f again for the call reads what was checked, as nothing runs in between."""
        same = self.value()
        self.emit(CallsSelf(same, self.expr(call.func)))
        again, other = self.block(), self.block()
        self.current.end = Branch(same, again.index, other.index)
        self.current = again
        args = self.arguments(call.args)
        values = [self.pick(args, i) for i in range(len(self.info.params))]
        for var, value in zip(self.info.params, values, strict=True):
            self.emit(Store(LocalRef(var), value, fresh=True))
        assert self.restart is not None
        self.jump(self.restart)
        self.current = other

    def lower(self, body: ast.Block) -> Function[Solved]:
        if any(id(node) in self.res.self_tail_calls for node in self.res.syntax.own_nodes(body)):
            # the body is a loop its self tail calls go round, so what it makes in one run lives in that run only
            self.restart = self.block()
            self.jump(self.restart)
            self.current = self.restart
            # only a function's own name makes a self tail call, which the main chunk has none of
            assert self.info.node is not None
            self.region += (self.res.ordinal(self.info.node),)
        self.statements(body)
        self.make_folded_tables()
        all_blocks = tuple(Block(b.index, tuple(b.operations), b.end or Return(Arguments(()))) for b in self.blocks)
        reachable, pending = set(), [0]
        while pending:
            index = pending.pop()
            if index in reachable:
                continue
            reachable.add(index)
            pending.extend(successors(all_blocks[index].end))
        blocks = tuple(b for b in all_blocks if b.index in reachable)
        return Function(self.info.index, tuple(LocalRef(v) for v in self.info.params),
                        self.info.node is not None and self.info.node.is_vararg, blocks, self.regions, self.has_goto, self.expressions, self.calls,
                        tuple(b for b in all_blocks if b.index not in reachable))


def table_keyed_by_table(table: FoldedTable) -> bool:
    """Whether the table or one within it has a table as a key."""
    return any(isinstance(key, FoldedTable) for key, _ in table.hash) or any(
        isinstance(item, FoldedTable) and table_keyed_by_table(item) for item in list(table.array) + [v for _, v in table.hash])


def lower(res: Resolution, functions: Sequence[tuple[FunctionInfo, ast.Block]], known_globals: dict[str, FunctionInfo],
          is_builtin: Callable[[str], bool], folder: Folder, may_equal: bool = True) -> dict[int, Function[Solved]]:
    return {info.index: Lowerer(res, info, known_globals, is_builtin, folder, may_equal).lower(body)
            for info, body in functions}
