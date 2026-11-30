"""Type inference for a function's locals: the set of Lua types each one can hold.

A type is a set of the runtime's tags (nil, boolean, number, ...), as a bitmask; the empty set is "nothing
seen yet" and ANY is every tag. Booleans are split into true and false, so `c and x or y` knows the false
that `c and x` can give is replaced by y. Each local's type is the union of the types of everything assigned to it,
worked out to a fixed point starting from the empty set, so self-referencing updates like `x = x + 1` keep
the type the rest of their assignments give them. Locals that only ever hold numbers live in raw fixed-point
C variables.

Expressions whose type isn't known here are ANY: parameters, upvalues, globals, table fields and the results
of calls into Lua code.
"""
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Callable, Optional

from . import ast, ir
from .resolve import EnvRef, FunctionInfo, GlobalRef, LocalRef, Resolution
from .summaries import ZERO_RESULT_BUILTINS

if TYPE_CHECKING:
    from .effects import EffectSummaries

NIL, FALSE, TRUE, NUM, STR, TAB, FUN, THREAD = (1 << i for i in range(8))
BOOL = FALSE | TRUE
ANY = NIL | BOOL | NUM | STR | TAB | FUN | THREAD
NONE = 0
# what holds no reference: values of these types need no counting when copied or dropped
SCALAR = NIL | BOOL | NUM
FALSY = NIL | FALSE

# builtins (runtime or console) whose result is always a number, whatever their arguments
NUMERIC_BUILTINS = {
    "flr", "ceil", "abs", "sgn", "min", "max", "mid", "sqrt", "sin", "cos", "atan2",
    "band", "bor", "bxor", "bnot", "shl", "shr", "lshr", "rotl", "rotr",
    "peek", "peek2", "peek4", "mget", "pget", "sget", "time", "t", "dget", "count",
}
PURE_MATH_BUILTINS = {
    "flr", "ceil", "abs", "sgn", "min", "max", "mid", "sqrt", "sin", "cos", "atan2",
    "band", "bor", "bxor", "bnot", "shl", "shr", "lshr", "rotl", "rotr",
}
ARITHMETIC = {"+", "-", "*", "/", "%", "\\", "^"}
ARITHMETIC_METAMETHODS = ("__add", "__sub", "__mul", "__div", "__mod", "__pow", "__idiv", "__unm")
# what each operator can call, for telling whether code can run the cart's own code
OPERATOR_METAMETHODS = {
    "+": ("__add",), "-": ("__sub",), "*": ("__mul",), "/": ("__div",), "%": ("__mod",), "^": ("__pow",),
    "\\": ("__idiv",), "..": ("__concat",), "==": ("__eq",), "~=": ("__eq",), "!=": ("__eq",),
    "<": ("__lt",), ">": ("__lt",), "<=": ("__le",), ">=": ("__le",),
    "&": ("__band",), "|": ("__bor",), "^^": ("__bxor",), "<<": ("__shl",), ">>": ("__shr",),
    ">>>": ("__lshr",), "<<>": ("__rotl",), ">><": ("__rotr",),
}
UNARY_METAMETHODS = {"-": ("__unm",), "#": ("__len",), "~": ("__bnot",)}
METAMETHODS = {m for ms in OPERATOR_METAMETHODS.values() for m in ms} | {m for ms in UNARY_METAMETHODS.values() for m in ms} \
    | {"__newindex", "__pairs"}
BITWISE = {"&", "|", "^^", "<<", ">>", ">>>", "<<>", ">><"}
COMPARISON = {"==", "~=", "!=", "<", "<=", ">", ">="}


def only(t: int, tags: int) -> bool:
    """Whether a type can only hold these tags, and has been seen holding something."""
    return t != NONE and t & ~tags == 0


