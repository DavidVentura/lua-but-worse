"""Finds the functions that may yield, which are compiled to resume where they suspended.

A function may yield when its own body calls `yield`, or calls a known global function that may yield. A
function handed straight to `cocreate` is resumable too, since it is a coroutine body: its calls through
values the compiler can't resolve can then suspend. Those calls aren't followed otherwise, and a yield that
reaches its coroutine through a function compiled without that support is a runtime error.
"""
from typing import Callable

from . import ast
from .resolve import FunctionInfo, GlobalRef, Resolution


def _calls(body: ast.Block) -> list[ast.Call]:
    """Calls made by this function's own body; nested functions make theirs."""
    found: list[ast.Call] = []

    def walk(node):
        if isinstance(node, ast.Function):
            return
        if isinstance(node, (list, tuple)):
            for x in node:
                walk(x)
            return
        if isinstance(node, ast.Call):
            found.append(node)
        if hasattr(node, "__dataclass_fields__"):
            for f in node.__dataclass_fields__:
                walk(getattr(node, f))

    walk(body.stmts)
    return found


def resumable_functions(res: Resolution, functions: list[tuple[FunctionInfo, ast.Block]],
                        known_globals: dict[str, FunctionInfo], is_builtin: Callable[[str], bool]) -> set[int]:
    """ids of the FunctionInfos that may yield, given every function with its body."""
    yields: set[int] = set()
    callees: dict[int, list[FunctionInfo]] = {}
    for info, body in functions:
        callees[id(info)] = []
        for call in _calls(body):
            if not isinstance(call.func, ast.Name):
                continue
            binding = res.binding(call.func)
            if not isinstance(binding, GlobalRef):
                continue
            if binding.name == "yield" and is_builtin("yield"):
                yields.add(id(info))
            elif binding.name == "cocreate" and is_builtin("cocreate") and call.args:
                body_fn = call.args[0]
                if isinstance(body_fn, ast.Function):
                    yields.add(id(res.function(body_fn)))
                elif isinstance(body_fn, ast.Name) and isinstance(res.binding(body_fn), GlobalRef) \
                        and body_fn.name in known_globals:
                    yields.add(id(known_globals[body_fn.name]))
            elif binding.name in known_globals:
                callees[id(info)].append(known_globals[binding.name])
    changed = True
    while changed:
        changed = False
        for info, _ in functions:
            if id(info) in yields:
                continue
            if any(id(callee) in yields for callee in callees.get(id(info), [])):
                yields.add(id(info))
                changed = True
    return yields
