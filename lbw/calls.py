from dataclasses import dataclass
from typing import TYPE_CHECKING, Iterable, Mapping, Optional

from . import ir
from .lattice import TAB
from .valueflow import Fn, Iterator, Native, Table, ValueFlow

if TYPE_CHECKING:
    from .flow_facts import FunctionFacts

# what calls the cart's code: a call, or an operator that may run a metamethod
Invocation = ir.Call[ir.Stage] | ir.Compute[ir.Stage]


@dataclass(frozen=True)
class Callees:
    functions: frozenset[int] = frozenset()
    builtins: frozenset[str] = frozenset()
    unknown: bool = False


def passed(op: Invocation[ir.Stage]) -> Optional[ir.Arguments]:
    """What a call passes its callee, or an operator the metamethod it calls; None where that isn't values of the
    function's own (handler_arguments)."""
    if isinstance(op, ir.Compute):
        return op.handler_arguments()
    return op.arguments


def known_passed(op: Invocation[ir.Stage]) -> ir.Arguments:
    """What a call passes the callees resolve found for it."""
    arguments = passed(op)
    # resolve finds no callee for an operator whose metamethod isn't passed values of the function's own
    assert arguments is not None, "a call with callees passes them values of its function"
    return arguments


def resolve(function: int, call: Invocation[ir.Stage], flow: ValueFlow, facts: "FunctionFacts") -> Callees:
    match call:
        case ir.Compute(result, _, inputs):
            # a table whose site the types lost can have any handler, which the flow found for none
            if call.handler_arguments() is None or any(facts.get(value) & TAB and facts.shape(value).unknown
                                                      for value in inputs):
                return Callees(unknown=True)
            values = flow.operator(function, result)
        case ir.Call(_, ir.Direct(callee)):
            return Callees(functions=frozenset({callee}))
        case ir.Call(_, ir.Builtin(name)):
            return Callees(builtins=frozenset({name}))
        case ir.Call(_, ir.Indirect(value)):
            values = flow.value(function, value)
        case ir.Call(result, ir.Method()):
            values = flow.method(function, result)
        case _:
            raise AssertionError(call)
    return Callees(frozenset(v.function for v in values if isinstance(v, Fn)),
                   frozenset(v.name for v in values if isinstance(v, Native)),
                   not values or any(isinstance(v, (Table, Iterator)) for v in values))


@dataclass(frozen=True)
class Component:
    members: tuple[int, ...]
    # whether its members call each other or the one calls itself
    recursive: bool


def call_components(functions: Mapping[int, ir.Function[ir.Stage]], calling: Mapping[int, Iterable[int]]) -> list[Component]:
    """The strongly connected components of the call graph (Tarjan's), each after every one its functions call,
    their members in the order of the functions."""
    position = {function: index for index, function in enumerate(functions)}
    calls = {function: sorted(set(calling.get(function, ())) & functions.keys(), key=position.__getitem__)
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
