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
from typing import Callable, Optional

from . import ast
from .resolve import FunctionInfo, GlobalRef, LocalRef, Resolution, Var, is_constant_glyph
from .summaries import direct_callee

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
ARITHMETIC = {"+", "-", "*", "/", "%", "\\", "^"}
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


@dataclass(frozen=True)
class _Known:
    """A source whose type is known without an expression: a parameter's, from its callers."""
    type: int


class TypeAnalysis:
    def __init__(self, res: Resolution, is_builtin: Callable[[str], bool],
                 summaries: Optional[TypeSummaries] = None, known_globals: Optional[dict[str, FunctionInfo]] = None):
        self.res = res
        self.is_builtin = is_builtin
        self.summaries = summaries or TypeSummaries()
        self.known_globals = known_globals or {}
        self.var_types: dict[int, int] = {}

    def analyze(self, body: ast.Block, for_vars: Callable[[ast.Stmt], list[Var]],
                params: list[Var] = (), param_types: Optional[list[int]] = None) -> "TypeAnalysis":
        """Types for the function's parameters and the locals declared directly in its body (not nested
        functions). Without param_types, a parameter is whatever a caller could pass."""
        self.for_vars = for_vars
        # var id -> the expressions assigned to it; None stands for nil or an unknown value
        self.sources: dict[int, list[Optional[ast.Expr]]] = {}
        self.vars: dict[int, Var] = {}
        for i, p in enumerate(params):
            self._note(p, _Known(param_types[i]) if param_types is not None else None)
        self._block(body)
        # captured locals that are reassigned live in shared boxes, which nested functions can write
        self.var_types = {vid: (ANY if var.boxed else NONE) for vid, var in self.vars.items()}
        changed = True
        while changed:
            changed = False
            for vid, var in self.vars.items():
                if var.boxed:
                    continue
                t = NONE
                for src in self.sources[vid]:
                    t |= ANY if src is None else src.type if isinstance(src, _Known) else self.type_of(src)
                if t != self.var_types[vid]:
                    self.var_types[vid] = t
                    changed = True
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

    def type_of(self, e: ast.Expr) -> int:
        match e:
            case ast.Number():
                return NUM
            case ast.Nil():
                return NIL
            case ast.Bool(_, value):
                return TRUE if value else FALSE
            case ast.String():
                return STR
            case ast.Table():
                return TAB
            case ast.Function():
                return FUN
            case ast.Paren(_, inner):
                return self.type_of(inner)
            case ast.Name():
                binding = self.res.binding(e)
                if isinstance(binding, LocalRef):
                    return self.var_types.get(id(binding.var), ANY)
                if isinstance(binding, GlobalRef) and is_constant_glyph(self.res, binding.name):
                    return NUM
                return ANY
            case ast.UnOp(_, op, operand):
                if op == "-":
                    # a number negates to a number; anything else could have __unm
                    return NUM if self.type_of(operand) & ~NUM == 0 else ANY
                if op == "~":
                    return NUM
                if op == "not":
                    return BOOL
                return ANY
            case ast.BinOp(_, op, left, right):
                if op in ARITHMETIC:
                    # with two numbers no metamethod can run, so the result is a number
                    lt, rt = self.type_of(left), self.type_of(right)
                    return NUM if lt & ~NUM == 0 and rt & ~NUM == 0 else ANY
                # bitwise operators return a number or raise an error
                if op in BITWISE:
                    return NUM
                if op in COMPARISON:
                    return BOOL
                # `and` gives its left side when that's falsy, `or` when it's truthy, and otherwise its right
                if op == "and":
                    return (self.type_of(left) & FALSY) | self.type_of(right)
                if op == "or":
                    return (self.type_of(left) & ~FALSY) | self.type_of(right)
                return ANY
            case ast.Call(_, func, _):
                if isinstance(func, ast.Name):
                    binding = self.res.binding(func)
                    if isinstance(binding, GlobalRef) and binding.name in NUMERIC_BUILTINS and self.is_builtin(binding.name):
                        return NUM
                callee = direct_callee(self.res, e, self.known_globals)
                if callee is not None and id(callee) in self.summaries.results:
                    return self.summaries.results[id(callee)]
                return ANY
        return ANY

    # ---- collecting assignments ----

    def _note(self, var: Var, source: Optional[ast.Expr]):
        self.vars[id(var)] = var
        self.sources.setdefault(id(var), []).append(source)

    def _block(self, block: ast.Block):
        for s in block.stmts:
            self._stmt(s)

    def _stmt(self, s: ast.Stmt):
        match s:
            case ast.Local(_, _, values):
                for i, var in enumerate(self.res.declarations[id(s)]):
                    self._note(var, self._source(values, i, len(self.res.declarations[id(s)])))
            case ast.LocalFunction():
                (var,) = self.res.declarations[id(s)]
                self._note(var, None)
            case ast.Assign(_, targets, values):
                for i, t in enumerate(targets):
                    if isinstance(t, ast.Name):
                        binding = self.res.binding(t)
                        if isinstance(binding, LocalRef):
                            self._note(binding.var, self._source(values, i, len(targets)))
            case ast.CompoundAssign(_, target, op, value):
                if isinstance(target, ast.Name):
                    binding = self.res.binding(target)
                    if isinstance(binding, LocalRef):
                        self._note(binding.var, ast.BinOp(s.line, op, target, value))
            case ast.Do(_, body) | ast.While(_, _, body):
                self._block(body)
            case ast.Repeat(_, body, _):
                self._block(body)
            case ast.If(_, clauses, orelse):
                for _, body in clauses:
                    self._block(body)
                if orelse is not None:
                    self._block(orelse)
            case ast.NumericFor(_, _, _, _, _, body):
                (var,) = self.for_vars(s)
                self._note(var, ast.Number(s.line, 0))
                self._block(body)
            case ast.GenericFor(_, _, _, body):
                for var in self.for_vars(s):
                    self._note(var, None)
                self._block(body)

    @staticmethod
    def _source(values, i: int, ntargets: int) -> Optional[ast.Expr]:
        # past the listed values a target gets nil or a trailing call's extra results, unknown either way
        if i >= len(values):
            return None
        # a trailing call that fills several targets is spread over them, and its first result may be nil too
        # (peek4(a, 0) returns nothing), so it isn't the single number its builtin's type says
        spread = i == len(values) - 1 and ntargets > len(values)
        if spread and isinstance(values[i], (ast.Call, ast.MethodCall, ast.Vararg)):
            return None
        return values[i]


