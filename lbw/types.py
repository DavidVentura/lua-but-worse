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
from typing import Callable, Optional

from . import ast
from .resolve import GlobalRef, LocalRef, Resolution, Var, is_constant_glyph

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


class TypeAnalysis:
    def __init__(self, res: Resolution, is_builtin: Callable[[str], bool]):
        self.res = res
        self.is_builtin = is_builtin
        self.var_types: dict[int, int] = {}

    def analyze(self, body: ast.Block, for_vars: Callable[[ast.Stmt], list[Var]],
                params: list[Var] = ()) -> "TypeAnalysis":
        """Types for the function's parameters and the locals declared directly in its body (not nested
        functions)."""
        self.for_vars = for_vars
        # var id -> the expressions assigned to it; None stands for nil or an unknown value
        self.sources: dict[int, list[Optional[ast.Expr]]] = {}
        self.vars: dict[int, Var] = {}
        # a parameter starts as whatever the caller passed
        for p in params:
            self._note(p, None)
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
                    t |= ANY if src is None else self.type_of(src)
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
