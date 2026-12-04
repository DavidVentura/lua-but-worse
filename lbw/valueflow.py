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
from collections import deque
from dataclasses import dataclass, replace
from enum import Enum
from typing import Callable, Iterable, Optional

from . import ir, p8scii
from .fix32 import reads_as_number
from .builtin_facts import NUMERIC, Builtin
from .results import ResultCount, VARYING
from .lattice import ANY, ANY_SHAPE, ARITHMETIC, BITWISE, BOOL, COMPARISON, FALSE, FUN, METAMETHODS, NIL, NO_SHAPES, NONE, \
    NUM, STR, TAB, THREAD, TRUE, Contents, Entries, FunctionRecord, Parameters, Shapes, TypeSummaries, operator_metamethods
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
# calls whose callee can be more functions than this are merged with each other (_Solver.megamorphic)
MEGAMORPHIC = 64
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


def _functions(value: AbstractValue) -> bool:
    """What a metamethod's value must be for pico-8 to call it."""
    return isinstance(value, (Fn, Native, Iterator))


def _callable(value: AbstractValue) -> bool:
    return isinstance(value, (Fn, Native, Iterator, Table))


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


def _split_pieces(text: AbstractValue, separator: AbstractValue) -> Optional[list[bytes]]:
    """The pieces split makes of a constant string, or None when what it splits or splits by isn't known."""
    if not isinstance(text, Str):
        return None
    match separator:
        case Str(b""):
            return [bytes([c]) for c in text.value]
        case Str(value):
            return text.value.split(value[:1])
        case Primitive.NUMBER | Primitive.STRING:
            return None
    # pico-8 splits at commas by anything that is neither text nor a number
    return text.value.split(b",")


def split_elements(texts: frozenset, separators: frozenset, conversions: frozenset) -> frozenset:
    """What the elements of split(text, separator, convert) can be."""
    converts = {value != Primitive.FALSE for value in conversions}
    found = set()
    for text in texts:
        # pico-8 gives nil for anything but text or a number, so no table at all
        if text not in (Primitive.NUMBER, Primitive.STRING) and not isinstance(text, Str):
            continue
        for separator in separators:
            pieces = _split_pieces(text, separator)
            for convert in converts:
                if pieces is None:
                    found |= NUMBER | STRING if convert else STRING
                    continue
                found |= {Primitive.NUMBER if convert and reads_as_number(piece) else Primitive.STRING for piece in pieces}
    return frozenset(found)


def constant(value: bytes | int | bool | None) -> AbstractValue:
    if value is None:
        return Primitive.NIL
    if isinstance(value, bool):
        return Primitive.TRUE if value else Primitive.FALSE
    if isinstance(value, int):
        return Primitive.NUMBER
    return Str(value)


@dataclass(frozen=True)
class CartNames:
    """The cart names (as the cart writes them, "#name" or "name.p8") its load() and reload() calls can be given."""
    names: frozenset[bytes]
    # some call can be given a name that isn't one of the cart's constant strings
    unknown: bool


@dataclass
class ValueFlow:
    """The solved sets, by what holds them."""
    # what holds them -> its bitset over values; sets are decoded only when asked for, as most never are
    bits: dict[tuple, int]
    values: list
    # id(FunctionInfo) of the functions some call reaches through a value: by an indirect or method call, as a
    # metamethod, from a builtin that calls back, or from the engine
    through_values: frozenset[int]
    # site -> the constant string fields its constructor sets, which reading never finds absent
    constructed: dict[int, frozenset[bytes]]
    # the globals assigned before anything but the main chunk reads them
    initialized: frozenset[str]
    # id(FunctionInfo) of the functions some call reaches, the main chunk aside
    invoked: frozenset[int]
    # the carts load() and reload() can name: what a game made of several carts needs installed beside it
    cart_names: "CartNames"

    def __post_init__(self):
        self.decoded: dict[tuple, frozenset] = {}

    def _get(self, key) -> frozenset:
        found = self.decoded.get(key)
        if found is None:
            bits, values = self.bits.get(key, 0), []
            while bits:
                low = bits & -bits
                values.append(self.values[low.bit_length() - 1])
                bits ^= low
            found = self.decoded[key] = frozenset(values)
        return found

    def keys(self, kind: str) -> list[tuple]:
        """What holds sets of one kind ("field", "var", ...), without the kind."""
        return [key[1:] for key in self.bits if key[0] == kind]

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

    def method(self, function: int, call: ir.Value) -> frozenset:
        """What a method call can find to call."""
        return self._get(("method", function, call))

    def elements(self, site: int) -> frozenset:
        return self._get(("elem", site))

    def metatable(self, site: int) -> frozenset:
        return self._get(("meta", site))

    def string_writes(self, site: int) -> frozenset:
        return self._get(("strings", site))

    def global_(self, name: str) -> frozenset:
        return self.field(GLOBALS, p8scii.encode(name))


