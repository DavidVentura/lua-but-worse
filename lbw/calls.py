from dataclasses import dataclass
from typing import Iterable

from . import ir
from .valueflow import Fn, Iterator, Native, Table, ValueFlow


@dataclass(frozen=True)
class Callees:
    functions: frozenset[int] = frozenset()
    builtins: frozenset[str] = frozenset()
    unknown: bool = False


def resolve(function: int, call: ir.Call, flow: ValueFlow) -> Callees:
    match call.target:
        case ir.Direct(callee):
            return Callees(functions=frozenset({callee}))
        case ir.Builtin(name):
            return Callees(builtins=frozenset({name}))
        case ir.Indirect(value):
            values = flow.value(function, value)
        case ir.Method():
            values = flow.method(function, call.result)
        case _:
            raise AssertionError(call.target)
    return Callees(frozenset(v.function for v in values if isinstance(v, Fn)),
                   frozenset(v.name for v in values if isinstance(v, Native)),
                   not values or any(isinstance(v, (Table, Iterator)) for v in values))


@dataclass(frozen=True)
class Component:
    members: tuple[int, ...]
    # whether its members call each other or the one calls itself
    recursive: bool


def call_components(functions: dict[int, ir.Function], calls: dict[int, Iterable[int]]) -> list[Component]:
    """The strongly connected components of the call graph (Tarjan's), each after every one its functions call,
    their members in the order of the functions."""
    position = {function: index for index, function in enumerate(functions)}
    calls = {function: sorted(set(calls.get(function, ())) & functions.keys(), key=position.__getitem__)
             for function in functions}
    order: dict[int, int] = {}
    low: dict[int, int] = {}
    stack: list[int] = []
    on_stack: set[int] = set()
    found: list[Component] = []
    for root in functions:
        if root in order:
            continue
        order[root] = low[root] = len(order)
        stack.append(root)
        on_stack.add(root)
        work = [(root, iter(calls[root]))]
        while work:
            function, pending = work[-1]
            descended = False
            for callee in pending:
                if callee not in order:
                    order[callee] = low[callee] = len(order)
                    stack.append(callee)
                    on_stack.add(callee)
                    work.append((callee, iter(calls[callee])))
                    descended = True
                    break
                if callee in on_stack:
                    low[function] = min(low[function], order[callee])
            if descended:
                continue
            work.pop()
            if work:
                caller = work[-1][0]
                low[caller] = min(low[caller], low[function])
            if low[function] != order[function]:
                continue
            component = []
            while True:
                member = stack.pop()
                on_stack.discard(member)
                component.append(member)
                if member == function:
                    break
            members = tuple(sorted(component, key=position.__getitem__))
            found.append(Component(members, len(members) > 1 or function in calls[function]))
    return found