@dataclass
class TypeSummaries:
    """What calls to the cart's directly called functions pass and get back (infer_summaries)."""
    # id(FunctionInfo) -> each parameter's type, for functions that are only ever called directly
    params: dict[int, list[int]] = field(default_factory=dict)
    # id(FunctionInfo) -> the type of its first result
    results: dict[int, int] = field(default_factory=dict)
    # global name -> what it can hold, for the cart's own globals (not its functions); others are ANY
    globals: dict[str, int] = field(default_factory=dict)
    # field name -> what reading it can give, whatever the table; None when something could write any field
    # with anything, which makes every field ANY
    fields: Optional[dict[str, int]] = field(default_factory=dict)
    # what writes with a computed key that could be a string can put in any field
    any_field: int = NONE
    # the metamethods the cart can define; without them operators can't run its code
    metamethods: frozenset = frozenset()
    effects: Optional["EffectSummaries"] = None
    call_counts: dict[int, int] = field(default_factory=dict)

    def field_type(self, name: str) -> int:
        return ANY if self.fields is None else self.fields.get(name, NIL) | self.any_field

    def may_define(self, *names: str) -> bool:
        return self.fields is None or any(n in self.metamethods for n in names)


class TypeAnalysis:
    def __init__(self, res: Resolution, is_builtin: Callable[[str], bool],
                 summaries: TypeSummaries, known_globals: dict[str, FunctionInfo]):
        self.res = res
        self.is_builtin = is_builtin
        self.summaries = summaries
        self.known_globals = known_globals
        self.var_types: dict[int, int] = {}
        self.read_types: dict[int, int] = {}

    def analyze(self, function: ir.Function, param_types: Optional[list[int]] = None) -> "TypeAnalysis":
        from .typeflow import TypeFlow
        self.flow = TypeFlow(function, self.res, self.summaries, param_types).analyze()
        self.var_types = self.flow.var_types
        self.expression_types = {source: self.flow.get(value) for source, value in function.expressions.items()}
        self.read_types = {source: self.flow.get(value) for source, value in function.expressions.items()
                           if isinstance(self.flow.definitions.get(value), ir.Load)}
        return self

    def numeric_vars(self) -> set[int]:
        """ids of the locals that only ever hold numbers."""
        return {vid for vid, t in self.var_types.items() if t == NUM}

    def scalar_vars(self) -> set[int]:
        """ids of the other locals that never hold a reference: booleans, nil, and numbers mixed with those."""
        return {vid for vid, t in self.var_types.items() if only(t, SCALAR) and t != NUM}

    def is_scalar(self, e: ast.Expr) -> bool:
        return only(self.type_of(e), SCALAR)

    def is_num(self, e: ast.Expr) -> bool:
        return only(self.type_of(e), NUM)

    def operator_runs_code(self, e: ast.BinOp | ast.UnOp) -> bool:
        if isinstance(e, ast.BinOp):
            if e.op in ("and", "or") or e.op in BITWISE:
                return False
            operands = self.type_of(e.left) | self.type_of(e.right)
            names = OPERATOR_METAMETHODS[e.op]
        else:
            if e.op == "not" or e.op in ("~", "@", "%", "$"):
                return False
            operands = self.type_of(e.operand)
            names = UNARY_METAMETHODS[e.op]
        return not only(operands, SCALAR | STR) and self.summaries.may_define(*names)

    def preserves_values(self, e: ast.Expr) -> bool:
        match e:
            case ast.Nil() | ast.Bool() | ast.Number() | ast.String() | ast.Vararg() | ast.Function():
                return True
            case ast.Name():
                return not isinstance(self.res.binding(e), EnvRef) or self.summaries.fields is not None
            case ast.Paren(_, inner):
                return self.preserves_values(inner)
            case ast.Index(_, obj, key):
                return self.summaries.fields is not None and self.preserves_values(obj) and self.preserves_values(key)
            case ast.Call(_, func, args):
                if self.summaries.effects is not None:
                    effect = self.summaries.effects.call(e, self.res, self.known_globals, self.is_builtin, self.summaries)
                    return effect.preserves_values and self.preserves_values(func) \
                        and all(self.preserves_values(a) for a in args)
                return isinstance(func, ast.Name) and isinstance(self.res.binding(func), GlobalRef) \
                    and func.name in PURE_MATH_BUILTINS and self.is_builtin(func.name) \
                    and all(self.preserves_values(a) for a in args)
            case ast.BinOp(_, op, left, right):
                if not self.preserves_values(left) or not self.preserves_values(right):
                    return False
                if op in ("and", "or"):
                    return True
                return not self.operator_runs_code(e)
            case ast.UnOp(_, op, operand):
                if not self.preserves_values(operand):
                    return False
                if op == "not":
                    return True
                if op not in UNARY_METAMETHODS:
                    return False
                return not self.operator_runs_code(e)
        return False

    def type_of(self, e: ast.Expr) -> int:
        if isinstance(e, (ast.Nil, ast.Bool, ast.Number, ast.String)):
            from .typeflow import constant_type
            return constant_type(None if isinstance(e, ast.Nil) else e.bits if isinstance(e, ast.Number) else e.value)
        return self.expression_types[id(e)]


