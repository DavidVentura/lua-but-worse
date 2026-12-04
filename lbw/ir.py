from dataclasses import dataclass, field
from enum import Enum, auto
from functools import cached_property
from types import MappingProxyType
from typing import Mapping, Optional

from . import ast
from .fix32 import ARITHMETIC, COMPARISON, Fix32, negate
from .layout import MAX_KEYS
from .lexer import GLYPH_GLOBALS
from .resolve import Binding, EnvRef, GlobalRef, LocalRef, Resolution, UpvalueRef, is_constant_glyph
from .results import ResultCount


@dataclass(frozen=True)
class Value:
    index: int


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


class Condition(Enum):
    TRUTHY = auto()
    NON_NIL = auto()


class IteratorKind(Enum):
    ALL = auto()
    PAIRS = auto()
    IPAIRS = auto()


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
class Constant:
    result: Value
    value: bytes | int | bool | None


@dataclass(frozen=True)
class Load:
    result: Value
    binding: Binding | Cell


@dataclass(frozen=True)
class Store:
    binding: Binding | Cell
    value: Value
    # a declaration starts a new instance of the variable: a closure made earlier keeps the old one
    fresh: bool = False


@dataclass(frozen=True)
class Line:
    number: int


@dataclass(frozen=True)
class Variadic:
    result: Value


@dataclass(frozen=True)
class HeapStorage:
    pass


@dataclass(frozen=True)
class FrameStorage:
    index: int
    fields: int

    def __post_init__(self):
        assert self.index >= 0 and 1 <= self.fields <= MAX_KEYS


@dataclass(frozen=True)
class CallerStorage:
    fields: int

    def __post_init__(self):
        assert 1 <= self.fields <= MAX_KEYS


StorageTarget = HeapStorage | FrameStorage | CallerStorage
HEAP_STORAGE = HeapStorage()


@dataclass(frozen=True)
class Allocate:
    result: Value
    source: Source
    fields: int
    storage: StorageTarget = HEAP_STORAGE
    # a constructor of only constant string keys: its keys in slot order, whose values are the stores naming their slot
    keys: tuple[bytes, ...] = ()
    # the array and hash entries a constructor of any other keys starts with
    array: int = 0
    hash: int = 0


@dataclass(frozen=True)
class LoadIndex:
    result: Value
    owner: Value
    key: Value
    mode: IndexMode


@dataclass(frozen=True)
class StoreIndex:
    owner: Value
    key: Value
    value: Value
    mode: IndexMode
    # a constructor's own store into the slot of this index among its keys; a later rawset on the table isn't one
    slot: Optional[int] = None


@dataclass(frozen=True)
class Compute:
    result: Value
    operator: Operator
    inputs: tuple[Value, ...]


@dataclass(frozen=True)
class ReadMemory:
    result: Value
    address: Value
    width: MemoryWidth


@dataclass(frozen=True)
class Phi:
    result: Value
    incoming: tuple[tuple[int, Value], ...]


@dataclass(frozen=True)
class Alias:
    result: Value
    value: Value


@dataclass(frozen=True)
class Append:
    owner: Value
    value: Value
    position: Optional[Value] = None
    arguments: Optional[Arguments] = None


@dataclass(frozen=True)
class AppendResults:
    owner: Value
    start: int
    bundle: Value


@dataclass(frozen=True)
class Random:
    result: Value
    owner: Value


@dataclass(frozen=True)
class SetMetatable:
    result: Value
    owner: Value
    metatable: Value


@dataclass(frozen=True)
class Pick:
    result: Value
    bundle: Value
    index: int


# A value of a for-in step taken inside the loop's body, which only runs once the step's first value passed the
# end test: none of its values is the nil that ends iteration. The header's own pick, the one tested, can be.
@dataclass(frozen=True)
class IterationPick(Pick):
    pass


@dataclass(frozen=True)
class CaptureValue:
    value: Value


@dataclass(frozen=True)
class CaptureCell:
    binding: Binding


@dataclass(frozen=True)
class Closure:
    result: Value
    captures: tuple[CaptureValue | CaptureCell, ...]
    function: int


@dataclass(frozen=True)
class Retain:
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
class Call:
    result: Value
    target: Direct | Indirect | Method | Builtin
    arguments: Arguments
    source: Source
    result_storage: StorageTarget = HEAP_STORAGE


@dataclass(frozen=True)
class IteratorNext:
    result: Value
    kind: IteratorKind
    state: Value
    control: Value
    invokes_equality: bool
    loop: int