class _Solver:
    def __init__(self, res: Resolution, functions: dict[int, ir.Function], infos: dict[int, FunctionInfo],
                 is_builtin: Callable[[str], bool], direct: dict, facts: dict[str, Builtin], initialized: set[str]):
        self.res, self.functions, self.infos, self.is_builtin = res, functions, infos, is_builtin
        self.direct, self.facts, self.initialized = direct, facts, initialized
        self.ids: dict[tuple, int] = {}
        self.keys: list[tuple] = []
        # each set is a bitset over the abstract values met so far, by their index here: unions and what's new are
        # then single integer operations, however many values a set holds
        self.sets: list[int] = []
        self.index: dict[AbstractValue, int] = {}
        self.values: list[AbstractValue] = []
        self.edges: list[set[int]] = []
        self.watchers: list[list[Callable]] = []
        # nodes whose new values haven't reached their edges and watchers yet, each queued once with everything it
        # gained meanwhile, so a node passes on many values in one step rather than one step each
        self.pending: deque[int] = deque()
        self.delta: list[int] = []
        self.reactions: list[tuple[Callable, int]] = []
        self.done: set = set()
        self.through_values: set[int] = set()
        self.invoked: set[int] = set()
        self.cart_names: set[bytes] = set()
        self.cart_names_unknown = False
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
            self.sets.append(0)
            self.delta.append(0)
            self.edges.append(set())
            self.watchers.append([])
        return index

    def bits(self, values: Iterable[AbstractValue]) -> int:
        result = 0
        for value in values:
            index = self.index.get(value)
            if index is None:
                index = self.index[value] = len(self.values)
                self.values.append(value)
            result |= 1 << index
        return result

    def decode(self, bits: int) -> frozenset:
        found = []
        while bits:
            low = bits & -bits
            found.append(self.values[low.bit_length() - 1])
            bits ^= low
        return frozenset(found)

    def held(self, node: int) -> frozenset:
        return self.decode(self.sets[node])

    def add(self, node: int, values: Iterable[AbstractValue]):
        self.add_bits(node, self.bits(values))

    def add_bits(self, node: int, bits: int):
        new = bits & ~self.sets[node]
        if new:
            self.sets[node] |= new
            if not self.delta[node]:
                self.pending.append(node)
            self.delta[node] |= new

    def edge_without(self, source: int, target: int, excluded: frozenset):
        if self.once(("without", source, target)):
            self.watch(source, lambda new: self.add(target, new - excluded))

    def edge(self, source: int, target: int):
        if source == target or target in self.edges[source]:
            return
        self.edges[source].add(target)
        self.add_bits(target, self.sets[source])

    def watch(self, node: int, react: Callable[[frozenset], None]):
        """Calls react with what node holds now, and again with every value it gains."""
        self.watchers[node].append(react)
        # through the worklist rather than now: reactions add watchers of their own, and long chains of them would
        # otherwise nest as deep as the cart's longest path of values
        if self.sets[node]:
            self.reactions.append((react, self.sets[node]))

    def once(self, key) -> bool:
        if key in self.done:
            return False
        self.done.add(key)
        return True

    def run(self):
        while self.pending or self.reactions:
            if self.reactions:
                react, values = self.reactions.pop()
                react(self.decode(values))
                continue
            node = self.pending.popleft()
            new, self.delta[node] = self.delta[node], 0
            for target in tuple(self.edges[node]):
                self.add_bits(target, new)
            if self.watchers[node]:
                values = self.decode(new)
                for react in tuple(self.watchers[node]):
                    react(values)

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
        shared_args = self.positions(("invoke args", key, callee))
        for source, target in zip(args, shared_args):
            self.edge(source, target)
        if not self.once(("invoke", key, callee)):
            return
        args = shared_args
        match callee:
            case Fn(function):
                self.invoked.add(function)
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
                    (self.edge(self.elements(t.site), self.pos(result, 0)), self.stepped(t.site))
                    for t in new if isinstance(t, Table)])
                for j in range(REST + 1):
                    self.add(self.pos(result, j), NIL_VALUE)
            case Table(site):
                # a table with __call is called with itself first, including through another table's __call
                self.invoke_each(key, self.handlers(site, b"__call"),
                                 self.prepended(key + (site,), frozenset({callee}), args), result, _callable)

    def invoke_each(self, key: tuple, callee: int, args: list[int], result: tuple,
                    accept: Callable[[AbstractValue], bool] = lambda value: True):
        """Calls each value callee holds that accept takes."""
        def react(new):
            if self.sets[callee].bit_count() > MEGAMORPHIC:
                self.megamorphic(key, callee, args, result)
                return
            for c in new:
                if accept(c):
                    self.invoke(key, c, args, result)
        self.watch(callee, react)

    def megamorphic(self, key: tuple, callee: int, args: list[int], result: tuple):
        """A call that can reach many functions passes its arguments to, and takes its results from, all the calls
        like it at once: they are still the cart's own values, only merged, and following each pair of call and
        callee instead would grow with their product."""
        if not self.once(("megamorphic", key, callee)):
            return
        shared_args = self.positions(("megamorphic args",))
        for j in range(REST + 1):
            self.edge(args[j], shared_args[j])
            self.edge(self.pos(("megamorphic result",), j), self.pos(result, j))
        callees = self.node(("megamorphic callees",))
        self.edge(callee, callees)
        if self.once(("megamorphic callees",)):
            self.watch(callees, lambda new: [self.invoke(("megamorphic",), c, shared_args, ("megamorphic result",))
                                             for c in new])

    def compared(self, key: tuple, values: int):
        """values are compared with each other by == inside a builtin (rt_eq), which calls the __eq of a table's
        metatable."""
        if not self.once(("compared", key)):
            return
        args = self.values_bundle(("eq",) + key, [values, values])
        self.each_table(values, lambda site: self.invoke_each(("eq", site) + key, self.handlers(site, b"__eq"), args,
                                                              ("eq result",) + key, _callable))

    def stepped(self, site: int):
        """An all() or foreach step over site's tables, which compares the element it gave last with the one now at
        its position."""
        self.compared(("step", site), self.elements(site))

    def metamethod(self, key: tuple, site: int, name: bytes, react: Callable[[AbstractValue], None]):
        """Calls react with each value that a metatable of site's tables holds under name."""
        self.watch(self.handlers(site, name), lambda new: [react(f) for f in new])

    def handlers(self, site: int, name: bytes) -> int:
        """Every value site's metatables hold under name, gathered once for all who look it up."""
        node = self.node(("handlers", site, name))
        if self.once(("handlers", site, name)):
            self.each_table(self.metatable(site), lambda m: (self.edge(self.field(m, name), node),
                                                             self.edge(self.strings(m), node)))
        return node

    # ---- reading and writing tables ----

    def keys_of(self, field_key: int, new: frozenset) -> frozenset:
        """The keys an access uses: past MEGAMORPHIC constant strings, any string, which every field answers to,
        so that one access isn't followed once per name the cart has."""
        if self.sets[field_key].bit_count() > MEGAMORPHIC:
            return frozenset(Primitive.STRING if isinstance(k, Str) else k for k in new)
        return new

    def read(self, key: tuple, owner: int, field_key: int, result: int, mode: ir.IndexMode):
        def owners(new):
            for o in new:
                if isinstance(o, Table):
                    self.watch(field_key, lambda keys, o=o: [self.read_site(key, o.site, k, result, mode)
                                                             for k in self.keys_of(field_key, keys)])
        self.watch(owner, owners)

    def read_site(self, key: tuple, site: int, k: AbstractValue, result: int, mode: ir.IndexMode):
        if not isinstance(k, Str) and k not in (Primitive.NUMBER, Primitive.STRING):
            self.add(self.node(("read keys", site)), {k})
            k = OTHER_KEYS
        self.edge(self.lookup(site, k, mode), result)

    def index_results(self, site: int) -> int:
        """What an __index function of site's tables gives. It is called once per site, with every key read from
        it: one call per key would grow with every name the cart has."""
        node = self.node(("index results", site))
        if self.once(("index results", site)):
            def calls(new):
                # only once a function is there: most tables have none, and would build these for nothing
                if not any(_functions(f) for f in new) or not self.once(("index calls", site)):
                    return
                bundle = ("index", site)
                self.invoke_each(bundle, self.handlers(site, b"__index"),
                                 self.values_bundle(bundle, [frozenset({Table(site)}), self.node(("read keys", site))]),
                                 bundle, _functions)
                self.edge(self.pos(bundle, 0), node)
            self.watch(self.handlers(site, b"__index"), calls)
        return node

    def newindex_values(self, site: int) -> int:
        """What Lua writes into site's tables store, which a __newindex function there is called with, once per site
        with every key written to it."""
        node = self.node(("newindex values", site))
        if self.once(("newindex values", site)):
            def calls(new):
                if not any(_functions(f) for f in new) or not self.once(("newindex calls", site)):
                    return
                bundle = ("newindex", site)
                self.invoke_each(bundle, self.handlers(site, b"__newindex"),
                                 self.values_bundle(bundle, [frozenset({Table(site)}), self.node(("written keys", site)), node]),
                                 bundle, _functions)
            self.watch(self.handlers(site, b"__newindex"), calls)
        return node

    def lookup(self, site: int, k: AbstractValue, mode: ir.IndexMode) -> int:
        """What reading k from site's tables gives, shared by every read of it: __index chains are followed once."""
        node = self.node(("lookup", site, k, mode))
        if not self.once(("lookup", site, k, mode)):
            return node
        if site == GLOBALS:
            # the builtins are globals too, though nothing in the cart assigns them
            names = [k.value.decode("latin1")] if isinstance(k, Str) else self.facts if k == Primitive.STRING else []
            self.add(node, {Native(name) for name in names if self.is_builtin(name)})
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
            # a table there is where the read goes on; a function there is called
            self.metamethod(("index", site, k), site, b"__index", lambda handler: self.edge(
                self.lookup(handler.site, k, mode), node) if isinstance(handler, Table) else None)
            if k != OTHER_KEYS:
                self.add(self.node(("read keys", site)), {k})
            self.edge(self.index_results(site), node)
        return node

    def write(self, key: tuple, owner: int, field_key: int, value: int, mode: ir.IndexMode):
        def owners(new):
            for o in new:
                if isinstance(o, Table):
                    self.watch(field_key, lambda keys, o=o: [self.store_site(o.site, k, value, mode)
                                                             for k in self.keys_of(field_key, keys)])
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
            self.metamethod(("newindex", site, k), site, b"__newindex", lambda handler: self.edge(
                node, self.stored(handler.site, k, mode)) if isinstance(handler, Table) else None)
            if k != OTHER_KEYS:
                self.add(self.node(("written keys", site)), {k})
            self.edge(node, self.newindex_values(site))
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
            case GlobalRef(name):
                # writes through _ENV can set a global the cart never assigns by name, or one with a computed key
                self.edge(self.field(GLOBALS, p8scii.encode(name)), result)
                self.edge(self.strings(GLOBALS), result)
                # a builtin's global starts as the builtin, even one the cart assigns: its top-level code runs before
                # those assignments do, which is how a cart keeps the builtin before overriding it
                # (`old_btn=btn function btn() ... end`)
                if name in self.res.assigned_globals and name in self.facts and function == id(self.res.main) \
                        or self.is_builtin(name):
                    self.add(result, {Native(name)})
                elif name not in self.initialized:
                    self.add(result, NIL_VALUE)
            case EnvRef(env, name):
                self.read(("env", function, op.result), self.var(env.var), self.constant_node(frozenset({Str(p8scii.encode(name))})),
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
                self.edge(value, self.field(GLOBALS, p8scii.encode(name)))
            case EnvRef(env, name):
                self.write(("env", function, id(op)), self.var(env.var), self.constant_node(frozenset({Str(p8scii.encode(name))})),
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
                arity = ResultCount(len(op.arguments.prefix)) if op.arguments.tail is None else VARYING
                self.builtin(name, args, result, key, arity)

    def compute(self, function: int, op: ir.Compute):
        result = self.v(function, op.result)
        operator = op.operator.value
        inputs = [self.v(function, value) for value in op.inputs]
        if operator == "not":
            self.add(result, BOOLEAN)
            return
        if operator in BITWISE or operator == "~":
            self.add(result, NUMBER)
            return
        if operator == "..":
            left = inputs[0]
            for step, right in enumerate(inputs[1:], 1):
                target = result if step == len(inputs) - 1 else self.node(("concat", function, op.result, step))
                self.compute_operands(function, op, [left, right], target, step)
                left = target
            return
        self.compute_operands(function, op, inputs, result, 0)

    def compute_operands(self, function: int, op: ir.Compute, inputs: list[int], result: int, step: int):
        operator = op.operator.value
        if operator in COMPARISON:
            self.add(result, BOOLEAN)
            gives = None
        elif operator == "..":
            gives = STRING
        elif operator == "#":
            gives = NUMBER
        else:
            assert operator in ARITHMETIC or operator == "-", operator
            gives = NUMBER
        name = operator_metamethods(operator, len(inputs))[0].encode("latin1")
        args = self.values_bundle(("operands", function, op.result, step), inputs)
        bundle = ("operator", function, op.result, step)

        def operand(new):
            for o in new:
                if isinstance(o, Table):
                    # # of a table is its length unless __len answers
                    if operator == "#":
                        self.add(result, NUMBER)
                    self.invoke_each(bundle, self.handlers(o.site, name), args, bundle, _callable)
                elif gives is not None:
                    self.add(result, gives)
        for node in inputs:
            self.watch(node, operand)
        if gives is not None:
            self.edge(self.pos(bundle, 0), result)

    def iterate(self, function: int, op: ir.IteratorNext):
        bundle = ("b", function, op.result)
        targets = self.positions(bundle)
        self.edge(targets[0], self.v(function, op.result))
        for j in range(REST + 1):
            self.add(targets[j], NIL_VALUE)
        kind = op.kind

        def tables(site):
            custom = {ir.IteratorKind.PAIRS: b"__pairs", ir.IteratorKind.IPAIRS: b"__ipairs"}.get(kind)
            if kind == ir.IteratorKind.ALL:
                self.edge(self.elements(site), targets[0])
                self.stepped(site)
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
                self.invoke_each(key, self.handlers(site, custom), self.values_bundle(key, [frozenset({Table(site)})]), triple,
                                 _callable)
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
            case ir.IterationPick(result, bundle, 0):
                # the loop's body only runs once a step's first value isn't the nil that ends it; the step's other
                # values can still be nil
                self.edge_without(self.bundled(function, bundle, 0), self.v(function, result), NIL_VALUE)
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

    def cart_named(self, new: frozenset):
        for value in new:
            if isinstance(value, Str):
                self.cart_names.add(value.value)
            # reload() without a cart reads its own, and load() of nil fails without loading anything
            elif value != Primitive.NIL:
                self.cart_names_unknown = True

    def split_arguments(self, site: int, args: list[int]):
        def react(_new):
            self.add(self.elements(site), split_elements(*(self.held(node) for node in args)))
        for node in args:
            self.watch(node, react)

    def builtin(self, name: str, args: list[int], result: tuple, key: tuple, arity: ResultCount = VARYING):
        out = self.positions(result)
        # a call in the cart is a site of its own; a builtin the cart's values make run elsewhere (as __index, from
        # foreach) shares one per builtin, so the tables it makes can't make it run somewhere new forever
        site = id(self.builtin_sites.setdefault(key if key[0] == "call" else ("native", name), object()))

        def gives(values, first=0, last=REST):
            for j in range(first, last + 1):
                self.add(out[j], values)

        def nil_after(count):
            gives(NIL_VALUE, count)

        # load() names the cart to start first, reload() the one to read from fourth
        named = {"load": 0, "reload": 3}.get(name)
        if named is not None:
            self.watch(args[named], self.cart_named)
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
            case "ls":
                self.constructed.setdefault(site, set())
                self.add(self.elements(site), STRING)
                self.add(self.table_keys(site), NUMBER)
                self.add(out[0], {Table(site)} | NIL_VALUE)
                nil_after(1)
            case "split":
                self.constructed.setdefault(site, set())
                # each of its arguments gaining a value can change what the pieces are, so all three are watched
                self.split_arguments(site, args[:3])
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
                self.each_table(args[0], lambda s: (self.edge(self.elements(s), each[0]), self.stepped(s)))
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
            case "del" | "count":
                searched = self.node(("searched",) + key)
                self.edge(args[1], searched)
                self.each_table(args[0], lambda s: self.edge(self.elements(s), searched))
                self.compared(key, searched)
                if name == "count":
                    self.add(out[0], NUMBER)
                    nil_after(1)
                    return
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
            case "rawlen":
                self.add(out[0], NUMBER)
                nil_after(1)
            case _ if name in NUMERIC:
                self.add(out[0], NUMBER)
                nil_after(1)
            case _:
                self.console(name, out, arity)

    def console(self, name: str, out: list[int], arity: ResultCount):
        """A builtin that only talks to the console: what its direct entries or facts say it gives, from the entries
        a call passing arity arguments can reach when that's known; a call no entry takes goes through the builtin's
        generic entry, which its facts describe."""
        # a call takes the first entry, in order of preference, that fits it (DirectCall.fits); one that needs
        # number arguments may be passed over for a later one, or for the generic entry, but one that takes
        # whatever is passed is always taken
        t, count, settled = NONE, ResultCount(1), False
        for entry in self.direct.get(name, ()):
            params = entry.entry.params if arity.value is None else entry.entry.params[:arity.value]
            if arity.value is None and not (entry.fewest == 0 and entry.most is None and NUM not in params):
                continue
            if arity.value is not None and not arity.fits(entry.fewest, entry.most):
                continue
            t |= entry.entry.result.type
            if NUM not in params:
                settled = True
                break
        builtin = self.facts[name]
        if not settled:
            t |= builtin.type
            count = builtin.results
        values = primitives(t & CONSOLE_KINDS) | NIL_VALUE if t & ~CONSOLE_KINDS else primitives(t)
        if count.value is None:
            for node in out:
                self.add(node, values | NIL_VALUE)
            return
        # an entry gives only the first of the results a builtin with a fixed count gives; its facts say the rest
        later = primitives(builtin.type & CONSOLE_KINDS)
        if settled and builtin.results != VARYING:
            count = builtin.results
        for j, node in enumerate(out):
            self.add(node, NIL_VALUE if j >= count.value else values if j == 0 else later)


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
          direct: dict, facts: dict[str, Builtin], entry_points: Iterable[str], init: Optional[FunctionInfo] = None) -> ValueFlow:
    """Every set in the cart; entry_points are the globals the engine calls, with no arguments, after the main
    chunk has run."""
    infos = _infos(res)
    solver = _Solver(res, functions, infos, is_builtin, direct, facts, _initialized(res, functions, init))
    for function in functions:
        solver.function(function)
    nothing = solver.values_bundle(("engine",), [])
    solver.invoke(("main",), Fn(id(res.main)), nothing, ("engine-result",), through_value=False)
    for name in entry_points:
        solver.invoke_each(("entry", name), solver.field(GLOBALS, p8scii.encode(name)), nothing, ("engine-result",))
    solver.run()
    bits = {key: solver.sets[index] for key, index in solver.ids.items() if solver.sets[index]}
    return ValueFlow(bits, solver.values, frozenset(solver.through_values),
                     {site: frozenset(names) for site, names in solver.constructed.items()}, frozenset(solver.initialized),
                     frozenset(solver.invoked), CartNames(frozenset(solver.cart_names), solver.cart_names_unknown))


def _contents(values: frozenset) -> Contents:
    return Contents(kinds(values), Shapes(frozenset(v.site for v in values if isinstance(v, Table))))


def type_summaries(flow: ValueFlow, res: Resolution, functions: dict[int, ir.Function], call_counts: dict[int, ResultCount],
                   direct: dict, facts: dict[str, Builtin], previous: dict[int, FunctionRecord]) -> TypeSummaries:
    """The solved sets in the form the per-function flow and the backend read. They are coarser than the sets
    themselves, which the flow narrows each value to (TypeSummaries.flow)."""
    from .types import constructor_keys
    infos = _infos(res)
    needed = ("field", "elem", "strings", "others", "keys", "meta", "var", "lookup")
    by_kind: dict[str, dict] = {kind: {} for kind in needed}
    for key in flow.bits:
        if key[0] in by_kind:
            by_kind[key[0]][key[1:]] = None

    def held(kind: str, *key) -> frozenset:
        return flow._get((kind,) + key)

    sites = {key[0] for kind in ("field", "elem", "strings", "others", "keys") for key in by_kind.get(kind, {})}
    names_by_site: dict[int, list[bytes]] = {}
    for site, name in by_kind["field"]:
        names_by_site.setdefault(site, []).append(name)
    shape_fields: dict[int, dict[bytes, int]] = {}
    fields: dict[str, int] = {}
    field_shapes: dict[str, Shapes] = {}
    any_field, any_field_shapes = NONE, NO_SHAPES
    for site, name in by_kind["field"]:
        values = held("field", site, name)
        # what reading it gives, __index included, which a read of a field this table lacks asks
        read = values | held("strings", site) | (frozenset() if name in flow.constructed.get(site, ()) else NIL_VALUE) \
            | held("lookup", site, Str(name), ir.IndexMode.LUA)
        shape_fields.setdefault(site, {})[name] = kinds(read)
        text = name.decode("latin1")
        fields[text] = fields.get(text, NIL) | kinds(read)
        field_shapes[text] = field_shapes.get(text, NO_SHAPES) | _contents(values).shapes
    for site in sites:
        written = held("strings", site)
        any_field |= kinds(written)
        any_field_shapes |= _contents(written).shapes
    entries = {}
    for site in sites:
        values = held("strings", site) | held("elem", site) | held("others", site)
        for name in names_by_site.get(site, ()):
            values |= held("field", site, name)
        entries[site] = Entries(_contents(held("keys", site)), _contents(values))
    metatables = {m.site for (site,) in by_kind["meta"] for m in held("meta", site) if isinstance(m, Table)}
    metamethods = frozenset(name for name in METAMETHODS for m in metatables
                            if kinds(held("field", m, p8scii.encode(name)) | held("strings", m)) & (FUN | TAB))
    index_functions = any(kinds(held("field", m, b"__index") | held("strings", m)) & FUN for m in metatables)

    def parameters(info: FunctionInfo) -> tuple[list[int], list[Shapes]]:
        # a function nothing calls gets nothing, which can't type its body; anything does
        sets = [flow.parameter(info, i) for i in range(len(info.params))]
        return [kinds(s) or ANY for s in sets], [_contents(s).shapes if s else ANY_SHAPE for s in sets]
    params, param_shapes = {}, {}
    for fid, info in infos.items():
        params[fid], param_shapes[fid] = parameters(info)
    results = {fid: kinds(flow.result(fid, 0)) or ANY for fid in infos}
    result_shapes = {fid: _contents(flow.result(fid, 0)).shapes for fid in infos}
    globals_, global_shapes = {}, {}
    for name in res.assigned_globals:
        values = flow.global_(name) | held("strings", GLOBALS)
        globals_[name] = kinds(values) | (NONE if name in flow.initialized else NIL) or ANY
        global_shapes[name] = _contents(values).shapes
    captured = {var: kinds(held("var", var)) or ANY for (var,) in by_kind["var"]}
    captured_shapes = {var: _contents(held("var", var)).shapes for (var,) in by_kind["var"]}
    records = {}
    for fid in infos:
        entry = Parameters(tuple(params[fid]), tuple(param_shapes[fid]))
        counts = tuple((source, call_counts[source]) for source in sorted(functions[fid].calls) if source in call_counts) \
            if fid in functions else ()
        records[fid] = replace(previous[fid], direct=entry, generic=entry, indirect=fid in flow.through_values,
                               result=Contents(results[fid], result_shapes[fid]), effect=None, counts=counts)
    return TypeSummaries(
        functions=records, globals=globals_, fields=fields, any_field=any_field, metamethods=metamethods,
        shape_keys=constructor_keys(functions), shape_fields=shape_fields, direct=dict(direct), facts=facts,
        elements={site: _contents(held("elem", site)) for site in sites}, entries=entries,
        global_shapes=global_shapes, captured=captured, captured_shapes=captured_shapes, field_shapes=field_shapes,
        any_field_shapes=any_field_shapes, index_functions=index_functions, flow=flow)