def _own_calls_and_returns(body: ast.Block) -> tuple[list[ast.Call | ast.MethodCall], list[ast.Return]]:
    """The calls and returns of this function's own body; nested functions have theirs."""
    calls: list[ast.Call | ast.MethodCall] = []
    returns: list[ast.Return] = []

    def walk(node):
        if isinstance(node, ast.Function):
            return
        if isinstance(node, (list, tuple)):
            for x in node:
                walk(x)
            return
        if isinstance(node, (ast.Call, ast.MethodCall)):
            calls.append(node)
        if isinstance(node, ast.Return):
            returns.append(node)
        if hasattr(node, "__dataclass_fields__"):
            for f in node.__dataclass_fields__:
                walk(getattr(node, f))

    walk(body.stmts)
    return calls, returns


# builtins that run the cart's own code before they return, through the functions they're given. menuitem
# only keeps its callback for the pause menu, which can't open before _init.
_CALLING_BUILTINS = {"foreach", "coresume", "load", "run", "sort"}


class _StartOrder:
    def __init__(self, functions: dict[int, ir.Function], summaries: TypeSummaries, tracked: set[str]):
        self.functions, self.summaries, self.tracked = functions, summaries, tracked
        self.read: set[str] = set()
        self.active: set[int] = set()
        self.local_reads = {}
        self.cache = {}
        self.written: set[str] = set()
        self.nonreturning: set[int] = set()

    def unknown(self, op):
        may = self.summaries.may_define
        if isinstance(op, ir.Call):
            if isinstance(op.target, ir.Indirect):
                return True
            if isinstance(op.target, (ir.Builtin, ir.NonRetaining)):
                return op.target.name in _CALLING_BUILTINS or op.target.name in ('count', 'del') and may('__eq')
        if isinstance(op, ir.Load) and isinstance(op.binding, GlobalRef) and op.binding.name == '_ENV':
            return True
        if isinstance(op, ir.LoadIndex):
            return op.mode == ir.IndexMode.LUA and self.summaries.fields is None
        if isinstance(op, ir.StoreIndex):
            return op.mode == ir.IndexMode.LUA and may('__newindex')
        if isinstance(op, ir.Compute):
            names = (OPERATOR_METAMETHODS if len(op.inputs) == 2 else UNARY_METAMETHODS).get(op.operator.value, ())
            return bool(names) and may(*names)
        if isinstance(op, ir.IteratorNext):
            return may('__pairs') or op.invokes_equality and may('__eq')
        return False

    def reads_of(self, fid):
        if fid not in self.local_reads:
            pending, seen, reads = [fid], set(), set()
            while pending:
                current = pending.pop()
                if current in seen:
                    continue
                seen.add(current)
                for block in self.functions[current].blocks:
                    for op in block.operations:
                        if self.unknown(op):
                            reads |= self.tracked
                        if isinstance(op, ir.Load) and isinstance(op.binding, GlobalRef):
                            reads.add(op.binding.name)
                        if isinstance(op, ir.Call) and isinstance(op.target, ir.Direct):
                            pending.append(op.target.function)
            self.local_reads[fid] = reads
        return self.local_reads[fid]

    def call(self, fid, initial):
        if fid in self.active:
            self.read |= self.reads_of(fid) - initial
            return initial
        key = fid, frozenset(initial)
        if key in self.cache:
            done, reads = self.cache[key]
            self.read |= reads
            return set(done)
        self.active.add(fid)
        before = set(self.read)
        edges, exits = {}, {}
        changed = True
        while changed:
            previous = dict(edges), dict(exits)
            for block in self.functions[fid].blocks:
                paths = [done for (pred, target), done in edges.items() if target == block.index]
                if block.index == 0:
                    paths.append(initial)
                if not paths:
                    continue
                done = set.intersection(*(set(p) for p in paths))
                for op in block.operations:
                    if self.unknown(op):
                        self.read |= self.tracked - done
                    if isinstance(op, ir.Load) and isinstance(op.binding, GlobalRef) and op.binding.name not in done:
                        self.read.add(op.binding.name)
                    if isinstance(op, ir.Store) and isinstance(op.binding, GlobalRef):
                        done.add(op.binding.name)
                        self.written.add(op.binding.name)
                    if isinstance(op, ir.Call) and isinstance(op.target, ir.Direct):
                        done = self.call(op.target.function, done)
                match block.end:
                    case ir.Jump(target):
                        edges[block.index, target] = done
                    case ir.Branch(_, yes, no):
                        edges[block.index, yes] = done
                        edges[block.index, no] = done
                    case ir.Return():
                        exits[block.index] = done
            changed = previous != (edges, exits)
        self.active.remove(fid)
        if not exits:
            self.nonreturning.add(fid)
        result = set.intersection(*(set(p) for p in exits.values())) if exits else set(initial)
        self.cache[key] = frozenset(result), self.read - before
        return result

    def initialized(self, main: int, init: Optional[int]):
        done = self.call(main, set())
        if main in self.nonreturning:
            return self.written - self.read
        if init is not None:
            done = self.call(init, done)
        return done - self.read


