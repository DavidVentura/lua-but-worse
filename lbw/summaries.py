"""Function summaries: what a function's body says about it to the callers that call it directly.

For now, how many results it returns. A function returns exactly n when every way out of it does: each
`return` with n values, a trailing call or `...` counting as however many that gives, and running off the end
as 0. Calls between functions make it a fixed point over the call graph: a function starts with nothing known
and takes what its returns give, so recursion works out. Anything that can't be counted, such as calls through
values or builtins, makes it unknown.
"""
from typing import Callable, Optional, Sequence

from . import ast
from .builtin_facts import UNKNOWN, Builtin, fixed_results
from .resolve import FunctionInfo, GlobalRef, Resolution
from .results import CountState, ResultCount



def argument_count(args: Sequence[ast.Expr], result_count: Callable[[ast.Expr], int]) -> int:
    if not args:
        return 0
    last = args[-1]
    tail = result_count(last) if isinstance(last, (ast.Call, ast.MethodCall, ast.Vararg)) else 1
    count = ResultCount.from_legacy(tail).with_prefix(len(args) - 1).to_legacy()
    assert count is not None
    return count


def _returns(body: ast.Block) -> list[ast.Return]:
    """This function's own return statements; nested functions have theirs."""
    return [node for node in ast.own_nodes(body.stmts) if isinstance(node, ast.Return)]


def _falls_through(body: ast.Block) -> bool:
    # only a body ending in a return is sure not to run off its end; anything finer isn't needed yet
    return not body.stmts or not isinstance(body.stmts[-1], ast.Return)


def direct_callee(res: Resolution, call: ast.Expr, known_globals: dict[str, FunctionInfo]) -> Optional[FunctionInfo]:
    """The function a call always reaches, for calls the compiler makes directly."""
    if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Name):
        return None
    binding = res.binding(call.func)
    return known_globals.get(call.func.name) if isinstance(binding, GlobalRef) else None


def fixed_builtin_results(res: Resolution, call: ast.Expr, is_builtin: Callable[[str], bool],
                          facts: dict[str, Builtin]) -> int:
    name = res.builtin_name(call.func, is_builtin) if isinstance(call, ast.Call) else None
    return UNKNOWN if name is None else fixed_results(name, facts)


def result_counts(res: Resolution, functions: list[tuple[FunctionInfo, ast.Block]],
                  known_globals: dict[str, FunctionInfo], is_builtin: Callable[[str], bool], facts: dict[str, Builtin],
                  builtin_counts: Optional[dict[int, int]] = None) -> dict[int, int]:
    """id of each FunctionInfo -> the number of results it always returns, or UNKNOWN."""
    returns = {id(info): _returns(body) for info, body in functions}
    falls = {id(info): _falls_through(body) for info, body in functions}
    counts = {id(info): ResultCount(CountState.UNRESOLVED) for info, _ in functions}

    def count(r: ast.Return) -> ResultCount:
        if not r.values:
            return ResultCount(0)
        last = r.values[-1]
        if builtin_counts is not None and id(last) in builtin_counts:
            tail = ResultCount.from_legacy(builtin_counts[id(last)])
        elif isinstance(last, (ast.Vararg, ast.MethodCall)):
            tail = ResultCount(CountState.UNKNOWN)
        else:
            builtin_count = fixed_builtin_results(res, last, is_builtin, facts)
            if builtin_count != UNKNOWN:
                tail = ResultCount.from_legacy(builtin_count)
            elif isinstance(last, ast.Call):
                callee = direct_callee(res, last, known_globals)
                tail = counts[id(callee)] if callee is not None else ResultCount(CountState.UNKNOWN)
            else:
                tail = ResultCount(1)
        return tail.with_prefix(len(r.values) - 1)

    changed = True
    while changed:
        changed = False
        for info, _ in functions:
            c = ResultCount(0 if falls[id(info)] else CountState.UNRESOLVED)
            for r in returns[id(info)]:
                c = c.join(count(r))
            if c != counts[id(info)]:
                counts[id(info)] = c
                changed = True
    # a function that never gets as far as returning (it only recurses, or loops forever) has no count to rely on
    return {fid: UNKNOWN if c.value == CountState.UNRESOLVED else c.to_legacy() for fid, c in counts.items()}
