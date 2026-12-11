"""Syntax tree of the PICO-8 dialect. Sugar is resolved by the parser: `function a.b:m()` becomes an
assignment of a function with a `self` parameter, compound assignment keeps its operator, `?` becomes print.
"""
from dataclasses import dataclass, field
from typing import Callable, Iterator, Optional, Union

from .evaluate import LuaSizes


@dataclass(frozen=True)
class Node:
    line: int


# ---- expressions ----

@dataclass(frozen=True)
class Nil(Node):
    pass


@dataclass(frozen=True)
class Bool(Node):
    value: bool


@dataclass(frozen=True)
class Number(Node):
    # 16.16 fixed point, as a signed 32-bit integer
    bits: int


@dataclass(frozen=True)
class String(Node):
    value: bytes


@dataclass(frozen=True)
class Vararg(Node):
    pass


@dataclass(frozen=True)
class Name(Node):
    name: str


@dataclass(frozen=True)
class Index(Node):
    obj: "Expr"
    key: "Expr"


@dataclass(frozen=True)
class Call(Node):
    func: "Expr"
    args: tuple["Expr", ...]


@dataclass(frozen=True)
class MethodCall(Node):
    obj: "Expr"
    method: str
    args: tuple["Expr", ...]


@dataclass(frozen=True)
class Function(Node):
    params: tuple[str, ...]
    is_vararg: bool
    body: "Block"
    # for diagnostics and C symbol names; anonymous functions have none
    name: Optional[str]


@dataclass(frozen=True)
class TableField:
    # None for positional fields
    key: Optional["Expr"]
    value: "Expr"


@dataclass(frozen=True)
class Table(Node):
    fields: tuple[TableField, ...]
    # the sizes Lua gives its parts where they aren't a constructor's own: a table a folded call gave, built again
    # by a folding cart
    sizes: Optional[LuaSizes] = None


@dataclass(frozen=True)
class BinOp(Node):
    op: str
    left: "Expr"
    right: "Expr"


@dataclass(frozen=True)
class UnOp(Node):
    op: str
    operand: "Expr"


@dataclass(frozen=True)
class Paren(Node):
    # parentheses truncate a multi-valued call or vararg to its first value
    expr: "Expr"


Expr = Union[Nil, Bool, Number, String, Vararg, Name, Index, Call, MethodCall, Function, Table, BinOp, UnOp, Paren]


Target = Union[Name, Index]


# ---- statements ----

@dataclass(frozen=True)
class Local(Node):
    names: tuple[str, ...]
    values: tuple[Expr, ...]


@dataclass(frozen=True)
class LocalFunction(Node):
    # unlike `local f = function`, the function can refer to itself
    name: str
    func: Function


@dataclass(frozen=True)
class Assign(Node):
    targets: tuple["Target", ...]
    values: tuple[Expr, ...]


@dataclass(frozen=True)
class CompoundAssign(Node):
    target: "Target"
    op: str                     # the binary operator, e.g. "+" for +=
    value: Expr


@dataclass(frozen=True)
class CallStmt(Node):
    call: Union[Call, MethodCall]


@dataclass(frozen=True)
class Do(Node):
    body: "Block"


@dataclass(frozen=True)
class While(Node):
    cond: Expr
    body: "Block"


@dataclass(frozen=True)
class Repeat(Node):
    # the condition is in the body's scope
    body: "Block"
    cond: Expr


@dataclass(frozen=True)
class If(Node):
    clauses: tuple[tuple[Expr, "Block"], ...]
    orelse: Optional["Block"]


@dataclass(frozen=True)
class NumericFor(Node):
    var: str
    start: Expr
    stop: Expr
    step: Optional[Expr]
    body: "Block"


@dataclass(frozen=True)
class GenericFor(Node):
    names: tuple[str, ...]
    exprs: tuple[Expr, ...]
    body: "Block"


@dataclass(frozen=True)
class Return(Node):
    values: tuple[Expr, ...]


@dataclass(frozen=True)
class Break(Node):
    pass


@dataclass(frozen=True)
class Goto(Node):
    label: str


@dataclass(frozen=True)
class Label(Node):
    name: str


Stmt = Union[Local, LocalFunction, Assign, CompoundAssign, CallStmt, Do, While, Repeat, If, NumericFor, GenericFor,
             Return, Break, Goto, Label]


@dataclass(frozen=True)
class Block:
    stmts: tuple[Stmt, ...]


Syntax = Union[Node, Block, TableField]


def _walk(node: object, enters: Callable[[Syntax], bool]) -> Iterator[Syntax]:
    if isinstance(node, (list, tuple)):
        for item in node:
            yield from _walk(item, enters)
        return
    if not isinstance(node, (Node, Block, TableField)):
        return
    yield node
    if not enters(node):
        return
    for name in node.__dataclass_fields__:
        yield from _walk(getattr(node, name), enters)


def nodes(root: Union[Syntax, tuple[Stmt, ...]]) -> Iterator[Syntax]:
    return _walk(root, lambda node: True)


def own_nodes(root: Union[Syntax, tuple[Stmt, ...]]) -> Iterator[Syntax]:
    """The nodes of a function's own body: a nested function is yielded, but its body has its own."""
    return _walk(root, lambda node: not isinstance(node, Function))


def _children(x: object, found: list[Syntax]) -> None:
    if isinstance(x, (list, tuple)):
        for item in x:
            _children(item, found)
    elif isinstance(x, (Node, Block, TableField)):
        found.append(x)


class SyntaxIndex:
    """A chunk's nodes in the order `nodes` walks them, found once for every pass that walks the chunk or a part of
    it: the nodes within a node are those from its place up to where its walk ends, and each node's parent is the
    node it is directly within."""

    def __init__(self, root: Block):
        self.order: list[Syntax] = []
        self.ends: list[int] = []
        self.places: dict[int, int] = {}
        self.parents: dict[int, Syntax] = {}
        # a node's place stands for its end, reached once everything within it is placed
        pending: list[tuple[Syntax, Optional[Syntax]] | int] = [(root, None)]
        while pending:
            item = pending.pop()
            if isinstance(item, int):
                self.ends[item] = len(self.order)
                continue
            node, parent = item
            place = len(self.order)
            self.order.append(node)
            self.ends.append(place)
            self.places.setdefault(id(node), place)
            if parent is not None:
                self.parents[id(node)] = parent
            pending.append(place)
            within: list[Syntax] = []
            for name in node.__dataclass_fields__:
                _children(getattr(node, name), within)
            pending.extend((child, node) for child in reversed(within))

    def nodes(self, node: Syntax) -> list[Syntax]:
        """What `nodes` walks of the node."""
        place = self.places[id(node)]
        return self.order[place:self.ends[place]]

    def own_nodes(self, body: Block) -> list[Syntax]:
        """What `own_nodes` walks of a function's body."""
        place = self.places[id(body)]
        end = self.ends[place]
        found = []
        while place < end:
            node = self.order[place]
            found.append(node)
            place = self.ends[place] if isinstance(node, Function) else place + 1
        return found

    def parent(self, node: Syntax) -> Optional[Syntax]:
        return self.parents.get(id(node))
