"""Function summaries: what a function's body says about it to the callers that call it directly.

For now, how many results it returns. A function returns exactly n when every way out of it does: each
`return` with n values, a trailing call or `...` counting as however many that gives, and running off the end
as 0. Calls between functions make it a fixed point over the call graph: a function starts with nothing known
and takes what its returns give, so recursion works out. Anything that can't be counted, such as calls through
values or builtins, makes it unknown.
"""
from typing import Callable, Optional, Sequence

from . import ast
from .resolve import FunctionInfo, GlobalRef, Resolution

UNKNOWN = -1

# builtins (runtime or console) that always return exactly one value; peek, ord and the iterators can return
# several, console functions like sfx return none, and rnd, tonum, del, deli, add (with no table) and sub (of
# something that is neither a string nor a number) return nothing in some cases
SINGLE_RESULT_BUILTINS = {
    "flr", "ceil", "abs", "sgn", "min", "max", "mid", "sqrt", "sin", "cos", "atan2",
    "band", "bor", "bxor", "bnot", "shl", "shr", "lshr", "rotl", "rotr",
    "tostr", "tostring", "type", "chr", "split", "count", "all", "pack",
    "setmetatable", "getmetatable", "rawget", "rawset", "rawequal", "rawlen", "cocreate", "costatus",
    "btn", "btnp", "mget", "pget", "sget", "fget", "stat", "time", "t", "dget", "cartdata",
}


ZERO_RESULT_BUILTINS = frozenset({"sfx", "spr", "pal"})


def argument_count(args: Sequence[ast.Expr], result_count: Callable[[ast.Expr], int]) -> int:
    if not args:
        return 0
    last = args[-1]
    tail = result_count(last) if isinstance(last, (ast.Call, ast.MethodCall, ast.Vararg)) else 1
    return UNKNOWN if tail == UNKNOWN else len(args) - 1 + tail


def _join(a: Optional[int], b: Optional[int]) -> Optional[int]:
    if a is None:
        return b
    if b is None or a == b:
        return a
    return UNKNOWN


def _returns(body: ast.Block) -> list[ast.Return]:
    """This function's own return statements; nested functions have theirs."""
    found: list[ast.Return] = []

    def walk(node):
        if isinstance(node, ast.Function):
            return
        if isinstance(node, (list, tuple)):
            for x in node:
                walk(x)
            return
        if isinstance(node, ast.Return):
            found.append(node)
        if hasattr(node, "__dataclass_fields__"):
            for f in node.__dataclass_fields__:
                walk(getattr(node, f))

    walk(body.stmts)
    return found


def _falls_through(body: ast.Block) -> bool:
    # only a body ending in a return is sure not to run off its end; anything finer isn't needed yet
    return not body.stmts or not isinstance(body.stmts[-1], ast.Return)


def direct_callee(res: Resolution, call: ast.Expr, known_globals: dict[str, FunctionInfo]) -> Optional[FunctionInfo]:
    """The function a call always reaches, for calls the compiler makes directly."""
    if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Name):
        return None
    binding = res.binding(call.func)
    return known_globals.get(call.func.name) if isinstance(binding, GlobalRef) else None


def single_result_builtin(res: Resolution, call: ast.Expr, is_builtin: Callable[[str], bool]) -> bool:
    """Whether a call reaches one of SINGLE_RESULT_BUILTINS."""
    return isinstance(call, ast.Call) and isinstance(call.func, ast.Name) \
        and isinstance(res.binding(call.func), GlobalRef) \
        and call.func.name in SINGLE_RESULT_BUILTINS and is_builtin(call.func.name)



def fixed_builtin_results(res: Resolution, call: ast.Expr, is_builtin: Callable[[str], bool]) -> int:
    if isinstance(call, ast.Call) and isinstance(call.func, ast.Name) \
            and isinstance(res.binding(call.func), GlobalRef) and is_builtin(call.func.name) \
            and call.func.name in ZERO_RESULT_BUILTINS:
        return 0
    return 1 if single_result_builtin(res, call, is_builtin) else UNKNOWN


def result_counts(res: Resolution, functions: list[tuple[FunctionInfo, ast.Block]],
                  known_globals: dict[str, FunctionInfo], is_builtin: Callable[[str], bool],
                  builtin_counts: Optional[dict[int, int]] = None) -> dict[int, int]:
    """id of each FunctionInfo -> the number of results it always returns, or UNKNOWN."""
    returns = {id(info): _returns(body) for info, body in functions}
    falls = {id(info): _falls_through(body) for info, body in functions}
    counts: dict[int, Optional[int]] = {id(info): None for info, _ in functions}

    def count(r: ast.Return) -> Optional[int]:
        if not r.values:
            return 0
        last = r.values[-1]
        if builtin_counts is not None and id(last) in builtin_counts:
            return len(r.values) - 1 + builtin_counts[id(last)]
        if isinstance(last, (ast.Vararg, ast.MethodCall)):
            return UNKNOWN
        builtin_count = fixed_builtin_results(res, last, is_builtin)
        if builtin_count != UNKNOWN:
            return len(r.values) - 1 + builtin_count
        if isinstance(last, ast.Call):
            callee = direct_callee(res, last, known_globals)
            if callee is None:
                return UNKNOWN
            inner = counts[id(callee)]
            if inner is None or inner == UNKNOWN:
                return inner
            return len(r.values) - 1 + inner
        return len(r.values)

    changed = True
    while changed:
        changed = False
        for info, _ in functions:
            c = 0 if falls[id(info)] else None
            for r in returns[id(info)]:
                c = _join(c, count(r))
            if c != counts[id(info)]:
                counts[id(info)] = c
                changed = True
    # a function that never gets as far as returning (it only recurses, or loops forever) has no count to rely on
    return {fid: UNKNOWN if c is None else c for fid, c in counts.items()}
