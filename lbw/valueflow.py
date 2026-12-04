"""Whole-cart value flow: the abstract values every IR value, variable, parameter, result, table field and element
can hold, solved once over the whole cart.

A cart is closed: every value it handles comes from a literal, a table constructor, a function definition, a
builtin or an operator. So what a value can be is a set of those sources, and such sets are bounded by the cart,
which lets the solve settle without widening anything to "could be anything". Calls through values reach the
functions their callee can hold, fields belong to the tables of the constructor that built them, and metatables
are followed like any other field.

The solve is flow-insensitive: a variable holds whatever any of its stores can put there. What a test like
`if x then` rules out on one path is left to the per-function flow (typeflow.py), which narrows these sets.
"""
from dataclasses import dataclass
from enum import Enum
from typing import Callable, Iterable, Optional

from . import ir
from .builtin_facts import BUILTINS, NUMERIC, UNKNOWN
from .lattice import ARITHMETIC, BITWISE, BOOL, COMPARISON, FALSE, FUN, METAMETHODS, NIL, NUM, STR, TAB, THREAD, TRUE, \
    TypeSummaries
from .resolve import EnvRef, FunctionInfo, GlobalRef, LocalRef, Resolution, UpvalueRef, Var


class Primitive(Enum):
    NIL = "nil"
    FALSE = "false"
    TRUE = "true"
    NUMBER = "number"
    # a string that isn't one of the cart's constants: computed, or given by the console
    STRING = "string"


@dataclass(frozen=True)
class Str:
    """One of the cart's constant strings, which as a key names one field."""
    value: bytes


@dataclass(frozen=True)
class Table:
    """The tables one constructor builds, or one builtin call (split, pack); GLOBALS is the global table."""
    site: int


@dataclass(frozen=True)
class Fn:
    """The closures of one of the cart's functions, by id(FunctionInfo)."""
    function: int


@dataclass(frozen=True)
class Native:
    """A builtin handed around as a value."""
    name: str


@dataclass(frozen=True)
class Iterator:
    """What one all() call gives outside a for-in: a function walking its table's elements."""
    site: int


@dataclass(frozen=True)
class Coroutine:
    """The coroutines one cocreate call makes."""
    site: int


AbstractValue = Primitive | Str | Table | Fn | Native | Iterator | Coroutine

GLOBALS = 0
NIL_VALUE = frozenset({Primitive.NIL})
NUMBER = frozenset({Primitive.NUMBER})
BOOLEAN = frozenset({Primitive.FALSE, Primitive.TRUE})
STRING = frozenset({Primitive.STRING})
# the first values of a multiple-value bundle are told apart, and the ones after them are merged
POSITIONS = 8
REST = POSITIONS
# what console builtins give: they never hand a cart a table or a function
CONSOLE_KINDS = NIL | BOOL | NUM | STR

# Keys that are neither strings nor numbers (tables, booleans, functions) are told apart by no table layout, so
# reads and writes with any of them share one node per table, and the keys themselves are gathered beside it.
OTHER_KEYS = "other keys"

_KIND = {Primitive.NIL: NIL, Primitive.FALSE: FALSE, Primitive.TRUE: TRUE, Primitive.NUMBER: NUM,
         Primitive.STRING: STR}


def kind(value: AbstractValue) -> int:
    """The lattice kind of an abstract value (lattice.py), which is what generated code can tell apart."""
    match value:
        case Primitive():
            return _KIND[value]
        case Str():
            return STR
        case Table():
            return TAB
        case Fn() | Native() | Iterator():
            return FUN
        case Coroutine():
            return THREAD
    raise AssertionError(value)


def kinds(values: Iterable[AbstractValue]) -> int:
    result = 0
    for value in values:
        result |= kind(value)
    return result


def primitives(t: int) -> frozenset:
    """The abstract values of the scalar and string kinds in t."""
    assert t & (TAB | FUN | THREAD) == 0, t
    found = {primitive for primitive, bit in _KIND.items() if t & bit}
    return frozenset(found)


def constant(value: bytes | int | bool | None) -> AbstractValue:
    if value is None:
        return Primitive.NIL
    if isinstance(value, bool):
        return Primitive.TRUE if value else Primitive.FALSE
    if isinstance(value, int):
        return Primitive.NUMBER
    return Str(value)