@dataclass(frozen=True)
class IteratorState:
    result: Value
    kind: IteratorKind
    table: Value


# the control value a pairs or ipairs loop starts from: the third of what pairs or ipairs gave
@dataclass(frozen=True)
class IteratorControl:
    result: Value
    kind: IteratorKind
    state: Value


@dataclass(frozen=True)
class NumericState:
    result: Value
    start: Value
    stop: Value
    step: Value


@dataclass(frozen=True)
class NumericNext:
    state: Value
    value: Value
    valid: Value


Operation = Line | Constant | Load | Store | Variadic | Allocate | LoadIndex | StoreIndex | Compute | ReadMemory | Phi | Alias | Append | AppendResults | Random | SetMetatable | Pick | Closure | Retain | Call | IteratorNext | IteratorState | IteratorControl | NumericState | NumericNext


def operands(item) -> tuple[Value, ...]:
    produced = set(results(item)) if not isinstance(item, (Jump, Branch, Return)) else set()
    found = []

    def walk(x):
        if isinstance(x, Value):
            if x not in produced:
                found.append(x)
        elif isinstance(x, (tuple, list)):
            for y in x:
                walk(y)
        elif isinstance(x, Arguments):
            walk(x.values())
        elif isinstance(x, Indirect):
            walk(x.value)

    for name in item.__dataclass_fields__:
        walk(getattr(item, name))
    return tuple(found)


def results(op: Operation) -> tuple[Value, ...]:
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


@dataclass(frozen=True)
class Block:
    index: int
    operations: tuple[Operation, ...]
    end: Jump | Branch | Return | Unreachable


@dataclass(frozen=True)
class Invocation:
    result: Value
    target: Direct | Indirect | Method | Builtin
    arguments: Arguments


@dataclass(frozen=True)
class Function:
    index: int
    params: tuple[LocalRef, ...]
    variadic: bool
    blocks: tuple[Block, ...]
    regions: dict[Binding | Cell, tuple[int, ...]]
    has_goto: bool
    expressions: dict[int, Value] = field(default_factory=dict)
    calls: dict[int, Invocation] = field(default_factory=dict)
    unreachable: tuple[Block, ...] = ()
    frame_storage: tuple[FrameStorage, ...] = ()
    result_storage: Optional[CallerStorage] = None

    @cached_property
    def constants(self) -> dict[Value, bytes | int | bool | None]:
        return {op.result: op.value for block in self.blocks + self.unreachable for op in block.operations
                if isinstance(op, Constant)}


class BuiltinAction(Enum):
    RAW_GET = auto()
    RAW_SET = auto()
    ADD = auto()
    RANDOM = auto()
    SET_METATABLE = auto()


BUILTIN_ACTIONS = {"rawget": BuiltinAction.RAW_GET, "rawset": BuiltinAction.RAW_SET,
                   "add": BuiltinAction.ADD, "rnd": BuiltinAction.RANDOM,
                   "setmetatable": BuiltinAction.SET_METATABLE}
ITERATORS = {"all": IteratorKind.ALL, "pairs": IteratorKind.PAIRS, "ipairs": IteratorKind.IPAIRS}


def literal_string(e) -> Optional[bytes]:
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
        self.operations: list[Operation] = []
        self.end: Optional[Jump | Branch | Return] = None


