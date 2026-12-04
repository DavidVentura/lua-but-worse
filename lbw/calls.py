from dataclasses import dataclass

from . import ir
from .valueflow import Fn, Iterator, Native, Table, ValueFlow


@dataclass(frozen=True)
class Callees:
    functions: frozenset[int] = frozenset()
    builtins: frozenset[str] = frozenset()
    unknown: bool = False
    lookup: bool = False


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
                   not values or any(isinstance(v, (Table, Iterator)) for v in values),
                   isinstance(call.target, ir.Method))