@dataclass
class ValueFlow:
    """The solved sets, by what holds them."""
    sets: dict[tuple, frozenset]
    # id(FunctionInfo) of the functions some call reaches through a value: by an indirect or method call, as a
    # metamethod, from a builtin that calls back, or from the engine
    through_values: frozenset[int]

    def _get(self, key) -> frozenset:
        return self.sets.get(key, frozenset())

    def value(self, function: int, value: ir.Value) -> frozenset:
        return self._get(("v", function, value))

    def variable(self, var: Var) -> frozenset:
        return self._get(("var", id(var)))

    def parameter(self, function: FunctionInfo, index: int) -> frozenset:
        return self.variable(function.params[index])

    def result(self, function: int, position: int) -> frozenset:
        return self._get((("ret", function), min(position, REST)))

    def field(self, site: int, name: bytes) -> frozenset:
        return self._get(("field", site, name))

    def elements(self, site: int) -> frozenset:
        return self._get(("elem", site))

    def metatable(self, site: int) -> frozenset:
        return self._get(("meta", site))

    def global_(self, name: str) -> frozenset:
        return self.field(GLOBALS, name.encode("latin1"))


class _Solver:
    def __init__(self, res: Resolution, functions: dict[int, ir.Function], infos: dict[int, FunctionInfo],
                 is_builtin: Callable[[str], bool], direct: dict, initialized: set[str]):
        self.res, self.functions, self.infos, self.is_builtin = res, functions, infos, is_builtin
        self.direct, self.initialized = direct, initialized
        self.ids: dict[tuple, int] = {}
        self.keys: list[tuple] = []
        self.sets: list[set] = []
        self.edges: list[set[int]] = []
        self.watchers: list[list[Callable]] = []
        self.pending: list[tuple[int, frozenset]] = []
        self.reactions: list[tuple[Callable, frozenset]] = []
        self.done: set = set()
        self.through_values: set[int] = set()
        # constant string fields each constructor sets when it builds a table, which reading never finds absent
        self.constructed: dict[int, set[bytes]] = {GLOBALS: set()}
        # tables a builtin call makes are a site of their own, told apart by an object kept alive for its id
        self.builtin_sites: dict[tuple, object] = {}
        # (id(FunctionInfo), Value) of the values that are several values at once
        self.bundles: set[tuple[int, ir.Value]] = set()

    # ---- the graph ----

    def node(self, key: tuple) -> int:
        index = self.ids.get(key)
        if index is None:
            index = self.ids[key] = len(self.keys)
            self.keys.append(key)
            self.sets.append(set())
            self.edges.append(set())
            self.watchers.append([])
        return index

    def add(self, node: int, values: Iterable[AbstractValue]):
        new = frozenset(values) - self.sets[node]
        if new:
            self.sets[node] |= new
            self.pending.append((node, new))

    def edge_without(self, source: int, target: int, excluded: frozenset):
        if self.once(("without", source, target)):
            self.watch(source, lambda new: self.add(target, new - excluded))

    def edge(self, source: int, target: int):
        if source == target or target in self.edges[source]:
            return
        self.edges[source].add(target)
        if self.sets[source]:
            self.add(target, self.sets[source])

    def watch(self, node: int, react: Callable[[frozenset], None]):
        """Calls react with what node holds now, and again with every value it gains."""
        self.watchers[node].append(react)
        # through the worklist rather than now: reactions add watchers of their own, and long chains of them would
        # otherwise nest as deep as the cart's longest path of values
        if self.sets[node]:
            self.reactions.append((react, frozenset(self.sets[node])))

    def once(self, key) -> bool:
        if key in self.done:
            return False
        self.done.add(key)
        return True

    def run(self):
        while self.pending or self.reactions:
            if self.reactions:
                react, values = self.reactions.pop()
                react(values)
                continue
            node, new = self.pending.pop()
            for target in tuple(self.edges[node]):
                self.add(target, new)
            for react in tuple(self.watchers[node]):
                react(new)

    def constant_node(self, values: frozenset) -> int:
        node = self.node(("const", values))
        self.add(node, values)
        return node

    # ---- what holds values ----

    def v(self, function: int, value: ir.Value) -> int:
        return self.node(("v", function, value))

    def var(self, var: Var) -> int:
        return self.node(("var", id(var)))

    def pos(self, bundle: tuple, position: int) -> int:
        return self.node((bundle, min(position, REST)))

    def positions(self, bundle: tuple) -> list[int]:
        return [self.pos(bundle, j) for j in range(REST + 1)]

    def field(self, site: int, name: bytes) -> int:
        key = ("field", site, name)
        fresh = key not in self.ids
        node = self.node(key)
        if fresh:
            self.edge(node, self.node(("fields", site)))
            self.add(self.node(("keys", site)), {Str(name)})
        return node

    def elements(self, site: int) -> int:
        return self.node(("elem", site))

    def strings(self, site: int) -> int:
        """What writes with a key that is a string, but not a constant one, put in a table."""
        return self.node(("strings", site))

    def others(self, site: int) -> int:
        """What writes with a key that is neither a number nor a string put in a table."""
        return self.node(("others", site))

    def entries(self, site: int) -> int:
        """Every value a table can hold, whatever its key: what pairs gives."""
        node = self.node(("entries", site))
        if self.once(("entries", site)):
            for part in (self.node(("fields", site)), self.strings(site), self.elements(site), self.others(site)):
                self.edge(part, node)
        return node

    def table_keys(self, site: int) -> int:
        return self.node(("keys", site))

    def metatable(self, site: int) -> int:
        return self.node(("meta", site))

    # ---- multiple values ----

    def spread(self, function: int, args: ir.Arguments, bundle: tuple) -> list[int]:
        """args into bundle's positions; positions past the last value hold nil."""
        targets = self.positions(bundle)
        prefix = len(args.prefix)
        for j, value in enumerate(args.prefix):
            self.edge(self.v(function, value), targets[min(j, REST)])
        if args.tail is None:
            for j in range(prefix, REST + 1):
                self.add(targets[j], NIL_VALUE)
        else:
            for t in range(REST + 1):
                self.edge(self.bundled(function, args.tail, t), targets[REST if t == REST else min(prefix + t, REST)])
        self.add(targets[REST], NIL_VALUE)
        return targets

    def bundled(self, function: int, value: ir.Value, position: int) -> int:
        """A position of value as a bundle: only calls, varargs and iterator steps give several values, and anything
        else given where several could be is one value and then nils."""
        if (function, value) in self.bundles:
            return self.pos(("b", function, value), position)
        return self.v(function, value) if position == 0 else self.constant_node(NIL_VALUE)

    def values_bundle(self, key: tuple, values: list[frozenset | int]) -> list[int]:
        """A bundle of these values, each a node or a set, and nil after them."""
        targets = self.positions(("vals",) + key)
        for j, item in enumerate(values):
            if isinstance(item, int):
                self.edge(item, targets[min(j, REST)])
            else:
                self.add(targets[min(j, REST)], item)
        for j in range(len(values), REST + 1):
            self.add(targets[j], NIL_VALUE)
        self.add(targets[REST], NIL_VALUE)
        return targets

    def shifted(self, key: tuple, args: list[int], drop: int) -> list[int]:
        targets = self.positions(("shift", drop) + key)
        if self.once(("shift", drop) + key):
            for j in range(REST + 1):
                self.edge(args[REST if j + drop >= REST else j + drop], targets[j])
        return targets

    def prepended(self, key: tuple, values: frozenset, args: list[int]) -> list[int]:
        targets = self.positions(("prepend",) + key)
        if self.once(("prepend",) + key):
            self.add(targets[0], values)
            for j in range(REST + 1):
                self.edge(args[j], targets[REST if j == REST else min(j + 1, REST)])
        return targets

    # ---- calls ----

    def invoke(self, key: tuple, callee: AbstractValue, args: list[int], result: tuple, through_value: bool = True):
        if not self.once(("invoke", key, callee)):
            return
        match callee:
            case Fn(function):
                if through_value:
                    self.through_values.add(function)
                info = self.infos[function]
                count = len(info.params)
                for i, param in enumerate(info.params):
                    self.edge(args[min(i, REST)], self.var(param))
                for j in range(REST + 1):
                    self.edge(args[REST if j == REST else min(count + j, REST)], self.pos(("va", function), j))
                for j in range(REST + 1):
                    self.edge(self.pos(("ret", function), j), self.pos(result, j))
            case Native(name):
                self.builtin(name, args, result, key)
            case Iterator(site):
                self.watch(self.node(("iterated", site)), lambda new: [
                    self.edge(self.elements(t.site), self.pos(result, 0)) for t in new if isinstance(t, Table)])
                for j in range(REST + 1):
                    self.add(self.pos(result, j), NIL_VALUE)
            case Table(site):
                # a table with __call is called with itself first; pico-8 calls only a function found there
                self.metamethod(("call",) + key, site, b"__call", lambda f: self.invoke(
                    ("__call", site) + key, f, self.prepended(key + (site,), frozenset({callee}), args), result)
                    if isinstance(f, (Fn, Native)) else None)

    def invoke_each(self, key: tuple, callee: int, args: list[int], result: tuple):
        self.watch(callee, lambda new: [self.invoke(key, c, args, result) for c in new])

    def metamethod(self, key: tuple, site: int, name: bytes, react: Callable[[AbstractValue], None]):
        """Calls react with each value that a metatable of site's tables holds under name."""
        self.watch(self.handlers(site, name), lambda new: [react(f) for f in new])

    def handlers(self, site: int, name: bytes) -> int:
        """Every value site's metatables hold under name, gathered once for all who look it up."""
        node = self.node(("handlers", site, name))
        if self.once(("handlers", site, name)):
            self.each_table(self.metatable(site), lambda m: self.edge(self.field(m, name), node))
        return node

    # ---- reading and writing tables ----

    def read(self, key: tuple, owner: int, field_key: int, result: int, mode: ir.IndexMode):
        def owners(new):
            for o in new:
                if isinstance(o, Table):
                    self.watch(field_key, lambda keys, o=o: [self.read_site(key, o.site, k, result, mode) for k in keys])
        self.watch(owner, owners)

    def read_site(self, key: tuple, site: int, k: AbstractValue, result: int, mode: ir.IndexMode):
        if not isinstance(k, Str) and k not in (Primitive.NUMBER, Primitive.STRING):
            self.add(self.node(("read keys", site)), {k})
            k = OTHER_KEYS
        self.edge(self.lookup(site, k, mode), result)

    def lookup(self, site: int, k: AbstractValue, mode: ir.IndexMode) -> int:
        """What reading k from site's tables gives, shared by every read of it: __index chains are followed once."""
        node = self.node(("lookup", site, k, mode))
        if not self.once(("lookup", site, k, mode)):
            return node
        match k:
            case Str(name):
                self.edge(self.field(site, name), node)
                self.edge(self.strings(site), node)
                if name not in self.constructed.get(site, ()):
                    self.add(node, NIL_VALUE)
            case Primitive.NUMBER:
                self.edge(self.elements(site), node)
                self.add(node, NIL_VALUE)
            case Primitive.STRING:
                self.edge(self.node(("fields", site)), node)
                self.edge(self.strings(site), node)
                self.add(node, NIL_VALUE)
            case _:
                self.edge(self.others(site), node)
                self.add(node, NIL_VALUE)
        if mode == ir.IndexMode.LUA:
            def index(handler):
                if isinstance(handler, Table):
                    self.edge(self.lookup(handler.site, k, mode), node)
                elif isinstance(handler, (Fn, Native)):
                    bundle = ("index", site, k)
                    keys = self.node(("read keys", site)) if k == OTHER_KEYS else frozenset({k})
                    self.invoke(bundle, handler, self.values_bundle(bundle, [frozenset({Table(site)}), keys]), bundle)
                    self.edge(self.pos(bundle, 0), node)
            self.metamethod(("index", site, k), site, b"__index", index)
        return node

    def write(self, key: tuple, owner: int, field_key: int, value: int, mode: ir.IndexMode):
        def owners(new):
            for o in new:
                if isinstance(o, Table):
                    self.watch(field_key, lambda keys, o=o: [self.store_site(o.site, k, value, mode) for k in keys])
        self.watch(owner, owners)

    def store_site(self, site: int, k: AbstractValue, value: int, mode: ir.IndexMode):
        if not isinstance(k, Str) and k not in (Primitive.NUMBER, Primitive.STRING):
            self.add(self.node(("written keys", site)), {k})
            self.add(self.table_keys(site), {k})
            k = OTHER_KEYS
        self.edge(value, self.stored(site, k, mode))

    def stored(self, site: int, k: AbstractValue, mode: ir.IndexMode) -> int:
        """What writes with k into site's tables store, gathered so __newindex chains are followed once."""
        node = self.node(("stored", site, k, mode))
        if not self.once(("stored", site, k, mode)):
            return node
        match k:
            case Str(name):
                self.edge(node, self.field(site, name))
            case Primitive.NUMBER:
                self.edge(node, self.elements(site))
                self.add(self.table_keys(site), NUMBER)
            case Primitive.STRING:
                self.edge(node, self.strings(site))
                self.add(self.table_keys(site), STRING)
            case _:
                self.edge(node, self.others(site))
        if mode == ir.IndexMode.LUA:
            def newindex(handler):
                if isinstance(handler, Table):
                    self.edge(node, self.stored(handler.site, k, mode))
                elif isinstance(handler, (Fn, Native)):
                    bundle = ("newindex", site, k)
                    keys = self.node(("written keys", site)) if k == OTHER_KEYS else frozenset({k})
                    self.invoke(bundle, handler, self.values_bundle(bundle, [frozenset({Table(site)}), keys, node]), bundle)
            self.metamethod(("newindex", site, k), site, b"__newindex", newindex)
        return node

    def each_table(self, node: int, react: Callable[[int], None]):
        self.watch(node, lambda new: [react(t.site) for t in new if isinstance(t, Table)])

    # ---- operations ----

    def binding_node(self, function: int, binding) -> Optional[int]:
        match binding:
            case LocalRef(var) | UpvalueRef(var):
                return self.var(var)
            case ir.Cell(index):
                return self.node(("cell", function, index))
        return None

    def load(self, function: int, op: ir.Load):
        result = self.v(function, op.result)
        binding = op.binding
        node = self.binding_node(function, binding)
        if node is not None:
            self.edge(node, result)
            return
        match binding:
            case GlobalRef("_ENV"):
                self.add(result, {Table(GLOBALS)})
            case GlobalRef(name) if name in self.res.assigned_globals:
                self.edge(self.field(GLOBALS, name.encode("latin1")), result)
                if name not in self.initialized:
                    self.add(result, NIL_VALUE)
            case GlobalRef(name):
                self.add(result, {Native(name)} if self.is_builtin(name) else NIL_VALUE)
            case EnvRef(env, name):
                self.read(("env", function, op.result), self.var(env.var), self.constant_node(frozenset({Str(name.encode("latin1"))})),
                          result, ir.IndexMode.LUA)
            case _:
                raise AssertionError(binding)

    def store(self, function: int, op: ir.Store):
        value = self.v(function, op.value)
        node = self.binding_node(function, op.binding)
        if node is not None:
            self.edge(value, node)
            return
        match op.binding:
            case GlobalRef(name):
                self.edge(value, self.field(GLOBALS, name.encode("latin1")))
            case EnvRef(env, name):
                self.write(("env", function, id(op)), self.var(env.var), self.constant_node(frozenset({Str(name.encode("latin1"))})),
                           value, ir.IndexMode.LUA)
            case _:
                raise AssertionError(op.binding)

    def call(self, function: int, op: ir.Call):
        key = ("call", function, op.result)
        result = ("b", function, op.result)
        args = self.spread(function, op.arguments, ("args", function, op.result))
        self.edge(self.pos(result, 0), self.v(function, op.result))
        match op.target:
            case ir.Direct(callee):
                self.invoke(key, Fn(callee), args, result, through_value=False)
            case ir.Indirect(callee):
                self.invoke_each(key, self.v(function, callee), args, result)
            case ir.Method(name):
                method = self.node(("method", function, op.result))
                self.read(key, self.v(function, op.arguments.prefix[0]), self.constant_node(frozenset({Str(name)})), method,
                          ir.IndexMode.LUA)
                self.invoke_each(key, method, args, result)
            case ir.Builtin(name):
                self.builtin(name, args, result, key)

    def compute(self, function: int, op: ir.Compute):
        result = self.v(function, op.result)
        operator = op.operator.value
        inputs = [self.v(function, value) for value in op.inputs]
        unary = len(inputs) == 1
        if operator == "not":
            self.add(result, BOOLEAN)
            return
        if operator in BITWISE or operator == "~":
            self.add(result, NUMBER)
            return
        if operator in COMPARISON:
            self.add(result, BOOLEAN)
            name = {"==": b"__eq", "!=": b"__eq", "<": b"__lt", ">": b"__lt", "<=": b"__le", ">=": b"__le"}[operator]
            gives = None
        elif operator == "..":
            name, gives = b"__concat", STRING
        elif operator == "#":
            name, gives = b"__len", NUMBER
        else:
            assert operator in ARITHMETIC or operator == "-", operator
            name, gives = (b"__unm" if unary else
                           {"+": b"__add", "-": b"__sub", "*": b"__mul", "/": b"__div", "%": b"__mod", "^": b"__pow",
                            "\\": b"__idiv"}[operator]), NUMBER
        args = self.values_bundle(("operands", function, op.result), inputs)
        bundle = ("operator", function, op.result)

        def operand(new):
            for o in new:
                if isinstance(o, Table):
                    # # of a table is its length unless __len answers
                    if operator == "#":
                        self.add(result, NUMBER)
                    self.metamethod(("op", function, op.result, o.site), o.site, name,
                                    lambda f: self.invoke(bundle, f, args, bundle))
                elif gives is not None:
                    self.add(result, gives)
        for node in inputs:
            self.watch(node, operand)
        if gives is not None:
            self.edge(self.pos(bundle, 0), result)

    def iterate(self, function: int, op: ir.IteratorNext):
        bundle = ("b", function, op.result)
        targets = self.positions(bundle)
        for j in range(REST + 1):
            self.add(targets[j], NIL_VALUE)
        kind = op.kind

        def tables(site):
            custom = {ir.IteratorKind.PAIRS: b"__pairs", ir.IteratorKind.IPAIRS: b"__ipairs"}.get(kind)
            if kind == ir.IteratorKind.ALL:
                self.edge(self.elements(site), targets[0])
            elif kind == ir.IteratorKind.IPAIRS:
                self.add(targets[0], NUMBER)
                self.edge(self.elements(site), targets[1])
            else:
                self.edge(self.table_keys(site), targets[0])
                self.edge(self.entries(site), targets[1])
            if custom is not None:
                # __pairs gives the triple the loop then calls, as a generic for-in would
                key = ("custom", function, op.result, site)
                triple = ("triple",) + key
                self.metamethod(key, site, custom, lambda f: self.invoke(
                    key, f, self.values_bundle(key, [frozenset({Table(site)})]), triple))
                step = self.values_bundle(("step",) + key, [self.pos(triple, 1), self.v(function, op.control)])
                self.invoke_each(("next",) + key, self.pos(triple, 0), step, bundle)
        self.each_table(self.v(function, op.state), tables)

    def operation(self, function: int, op):
        match op:
            case ir.Constant(result, value):
                self.add(self.v(function, result), {constant(value)})
            case ir.Load():
                self.load(function, op)
            case ir.Store():
                self.store(function, op)
            case ir.Variadic(result):
                for j in range(REST + 1):
                    self.edge(self.pos(("va", function), j), self.pos(("b", function, result), j))
                self.edge(self.pos(("b", function, result), 0), self.v(function, result))
            case ir.Allocate(result, source, _):
                self.add(self.v(function, result), {Table(source.expression)})
                self.constructed.setdefault(source.expression, set())
            case ir.LoadIndex(result, owner, key, mode):
                self.read(("load", function, result), self.v(function, owner), self.v(function, key), self.v(function, result), mode)
            case ir.StoreIndex(owner, key, value, mode, _):
                self.write(("store", function, id(op)), self.v(function, owner), self.v(function, key), self.v(function, value), mode)
            case ir.Compute():
                self.compute(function, op)
            case ir.ReadMemory(result, _, _):
                self.add(self.v(function, result), NUMBER)
            case ir.Phi(result, incoming):
                for _, value in incoming:
                    self.edge(self.v(function, value), self.v(function, result))
            case ir.Alias(result, value):
                self.edge(self.v(function, value), self.v(function, result))
            case ir.Append(owner, value, _, _):
                self.each_table(self.v(function, owner), lambda site, value=value: (
                    self.edge(self.v(function, value), self.elements(site)), self.add(self.table_keys(site), NUMBER)))
            case ir.AppendResults(owner, _, bundle):
                def append(site, bundle=bundle):
                    for j in range(REST + 1):
                        self.edge(self.bundled(function, bundle, j), self.elements(site))
                    self.add(self.table_keys(site), NUMBER)
                self.each_table(self.v(function, owner), append)
            case ir.Random(result, owner):
                target = self.v(function, result)

                def picks(new):
                    for o in new:
                        if isinstance(o, Table):
                            self.edge(self.elements(o.site), target)
                            self.add(target, NIL_VALUE)
                        else:
                            self.add(target, NUMBER)
                self.watch(self.v(function, owner), picks)
            case ir.SetMetatable(result, owner, metatable):
                self.edge(self.v(function, owner), self.v(function, result))
                self.each_table(self.v(function, owner), lambda site, m=metatable: self.edge(self.v(function, m), self.metatable(site)))
            case ir.IterationPick(result, bundle, index):
                self.edge_without(self.bundled(function, bundle, index), self.v(function, result), NIL_VALUE)
            case ir.Pick(result, bundle, index):
                self.edge(self.bundled(function, bundle, index), self.v(function, result))
            case ir.Closure(result, captures, callee):
                self.add(self.v(function, result), {Fn(callee)})
                for var, capture in zip(self.infos[callee].upvalues, captures):
                    if isinstance(capture, ir.CaptureValue):
                        self.edge(self.v(function, capture.value), self.var(var))
            case ir.Call():
                self.call(function, op)
            case ir.IteratorState(result, _, table):
                self.edge(self.v(function, table), self.v(function, result))
            case ir.IteratorControl(result, _, _):
                self.add(self.v(function, result), NUMBER | NIL_VALUE)
            case ir.IteratorNext():
                self.iterate(function, op)
            case ir.NumericNext(_, value, valid):
                self.add(self.v(function, value), NUMBER)
                self.add(self.v(function, valid), BOOLEAN)
            case ir.NumericState() | ir.Line() | ir.Retain():
                pass
            case _:
                raise AssertionError(op)

    def function(self, function: int):
        lowered = self.functions[function]
        self.bundles |= {(function, op.result) for block in lowered.blocks for op in block.operations
                         if isinstance(op, (ir.Call, ir.Variadic, ir.IteratorNext))}
        for block in lowered.blocks:
            for op in block.operations:
                if isinstance(op, ir.Allocate):
                    # what a constructor stores into the table it just built, before anything else sees it
                    for later in block.operations:
                        if isinstance(later, ir.StoreIndex) and later.owner == op.result \
                                and isinstance(name := lowered.constants.get(later.key), bytes):
                            self.constructed.setdefault(op.source.expression, set()).add(name)
        for block in lowered.blocks:
            for op in block.operations:
                self.operation(function, op)
            if isinstance(block.end, ir.Return):
                self.spread(function, block.end.values, ("ret", function))

    # ---- builtins ----

    def builtin(self, name: str, args: list[int], result: tuple, key: tuple):
        out = self.positions(result)
        site = id(self.builtin_sites.setdefault(key, object()))

        def gives(values, first=0, last=REST):
            for j in range(first, last + 1):
                self.add(out[j], values)

        def nil_after(count):
            gives(NIL_VALUE, count)

        match name:
            case "setmetatable":
                self.each_table(args[0], lambda s: self.edge(args[1], self.metatable(s)))
                self.edge(args[0], out[0])
                nil_after(1)
            case "getmetatable":
                self.each_table(args[0], lambda s: self.edge(self.metatable(s), out[0]))
                gives(NIL_VALUE)
            case "rawget":
                self.read(key, args[0], args[1], out[0], ir.IndexMode.RAW)
                nil_after(1)
            case "rawset":
                self.write(key, args[0], args[1], args[2], ir.IndexMode.RAW)
                self.edge(args[0], out[0])
                nil_after(1)
            case "next" | "inext":
                def tables(s):
                    if name == "next":
                        self.edge(self.table_keys(s), out[0])
                        self.edge(self.entries(s), out[1])
                    else:
                        self.add(out[0], NUMBER)
                        self.edge(self.elements(s), out[1])
                self.each_table(args[0], tables)
                gives(NIL_VALUE)
            case "unpack":
                self.each_table(args[0], lambda s: [self.edge(self.elements(s), out[j]) for j in range(REST + 1)])
                gives(NIL_VALUE)
            case "select":
                for j in range(REST + 1):
                    for source in args[1:]:
                        self.edge(source, out[j])
                gives(NUMBER | NIL_VALUE)
            case "assert":
                for j in range(REST + 1):
                    self.edge(args[j], out[j])
            case "pack":
                table = Table(site)
                self.constructed[site] = {b"n"}
                for source in args:
                    self.edge(source, self.elements(site))
                self.add(self.field(site, b"n"), NUMBER)
                self.add(self.table_keys(site), NUMBER)
                self.add(out[0], {table})
                nil_after(1)
            case "split":
                self.constructed.setdefault(site, set())
                self.add(self.elements(site), NUMBER | STRING)
                self.add(self.table_keys(site), NUMBER)
                self.add(out[0], {Table(site)})
                nil_after(1)
            case "all":
                self.edge(args[0], self.node(("iterated", site)))
                self.add(out[0], {Iterator(site)})
                nil_after(1)
            case "pairs" | "ipairs":
                self.add(out[0], {Native("next" if name == "pairs" else "inext")})
                self.edge(args[0], out[1])
                self.add(out[2], NIL_VALUE if name == "pairs" else NUMBER)
                nil_after(3)
            case "foreach":
                each = self.positions(("each",) + key)
                self.each_table(args[0], lambda s: self.edge(self.elements(s), each[0]))
                gives(NIL_VALUE)
                self.invoke_each(key, args[1], each, ("ignored",) + key)
            case "menuitem":
                pressed = self.values_bundle(("menuitem",) + key, [NUMBER])
                self.invoke_each(key, args[2], pressed, ("ignored",) + key)
                gives(NIL_VALUE)
            case "add":
                self.each_table(args[0], lambda s: (self.edge(args[1], self.elements(s)), self.add(self.table_keys(s), NUMBER)))
                self.edge(args[1], out[0])
                nil_after(1)
                gives(NIL_VALUE, 0, 0)
            case "del":
                self.edge(args[1], out[0])
                gives(NIL_VALUE)
            case "deli":
                self.each_table(args[0], lambda s: self.edge(self.elements(s), out[0]))
                gives(NIL_VALUE)
            case "rnd":
                def picks(new):
                    for o in new:
                        if isinstance(o, Table):
                            self.edge(self.elements(o.site), out[0])
                            self.add(out[0], NIL_VALUE)
                        else:
                            self.add(out[0], NUMBER)
                self.watch(args[0], picks)
                nil_after(1)
            case "cocreate":
                self.edge(args[0], self.node(("body", site)))
                self.add(out[0], {Coroutine(site)})
                nil_after(1)
            case "coresume":
                resumed = self.shifted(key, args, 1)

                def coroutines(new):
                    for c in new:
                        if not isinstance(c, Coroutine):
                            continue
                        finished = ("finished", c.site)
                        self.invoke_each(("start", c.site) + key, self.node(("body", c.site)), resumed, finished)
                        for j in range(REST):
                            self.edge(self.pos(finished, j), out[min(j + 1, REST)])
                self.watch(args[0], coroutines)
                for j in range(REST + 1):
                    self.edge(resumed[j], self.pos(("resumed",), j))
                    self.edge(self.pos(("yielded",), j), out[min(j + 1, REST)])
                self.add(out[0], BOOLEAN)
                gives(STRING | NIL_VALUE, 1)
            case "yield":
                for j in range(REST + 1):
                    self.edge(args[j], self.pos(("yielded",), j))
                    self.edge(self.pos(("resumed",), j), out[j])
                gives(NIL_VALUE)
            case "costatus" | "type" | "tostr" | "tostring" | "chr" | "sub":
                self.add(out[0], STRING)
                nil_after(1)
                if name == "sub":
                    gives(NIL_VALUE, 0, 0)
            case "tonum":
                gives(NUMBER | NIL_VALUE, 0, 0)
                nil_after(1)
            case "ord":
                gives(NUMBER | NIL_VALUE)
            case "rawequal":
                self.add(out[0], BOOLEAN)
                nil_after(1)
            case "count" | "rawlen":
                self.add(out[0], NUMBER)
                nil_after(1)
            case _ if name in NUMERIC:
                self.add(out[0], NUMBER)
                nil_after(1)
            case _:
                self.console(name, out)

    def console(self, name: str, out: list[int]):
        """A builtin that only talks to the console: what its direct entries or facts say it gives."""
        entries = self.direct.get(name, ())
        builtin = BUILTINS.get(name)
        if entries:
            t = 0
            for entry in entries:
                t |= entry.entry.result.type
            count = 1
        else:
            t = builtin.type if builtin is not None else CONSOLE_KINDS
            count = builtin.results if builtin is not None else UNKNOWN
        values = primitives(t & CONSOLE_KINDS) | NIL_VALUE if t & ~CONSOLE_KINDS else primitives(t)
        if count == UNKNOWN:
            for node in out:
                self.add(node, values | NIL_VALUE)
            return
        for j, node in enumerate(out):
            self.add(node, values if j < count else NIL_VALUE)