class Lowerer:
    def __init__(self, res: Resolution, info, known_globals, is_builtin, may_equal: bool,
                 grown: Mapping[int, tuple[bytes, ...]]):
        self.res, self.info = res, info
        self.grown = grown
        self.known_globals, self.is_builtin = known_globals, is_builtin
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

    def value(self) -> Value:
        self.values += 1
        return Value(self.values)

    def emit(self, operation: Operation):
        self.current.operations.append(operation)

    def constant(self, value=None) -> Value:
        result = self.value()
        self.emit(Constant(result, value))
        self.constants[result] = value
        return result

    def number(self, value: Value) -> Optional[int]:
        constant = self.constants.get(value)
        return constant if type(constant) is int else None

    def folded(self, op: str, inputs: tuple[Value, ...]) -> Optional[Value]:
        if op == "-" and len(inputs) == 1 and self.number(inputs[0]) is not None:
            return self.constant(negate(Fix32(self.number(inputs[0]))).bits)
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

    def jump(self, target: _Block):
        if self.current.end is None:
            self.current.end = Jump(target.index)

    def load(self, binding) -> Value:
        if isinstance(binding, EnvRef):
            owner = self.load(binding.env)
            key = self.constant(binding.name.encode())
            result = self.value()
            self.emit(LoadIndex(result, owner, key, IndexMode.LUA))
            return result
        result = self.value()
        self.emit(Load(result, binding))
        return result

    def source(self, e) -> Source:
        return Source(id(e), self.region, self.repeated)

    def arguments(self, exprs, every: bool = True) -> Arguments:
        if exprs and isinstance(exprs[-1], (ast.Call, ast.MethodCall, ast.Vararg)):
            prefix = tuple(self.expr(e) for e in exprs[:-1])
            return Arguments(prefix, self.every_result(exprs[-1]) if every else self.expression(exprs[-1]))
        return Arguments(tuple(self.expr(e) for e in exprs))

    def every_result(self, e) -> Value:
        # a call whose every result is taken: a builtin that can give none must stay a call
        self.whole_results = True
        return self.expression(e)

    def pick(self, args: Arguments, index: int) -> Value:
        if index < len(args.prefix):
            return args.prefix[index]
        if args.tail is None:
            return self.constant()
        result = self.value()
        self.emit(Pick(result, args.tail, index - len(args.prefix)))
        return result

    def expr(self, e) -> Value:
        value = self.expression(e)
        if isinstance(e, (ast.Call, ast.MethodCall, ast.Vararg)):
            return self.pick(Arguments((), value), 0)
        return value

    def expression(self, e) -> Value:
        result = self._expression(e)
        self.expressions[id(e)] = result
        return result

    def _expression(self, e) -> Value:
        match e:
            case ast.Nil():
                return self.constant()
            case ast.Number(_, value) | ast.String(_, value) | ast.Bool(_, value):
                return self.constant(value)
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
            case ast.Index(_, owner, key):
                obj, index = self.expr(owner), self.expr(key)
                result = self.value()
                self.emit(LoadIndex(result, obj, index, IndexMode.LUA))
                return result
            case ast.Table(_, fields):
                result = self.value()
                keys = [f.key.value for f in fields if isinstance(f.key, ast.String)]
                # keys written after construction to every table this constructor builds get their slots here,
                # starting as nil, so those writes and the reads after them use the slot instead of a hash part
                grown = self.grown.get(id(e), ())
                # an empty constructor has no keys of its own, but takes a layout once writes give it some
                layout = (keys or grown) and len(keys) == len(fields) and len(set(keys)) == len(keys) \
                    and len(keys) + len(grown) <= MAX_KEYS
                keys = keys + list(grown) if layout else keys
                positional = sum(1 for f in fields if f.key is None)
                self.emit(Allocate(result, self.source(e), len(keys) if layout else 0, keys=tuple(keys) if layout else (),
                                   array=0 if layout else positional, hash=0 if layout else len(fields) - positional))
                position = 1
                slots = iter(range(len(keys))) if layout else None
                for i, item in enumerate(fields):
                    key = self.expr(item.key) if item.key is not None else self.constant(position << 16)
                    expanded = item.key is None and i == len(fields) - 1 and isinstance(item.value, (ast.Call, ast.MethodCall, ast.Vararg))
                    value = self.every_result(item.value) if expanded else self.expr(item.value)
                    if item.key is None:
                        position += 1
                        if expanded:
                            self.emit(AppendResults(result, position - 1, value))
                            continue
                    self.emit(StoreIndex(result, key, value, IndexMode.RAW, next(slots) if layout else None))
                if layout:
                    for key in grown:
                        self.emit(StoreIndex(result, self.constant(key), self.constant(None), IndexMode.RAW, next(slots)))
                return result
            case ast.Function():
                captures = []
                for var in self.res.function(e).upvalues:
                    binding = LocalRef(var) if var.func is self.info else UpvalueRef(var, self.info.upvalues.index(var))
                    captures.append(CaptureCell(binding) if var.boxed else CaptureValue(self.load(binding)))
                result = self.value()
                self.emit(Closure(result, tuple(captures), id(self.res.function(e))))
                return result
            case ast.Call():
                return self.call(e)
            case ast.MethodCall(_, owner, method, args):
                obj = self.expr(owner)
                arguments = self.arguments(args)
                result = self.value()
                arguments = Arguments((obj,) + arguments.prefix, arguments.tail)
                self.calls[id(e)] = Invocation(result, Method(method.encode()), arguments)
                self.emit(Call(result, Method(method.encode()), arguments, self.source(e)))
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
                parts = []
                self.concatenated(e, parts)
                if len(parts) == 1:
                    return parts[0]
                result = self.value()
                self.emit(Compute(result, Operator.CONCATENATE, tuple(parts)))
                return result
            case ast.BinOp(_, op, left, right):
                inputs = (self.expr(left), self.expr(right))
                op = "!=" if op == "~=" else op
                folded = self.folded(op, inputs)
                if folded is not None:
                    return folded
                result = self.value()
                self.emit(Compute(result, Operator(op), inputs))
                return result
            case ast.UnOp(_, op, operand):
                value = self.expr(operand)
                result = self.value()
                if op in ("@", "%", "$"):
                    self.emit(ReadMemory(result, value, {"@": MemoryWidth.BYTE, "%": MemoryWidth.HALF, "$": MemoryWidth.WORD}[op]))
                elif (folded := self.folded(op, (value,))) is not None:
                    return folded
                else:
                    self.emit(Compute(result, Operator(op), (value,)))
                return result
        raise AssertionError(f"unhandled lowered expression {e!r}")

    def concatenated(self, e, parts: list[Value]):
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
        callee = self.known_globals.get(e.func.name) \
            if isinstance(e.func, ast.Name) and isinstance(self.res.binding(e.func), GlobalRef) else None
        function = self.expr(e.func)
        args = self.arguments(e.args)
        result = self.value()
        builtin = self.res.builtin_name(e.func, self.is_builtin)
        action = BUILTIN_ACTIONS.get(builtin)
        # where every result counts, these give nothing back in cases an action's single result can't show:
        # rnd({}) and add() with no table, which the builtins themselves handle
        if action in (BuiltinAction.RANDOM, BuiltinAction.ADD) and whole_results:
            action = None
        target = Direct(id(callee)) if callee is not None else Builtin(builtin) if builtin is not None else Indirect(function)
        self.calls[id(e)] = Invocation(result, target, args)
        if action == BuiltinAction.RAW_GET:
            owner = self.pick(args, 0)
            key = self.pick(args, 1)
            self.emit(LoadIndex(result, owner, key, IndexMode.RAW))
        elif action == BuiltinAction.RANDOM:
            self.emit(Random(result, self.pick(args, 0)))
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
        return result

    def prepare(self, target):
        if isinstance(target, ast.Name):
            binding = self.res.binding(target)
            if isinstance(binding, EnvRef):
                return self.load(binding.env), self.constant(binding.name.encode())
            return binding
        return self.expr(target.obj), self.expr(target.key)

    def store(self, target, value):
        if isinstance(target, tuple):
            self.emit(StoreIndex(*target, value, IndexMode.LUA))
        else:
            self.emit(Store(target, value))

    def statements(self, body):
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
                        self.emit(Store(binding, self.pick(args, i), fresh=True))
                case ast.LocalFunction(_, _, function):
                    binding = LocalRef(self.res.declarations[id(stmt)][0])
                    self.regions[binding] = self.region
                    self.emit(Store(binding, self.constant(), fresh=True))
                    self.emit(Store(binding, self.expr(function)))
                case ast.Assign(_, targets, values):
                    prepared = [self.prepare(t) for t in targets]
                    args = self.arguments(values, every=False)
                    for i, target in enumerate(prepared):
                        self.store(target, self.pick(args, i))
                case ast.CompoundAssign(_, target, op, value):
                    prepared = self.prepare(target)
                    current = self.value()
                    if isinstance(prepared, tuple):
                        self.emit(LoadIndex(current, *prepared, IndexMode.LUA))
                    else:
                        self.emit(Load(current, prepared))
                    self.expressions[id(target)] = current
                    rhs = self.expr(value)
                    result = self.value()
                    self.emit(Compute(result, Operator(op), (current, rhs)))
                    self.store(prepared, result)
                case ast.CallStmt(_, call):
                    # only a plain call takes it, first thing, before its arguments could see it
                    self.discarded = isinstance(call, ast.Call)
                    self.expr(call)
                case ast.Return(_, values):
                    args = self.arguments(values)
                    source = values[0] if len(values) == 1 else None
                    while isinstance(source, ast.Paren):
                        source = source.expr
                    self.current.end = Return(args, id(source) if source is not None else None)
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
                    self.region += (id(stmt),)
                    self.breaks.append(end.index)
                    self.statements(nested)
                    value = self.expr(cond)
                    self.current.end = Branch(value, end.index, body_block.index)
                    self.breaks.pop()
                    self.region = region
                    self.current = end
                case ast.NumericFor(_, _, start, stop, step, nested):
                    values = self.expr(start), self.expr(stop), self.expr(step) if step else self.constant(65536)
                    state = self.value()
                    self.emit(NumericState(state, *values))
                    header, body_block, end = self.block(), self.block(), self.block()
                    self.jump(header)
                    self.current = header
                    value, valid = self.value(), self.value()
                    self.emit(NumericNext(state, value, valid))
                    self.current.end = Branch(valid, body_block.index, end.index)
                    self.current = body_block
                    binding = LocalRef(self.res.declarations[id(stmt)][0])
                    self.regions[binding] = self.region + (id(stmt),)
                    self.emit(Store(binding, value, fresh=True))
                    self.loop_body(stmt, nested, body_block, header, end)
                case ast.GenericFor(_, _, exprs, nested):
                    self.iterator(stmt, exprs, nested)
                case ast.Break():
                    self.current.end = Jump(self.breaks[-1])
                case ast.Goto():
                    self.has_goto = True
                    target = self.res.goto_targets[id(stmt)]
                    if id(target) not in self.labels:
                        self.labels[id(target)] = self.block().index
                    self.current.end = Jump(self.labels[id(target)])
                case ast.Label():
                    if id(stmt) not in self.labels:
                        self.labels[id(stmt)] = self.block().index
                    target = self.blocks[self.labels[id(stmt)]]
                    self.jump(target)
                    self.current = target

    def loop_body(self, stmt, nested, body, header, end):
        self.current = body
        region = self.region
        self.region += (id(stmt),)
        self.breaks.append(end.index)
        self.statements(nested)
        self.jump(header)
        self.breaks.pop()
        self.region = region
        self.current = end

    def iterator(self, stmt, exprs, nested):
        kind = None
        if len(exprs) == 1 and isinstance(exprs[0], ast.Call):
            function = exprs[0].func
            kind = ITERATORS.get(self.res.builtin_name(function, self.is_builtin))
        if kind is not None:
            args = self.arguments(exprs[0].args)
            table = self.pick(args, 0)
            state = self.value()
            self.emit(IteratorState(state, kind, table))
            function = None
            if kind == IteratorKind.ALL:
                control = self.constant()
            else:
                control = self.value()
                self.emit(IteratorControl(control, kind, state))
        else:
            args = self.arguments(exprs, every=False)
            function, state, control = (self.pick(args, i) for i in range(3))
        self.cells += 1
        cell = Cell(self.cells)
        self.regions[cell] = self.region
        self.emit(Store(cell, control, fresh=True))
        header, body, end = self.block(), self.block(), self.block()
        self.jump(header)
        self.current = header
        control = self.load(cell)
        result = self.value()
        if kind is not None:
            self.emit(IteratorNext(result, kind, state, control, kind == IteratorKind.ALL and self.may_equal, id(stmt)))
        else:
            first = exprs[0] if exprs else None
            name = self.res.builtin_name(first, self.is_builtin) if first is not None else None
            target = Builtin(name) if name in ('next', 'inext') else Indirect(function)
            self.emit(Call(result, target, Arguments((state, control)), self.source(stmt)))
        first = self.pick(Arguments((), result), 0)
        self.emit(Store(cell, first))
        self.current.end = Branch(first, body.index, end.index, Condition.NON_NIL)
        self.current = body
        for i, var in enumerate(self.res.declarations[id(stmt)]):
            binding = LocalRef(var)
            self.regions[binding] = self.region + (id(stmt),)
            value = self.value()
            self.emit(IterationPick(value, result, i))
            self.emit(Store(binding, value, fresh=True))
        self.loop_body(stmt, nested, body, header, end)

    def lower(self, body) -> Function:
        self.statements(body)
        reachable, pending = set(), [0]
        while pending:
            index = pending.pop()
            if index in reachable:
                continue
            reachable.add(index)
            pending.extend(successors(self.blocks[index].end))
        all_blocks = tuple(Block(b.index, tuple(b.operations), b.end or Return(Arguments(()))) for b in self.blocks)
        blocks = tuple(b for b in all_blocks if b.index in reachable)
        return Function(id(self.info), tuple(LocalRef(v) for v in self.info.params),
                        self.info.node is not None and self.info.node.is_vararg, blocks, self.regions, self.has_goto, self.expressions, self.calls,
                        tuple(b for b in all_blocks if b.index not in reachable))


def lower(res, functions, known_globals, is_builtin, may_equal=True,
          grown: Mapping[int, tuple[bytes, ...]] = MappingProxyType({})) -> dict[int, Function]:
    return {id(info): Lowerer(res, info, known_globals, is_builtin, may_equal, grown).lower(body) for info, body in functions}
