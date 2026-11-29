"""Finds locals that can only ever hold numbers, so they can live in raw fixed-point C variables.

A local is numeric when every assignment to it stores a provably numeric expression. The analysis starts by
assuming every candidate is numeric and drops those with a non-numeric assignment until nothing changes, so
self-referencing updates like `x = x + 1` stay numeric.
"""
from typing import Callable, Optional

from . import ast
from .resolve import GlobalRef, LocalRef, Resolution, Var, is_constant_glyph

# builtins (runtime or console) whose result is always a number, whatever their arguments
NUMERIC_BUILTINS = {
    "flr", "ceil", "abs", "sgn", "min", "max", "mid", "sqrt", "sin", "cos", "atan2",
    "band", "bor", "bxor", "bnot", "shl", "shr", "lshr", "rotl", "rotr",
    "peek", "peek2", "peek4", "mget", "pget", "sget", "time", "t", "dget", "count",
}
ARITHMETIC = {"+", "-", "*", "/", "%", "\\", "^"}
BITWISE = {"&", "|", "^^", "<<", ">>", ">>>", "<<>", ">><"}


class NumericLocals:
    def __init__(self, res: Resolution, is_builtin: Callable[[str], bool]):
        self.res = res
        self.is_builtin = is_builtin

    def analyze(self, body: ast.Block, for_vars: Callable[[ast.Stmt], list[Var]]) -> set[int]:
        """ids of the numeric locals declared directly in this function's body (not nested functions)."""
        self.for_vars = for_vars
        # var id -> the expressions assigned to it; None stands for nil or an unknown value
        self.sources: dict[int, list[Optional[ast.Expr]]] = {}
        self.vars: dict[int, Var] = {}
        self._block(body)
        numeric = {vid for vid, var in self.vars.items() if not var.boxed}
        while True:
            dropped = {vid for vid in numeric if not all(src is not None and self.is_num(src, numeric) for src in self.sources[vid])}
            if not dropped:
                return numeric
            numeric -= dropped

    def is_num(self, e: ast.Expr, numeric: set[int]) -> bool:
        match e:
            case ast.Number():
                return True
            case ast.Paren(_, inner):
                return self.is_num(inner, numeric)
            case ast.Name():
                binding = self.res.binding(e)
                if isinstance(binding, LocalRef):
                    return id(binding.var) in numeric
                if isinstance(binding, GlobalRef):
                    return is_constant_glyph(self.res, binding.name)
                return False
            case ast.UnOp(_, op, operand):
                if op == "-":
                    return self.is_num(operand, numeric)
                return op == "~"
            case ast.BinOp(_, op, left, right):
                if op in ARITHMETIC:
                    # with two numbers no metamethod can run, so the result is a number
                    return self.is_num(left, numeric) and self.is_num(right, numeric)
                # bitwise operators return a number or raise an error
                return op in BITWISE
            case ast.Call(_, func, _):
                if isinstance(func, ast.Name):
                    binding = self.res.binding(func)
                    return isinstance(binding, GlobalRef) and binding.name in NUMERIC_BUILTINS and self.is_builtin(binding.name)
                return False
        return False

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