def escaping_functions(res: Resolution, chunk: ast.Block, known_globals: dict[str, FunctionInfo],
                       entry_points: tuple[str, ...], uses_env: bool) -> set[str]:
    """Known global functions that can be called other than directly: named anywhere but as a call's function,
    called by the engine, or reachable through the global _ENV."""
    if uses_env:
        return set(known_globals)
    escaping = {name for name in entry_points if name in known_globals}
    called: set[int] = set()

    def walk(node):
        if isinstance(node, (list, tuple)):
            for x in node:
                walk(x)
            return
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            called.add(id(node.func))
        # a known global's one assignment is its definition, not a use
        if isinstance(node, ast.Assign):
            called.update(id(t) for t in node.targets if isinstance(t, ast.Name))
        if isinstance(node, ast.Name) and node.name in known_globals and id(node) not in called \
                and isinstance(res.bindings.get(id(node)), GlobalRef):
            escaping.add(node.name)
        if hasattr(node, "__dataclass_fields__"):
            for f in node.__dataclass_fields__:
                walk(getattr(node, f))

    walk(chunk.stmts)
    return escaping


def argument_types(analysis: TypeAnalysis, call: ast.Call, nparams: int) -> list[int]:
    return analysis.flow.arguments(analysis.flow.function.calls[id(call)].arguments, nparams)