def _infos(res: Resolution) -> dict[int, FunctionInfo]:
    found, pending = {}, [res.main]
    while pending:
        info = pending.pop()
        found[id(info)] = info
        pending.extend(info.children)
    return found


def _initialized(res: Resolution, functions: dict[int, ir.Function], init: Optional[FunctionInfo]) -> set[str]:
    """The globals that hold what they were assigned by the time anything but the main chunk reads them."""
    from .types import _StartOrder
    # without setmetatable no operator or index can run the cart's code, so only calls can
    metatables = "setmetatable" in res.assigned_globals or any(
        isinstance(op, ir.Call) and isinstance(op.target, ir.Builtin) and op.target.name == "setmetatable"
        or isinstance(op, ir.Load) and op.binding == GlobalRef("setmetatable")
        for function in functions.values() for block in function.blocks for op in block.operations)
    summaries = TypeSummaries(fields=None if metatables else {}, metamethods=frozenset(METAMETHODS) if metatables else frozenset())
    order = _StartOrder(functions, summaries, set(res.assigned_globals))
    return order.initialized(id(res.main), id(init) if init is not None else None)


def solve(res: Resolution, functions: dict[int, ir.Function], is_builtin: Callable[[str], bool],
          direct: dict, entry_points: Iterable[str], init: Optional[FunctionInfo] = None) -> ValueFlow:
    """Every set in the cart; entry_points are the globals the engine calls, with no arguments, after the main
    chunk has run."""
    infos = _infos(res)
    solver = _Solver(res, functions, infos, is_builtin, direct, _initialized(res, functions, init))
    for function in functions:
        solver.function(function)
    nothing = solver.values_bundle(("engine",), [])
    solver.invoke(("main",), Fn(id(res.main)), nothing, ("engine-result",), through_value=False)
    for name in entry_points:
        solver.invoke_each(("entry", name), solver.field(GLOBALS, name.encode("latin1")), nothing, ("engine-result",))
    solver.run()
    sets = {key: frozenset(solver.sets[index]) for key, index in solver.ids.items()}
    return ValueFlow(sets, frozenset(solver.through_values))