def _own_calls_and_returns(body: ast.Block) -> tuple[list[ast.Call], list[ast.Return]]:
    """The calls and returns of this function's own body; nested functions have theirs."""
    calls: list[ast.Call] = []
    returns: list[ast.Return] = []

    def walk(node):
        if isinstance(node, ast.Function):
            return
        if isinstance(node, (list, tuple)):
            for x in node:
                walk(x)
            return
        if isinstance(node, ast.Call):
            calls.append(node)
        if isinstance(node, ast.Return):
            returns.append(node)
        if hasattr(node, "__dataclass_fields__"):
            for f in node.__dataclass_fields__:
                walk(getattr(node, f))

    walk(body.stmts)
    return calls, returns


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


def argument_types(analysis: "TypeAnalysis", call: ast.Call, nparams: int,
                   result_count: Callable[[ast.Expr], int]) -> list[int]:
    """The type each of nparams parameters gets from this call. A trailing call whose results are counted
    gives its first result's type and then its other results', which aren't known; past them, or past a short
    argument list, a parameter gets nil. An uncounted trailing call or `...` could put anything there."""
    args = call.args
    spread = bool(args) and isinstance(args[-1], (ast.Call, ast.MethodCall, ast.Vararg))
    fixed = len(args) - 1 if spread else len(args)
    count = result_count(args[-1]) if spread else 0
    types = []
    for i in range(nparams):
        if i < fixed:
            types.append(analysis.type_of(args[i]))
        elif spread and count < 0:
            types.append(ANY)
        elif i < fixed + count:
            types.append(analysis.type_of(args[-1]) if i == fixed else ANY)
        else:
            types.append(NIL)
    return types


def infer_summaries(res: Resolution, functions: list[tuple[FunctionInfo, ast.Block]],
                    known_globals: dict[str, FunctionInfo], is_builtin: Callable[[str], bool],
                    escaping: set[str], result_count: Callable[[ast.Expr], int]) -> TypeSummaries:
    """Each directly called function's result type and, for those only ever called directly, its parameters'
    types: what its calls pass. A fixed point over the whole cart, since what a function gets decides what it
    passes on and returns; everything starts as nothing seen and only grows."""
    direct_only = {id(info) for name, info in known_globals.items() if name not in escaping}
    infos = {id(info): info for info in known_globals.values()}
    current = TypeSummaries(
        params={fid: [NONE] * len(infos[fid].params) for fid in direct_only},
        results={fid: NONE for fid in infos})
    for_vars = lambda stmt: res.declarations[id(stmt)]
    parts = [(info, body, *_own_calls_and_returns(body)) for info, body in functions]
    while True:
        params = {fid: list(types) for fid, types in current.params.items()}
        results = dict(current.results)
        for info, body, calls, returns in parts:
            analysis = TypeAnalysis(res, is_builtin, current, known_globals).analyze(
                body, for_vars, info.params, current.params.get(id(info)))
            for call in calls:
                callee = direct_callee(res, call, known_globals)
                if callee is None or id(callee) not in params:
                    continue
                for i, t in enumerate(argument_types(analysis, call, len(callee.params), result_count)):
                    params[id(callee)][i] |= t
            if id(info) in results:
                for r in returns:
                    results[id(info)] |= analysis.type_of(r.values[0]) if r.values else NIL
                body_falls = not body.stmts or not isinstance(body.stmts[-1], ast.Return)
                if body_falls:
                    results[id(info)] |= NIL
        if params == current.params and results == current.results:
            break
        current = TypeSummaries(params, results)
    # nothing seen means never called or never returning: nothing to rely on
    return TypeSummaries(
        params={fid: [t or ANY for t in types] for fid, types in current.params.items()},
        results={fid: t or ANY for fid, t in current.results.items()})