def infer_summaries(res: Resolution, functions: dict[int, ir.Function],
                    known_globals: dict[str, FunctionInfo], is_builtin: Callable[[str], bool],
                    escaping: set[str], call_counts: dict[int, int],
                    main: Optional[int] = None, uses_env: bool = False,
                    init: Optional[FunctionInfo] = None) -> TypeSummaries:
    """Each directly called function's result type and, for those only ever called directly, its parameters'
    types: what its calls pass. A fixed point over the whole cart, since what a function gets decides what it
    passes on and returns; everything starts as nothing seen and only grows."""
    direct_only = {id(info) for name, info in known_globals.items() if name not in escaping}
    infos = {id(info): info for info in known_globals.values()}
    # the cart's own globals: everything assigned that isn't one of its functions. Through the global _ENV any
    # name can be written with anything, so then none is tracked.
    operations = {fid: [op for block in function.blocks + function.unreachable for op in block.operations]
                  for fid, function in functions.items()}
    assigned = {fid: [op for op in ops if isinstance(op, ir.Store) and isinstance(op.binding, GlobalRef)]
                for fid, ops in operations.items()}
    tracked = set() if uses_env else {op.binding.name for found in assigned.values() for op in found} - set(known_globals)
    # through the global _ENV the cart could replace _init itself
    if uses_env:
        init = None
    current = TypeSummaries(
        params={fid: [NONE] * len(infos[fid].params) for fid in direct_only},
        results={fid: NONE for fid in infos},
        globals={name: NONE for name in tracked})
    # through the global _ENV a missing field can come from any global, which aren't tracked as fields
    if uses_env:
        current.fields = None
    while True:
        current.call_counts = call_counts
        params = {fid: list(types) for fid, types in current.params.items()}
        results = dict(current.results)
        globals_ = dict(current.globals)
        # until it's first assigned, a global reads as nil. What can run cart code depends on what the summaries
        # know so far, so this only shrinks as they grow.
        start = _StartOrder(functions, current, tracked).initialized(main, id(init) if init is not None else None) \
            if main is not None else set()
        for name in globals_:
            if name not in start:
                globals_[name] |= NIL
        fields = None if current.fields is None else dict(current.fields)
        any_field = current.any_field
        for fid, function in functions.items():
            analysis = TypeAnalysis(res, is_builtin, current, known_globals).analyze(function, current.params.get(fid))
            flow = analysis.flow
            for op in assigned[fid]:
                if op.binding.name in globals_:
                    globals_[op.binding.name] |= flow.get(op.value)
            if fields is not None:
                for op in operations[fid]:
                    if not isinstance(op, ir.StoreIndex):
                        continue
                    key = flow.constants.get(op.key)
                    if isinstance(key, bytes):
                        name = key.decode('latin1')
                        fields[name] = fields.get(name, NIL) | flow.get(op.value)
                    elif flow.get(op.key) & STR and not flow.copies_fields(op.key, op.value):
                        any_field |= flow.get(op.value)
                for call in function.calls.values():
                    if isinstance(call.target, (ir.Builtin, ir.NonRetaining)) and call.target.name == 'pack':
                        fields['n'] = fields.get('n', NIL) | NUM
            for call in function.calls.values():
                if not isinstance(call.target, ir.Direct) or call.target.function not in params:
                    continue
                for i, t in enumerate(flow.arguments(call.arguments, len(params[call.target.function]))):
                    params[call.target.function][i] |= t
            if fid in results:
                for block in function.blocks:
                    if isinstance(block.end, ir.Return):
                        args = block.end.values
                        first = args.prefix[0] if args.prefix else args.tail
                        results[fid] |= NIL if first is None else flow.get(first)
        # an __index function can answer for any missing field with anything
        if fields is not None and (fields.get("__index", NIL) | any_field) & FUN:
            fields = None
        # the metamethods named anywhere; a computed write that could store a function might define any
        metamethods = frozenset() if fields is None else \
            frozenset(n for n in fields if n in METAMETHODS) | (frozenset(METAMETHODS) if any_field & (FUN | TAB) else frozenset())
        if params == current.params and results == current.results and globals_ == current.globals \
                and fields == current.fields and any_field == current.any_field and metamethods == current.metamethods:
            break
        current = TypeSummaries(params, results, globals_, fields, any_field, metamethods)
    # nothing seen means never called or never returning: nothing to rely on
    return TypeSummaries(
        params={fid: [t or ANY for t in types] for fid, types in current.params.items()},
        results={fid: t or ANY for fid, t in current.results.items()},
        globals={name: t or ANY for name, t in current.globals.items()},
        fields=current.fields, any_field=current.any_field, metamethods=current.metamethods, call_counts=call_counts)
