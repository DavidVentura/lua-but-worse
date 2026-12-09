"""What each context of the solve does to globals, captured variables and tables, and what it writes, its callees'
included, as a stratum over the solve's final solution: nothing the solve finds depends on it.

Each context's own items come from the operations the solve ran in it that the code compiled keeps, on the tables
the solve found there. A call's
callees pass theirs on to it over the graph of contexts calling each other, one strongly connected component at a
time, the components in the order a callee's comes before its callers'. What a callee writes through a parameter
is joined over the contexts its calls entered, and each call takes only the writes to the sites of the tables it
passes there, a mask of each call's own."""
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Callable, Iterable, Mapping, Optional

from . import ir, p8scii
from .builtin_facts import Builtin
from .effect_facts import (UNKNOWN_TABLE, EffectItem, EffectKind, FreshTable, Key, KeyClass, Origins, Parameter,
                           Reached, WriteItem, builtin_tables, folded_keys, reached_origin)
from .resolve import GlobalRef, LocalRef, UpvalueRef, Var

if TYPE_CHECKING:
    from .valueflow import Context


@dataclass(frozen=True)
class Running:
    """The code of a function a context runs, whose effects the solve doesn't follow are the context's too."""
    function: int


FlowItem = EffectItem | WriteItem | Running


class Depth(Enum):
    """Which tables of a value an effect is on: those it holds, or those found in their fields."""
    TABLE = "table"
    FIELDS = "fields"


class Part(Enum):
    """Which of a caller's effects one through a callee's parameter is: one through the caller's own parameters, or
    one on a table the caller names itself."""
    THROUGH = "through"
    OTHERS = "others"


@dataclass(frozen=True)
class OwnCall:
    """A call or operator a context ran, which passes the callees its code calls arguments."""
    arguments: ir.Arguments
    # the functions its code calls, as the solve found: None for a direct call, which calls its one function
    functions: Optional[frozenset[int]]
    builtins: tuple[str, ...]


@dataclass(frozen=True)
class EffectInputs:
    """What the solve found that the stratum asks: of the functions as compiled, the operations each context ran,
    each call's own callees, and of each function's values the sites of their tables, the keys they can write under
    and whether they can be numbers."""
    functions: Mapping[int, ir.Function[ir.Lowered]]
    ran: Mapping["Context", list[ir.Operation[ir.Lowered]]]
    # by function, where the tables of each of its values come from (table_origins)
    origins: Mapping[int, Mapping[ir.Value, Origins]]
    calls: Mapping[tuple["Context", ir.Value], OwnCall]
    # the contexts each call entered, by the context running it and the call's result
    entered: Mapping[tuple["Context", ir.Value], frozenset["Context"]]
    # the contexts whose facts are the functions': those the solve retired left theirs to others
    live: frozenset["Context"]
    sites: Callable[[int, ir.Value], frozenset[int]]
    keys: Callable[[int, ir.Value], frozenset[Key]]
    numbers: Callable[[int, ir.Value], bool]
    builtins: Mapping[str, Builtin]
    globals_site: int


@dataclass(frozen=True)
class EffectFlow:
    """The stratum's items by function, by call and by a call's argument, each the bits of items."""
    items: list[FlowItem]
    bits: dict[tuple[object, ...], int]

    def get(self, *key: object) -> int:
        return self.bits.get(key, 0)

    def members(self, bits: int) -> list[FlowItem]:
        return [self.items[index] for index in bit_indices(bits)]


def bit_indices(bits: int) -> list[int]:
    """The indices of the bits set in bits, lowest first."""
    # the items' universe is large and a set of them can hold many: taking the lowest bit off one at a time copies
    # the whole set again for each
    digits = bin(bits)
    top = len(digits) - 1
    return [top - position for position in range(top, 1, -1) if digits[position] == "1"]


@dataclass(frozen=True)
class _Passed:
    """What a callee does to the tables passed through its parameters, as a call of function's passing arguments
    does it: those through the caller's own parameters, or the others."""
    function: int
    arguments: ir.Arguments
    part: Part


class _Stratum:
    def __init__(self, inputs: EffectInputs):
        self.inputs = inputs
        self.items: list[FlowItem] = []
        self.item_index: dict[EffectItem | Running, int] = {}
        # by constructor, the bits of the writes to it
        self.site_writes: dict[int, int] = {}
        # the index of each write's item by its site and key, as making the item to look it up costs more, and the
        # bits of the writes to sets of sites under sets of keys, which many operations share
        self.write_index: dict[tuple[int, Key], int] = {}
        self.products: dict[tuple[frozenset[int], frozenset[Key]], int] = {}
        # the effects through a callee's parameters, which each call passing its own tables there names otherwise
        self.passable = 0
        self.ids: dict[tuple[object, ...], int] = {}
        self.keys: list[tuple[object, ...]] = []
        self.sets: list[int] = []
        # the nodes each node passes all its items to, in the order they were added
        self.plain: list[dict[int, None]] = []
        self.masked: list[list[tuple[int, frozenset[int]]]] = []
        self.mapped: list[list[tuple[int, _Passed]]] = []
        # by a call's map and an item's index, the items the call has of it
        self.passed_found: dict[tuple[_Passed, int], int] = {}
        self.done: set[tuple[object, ...]] = set()
        # the functions of each set of contexts calls enter
        self.called: dict[frozenset["Context"], frozenset[int]] = {}
        # the builtins each call's effects took in, by the call's function and result
        self.builtins_done: dict[tuple[int, ir.Value], set[str]] = {}
        self.origin_effects_found: dict[tuple[int, ir.Value, EffectKind, Depth], tuple[int, int]] = {}
        # the nodes of each context's effects and writes, which the functions' are joined from
        self.context_nodes: list[tuple[str, "Context", tuple[object, ...], int]] = []
        self.writes_found: dict[tuple[int, object], int] = {}

    def node(self, *key: object) -> int:
        index = self.ids.get(key)
        if index is None:
            index = self.ids[key] = len(self.sets)
            self.keys.append(key)
            self.sets.append(0)
            self.plain.append({})
            self.masked.append([])
            self.mapped.append([])
        return index

    def of(self, family: str, context: "Context", *rest: object) -> int:
        """The node of family of context's: its effects, what it reaches, or its writes."""
        key = (family, context, *rest)
        index = self.ids.get(key)
        if index is None:
            index = self.node(*key)
            self.context_nodes.append((family, context, rest, index))
        return index

    def once(self, *key: object) -> bool:
        if key in self.done:
            return False
        self.done.add(key)
        return True

    def item_bits(self, items: Iterable[EffectItem | Running]) -> int:
        """The bits of items, which write_bits gives of writes."""
        result = 0
        for item in items:
            index = self.item_index.get(item)
            if index is None:
                index = self.item_index[item] = len(self.items)
                self.items.append(item)
                if isinstance(item, EffectItem) and item.through_parameter():
                    self.passable |= 1 << index
            result |= 1 << index
        return result

    def edges(self, source: int, *targets: int) -> None:
        for target in targets:
            self.plain[source][target] = None

    def seed(self, node: int, bits: int) -> None:
        self.sets[node] |= bits

    def origins(self, function: int, value: ir.Value) -> Origins:
        return self.inputs.origins[function].get(value, frozenset())

    def origin_effects(self, function: int, value: ir.Value, kind: EffectKind, depth: Depth) -> tuple[int, int]:
        """The effects of kind on the tables of value, or on those reached through their fields: those through
        function's parameters, and the others."""
        key = (function, value, kind, depth)
        found = self.origin_effects_found.get(key)
        if found is None:
            items = [EffectItem(kind, reached_origin(origin) if depth == Depth.FIELDS else origin)
                     for origin in self.origins(function, value)]
            found = self.origin_effects_found[key] = (
                self.item_bits(item for item in items if item.through_parameter()),
                self.item_bits(item for item in items if not item.through_parameter()))
        return found

    def passed_effects(self, function: int, arguments: ir.Arguments, kind: EffectKind,
                       origin: Parameter | Reached) -> tuple[int, int]:
        """What a callee does of kind to the tables passed at origin's parameter, or reached through them, as a call
        of function's passing arguments does it (passed_origins)."""
        if origin.index >= len(arguments.prefix):
            if arguments.tail is None:
                return 0, 0
            return 0, self.item_bits((EffectItem(kind, UNKNOWN_TABLE),))
        # what the caller built holds tables older than it, so through its fields it is no longer fresh
        return self.origin_effects(function, arguments.prefix[origin.index], kind,
                                   Depth.FIELDS if isinstance(origin, Reached) else Depth.TABLE)

    def passed(self, passed: _Passed, bits: int) -> int:
        """The items a call has of a callee's items of bits through its parameters."""
        result = 0
        # few of the items are through a parameter, so their bits are taken off one at a time
        bits &= self.passable
        while bits:
            low = bits & -bits
            index = low.bit_length() - 1
            found = self.passed_found.get((passed, index))
            if found is None:
                item = self.items[index]
                assert isinstance(item, EffectItem) and isinstance(item.target, (Parameter, Reached)), item
                through, others = self.passed_effects(passed.function, passed.arguments, item.kind, item.target)
                found = self.passed_found[passed, index] = through if passed.part == Part.THROUGH else others
            result |= found
            bits ^= low
        return result

    def write_bits(self, sites: frozenset[int], keys: frozenset[Key]) -> int:
        """The bits of the writes to each of sites under each of keys."""
        found = self.products.get((sites, keys))
        if found is not None:
            return found
        found = 0
        known = self.write_index
        for site in sites:
            for key in keys:
                index = known.get((site, key))
                if index is None:
                    index = known[site, key] = len(self.items)
                    self.items.append(WriteItem(site, key))
                    self.site_writes[site] = self.site_writes.get(site, 0) | 1 << index
                found |= 1 << index
        self.products[sites, keys] = found
        return found

    def written(self, function: int, marker: object, table: ir.Value, keys: ir.Value | frozenset[Key]) -> int:
        """The writes of function's operation of marker to the tables of table under keys, or the keys a key value
        can be."""
        found = self.writes_found.get((function, marker))
        if found is not None:
            return found
        if isinstance(keys, ir.Value):
            constant = self.inputs.functions[function].constants.get(keys)
            if isinstance(constant, (bytes, int)) and not isinstance(constant, bool):
                keys = frozenset({constant})
            else:
                keys = self.inputs.keys(function, keys)
        found = self.writes_found[function, marker] = self.write_bits(self.inputs.sites(function, table), keys)
        return found

    def routes(self, context: "Context", table: ir.Value) -> list[int]:
        """Where context's writes to the tables of table go, as their origins say: to the writes of the tables its
        callers hold, and to those of each parameter's."""
        # a table built during the call didn't exist before it, so nothing a caller knows can be one; a parameter's
        # table is exactly the one passed, which the caller tells apart by what it passes
        found = []
        origins = self.origins(context.function, table)
        if any(not isinstance(origin, (Parameter, FreshTable)) for origin in origins):
            found.append(self.of("older writes", context))
        found += [self.of("passed writes", context, origin.index) for origin in origins
                  if isinstance(origin, Parameter)]
        return found

    def table_written(self, context: "Context", marker: object, table: ir.Value, keys: ir.Value | frozenset[Key]) -> None:
        bits = self.written(context.function, marker, table, keys)
        for target in self.routes(context, table):
            self.seed(target, bits)

    def table_effects(self, context: "Context", kind: EffectKind, table: ir.Value) -> None:
        through, others = self.origin_effects(context.function, table, kind, Depth.TABLE)
        self.seed(self.of("parameter effects", context), through)
        self.seed(self.of("effects", context), others)

    def effects(self, context: "Context", kind: EffectKind, targets: Iterable[GlobalRef | Var]) -> None:
        self.seed(self.of("effects", context), self.item_bits(EffectItem(kind, target) for target in targets))

    def builtin_effects(self, function: int, name: str, arguments: ir.Arguments, targets: tuple[int, int]) -> None:
        """What a builtin called with arguments does to the tables they hold, which targets take: those through
        function's parameters, and the others."""
        tables = builtin_tables(self.inputs.builtins[name])
        for kind, origins in ((EffectKind.TABLE_READ, tables.table_reads), (EffectKind.TABLE_WRITE, tables.table_writes),
                              (EffectKind.ARRAY_WRITE, tables.array_writes)):
            for origin in origins:
                assert isinstance(origin, Parameter)
                through, others = self.passed_effects(function, arguments, kind, origin)
                self.seed(targets[0], through)
                self.seed(targets[1], others)

    def own_targets(self, context: "Context") -> tuple[int, int]:
        return self.of("parameter effects", context), self.of("effects", context)

    def operation(self, context: "Context", op: ir.Operation[ir.Lowered]) -> None:
        """What op does to captured variables, globals and tables, which each call of context does too."""
        function = context.function
        match op:
            case ir.Load(_, UpvalueRef(var)) | ir.Load(_, LocalRef(var)) if var.captured:
                self.effects(context, EffectKind.CAPTURED_READ, (var,))
            case ir.Store(GlobalRef(name) as binding, _):
                self.effects(context, EffectKind.GLOBAL_WRITE, (binding,))
                # the globals are the global table's fields, which a read through an __index chain can find
                self.seed(self.of("older writes", context),
                          self.write_bits(frozenset({self.inputs.globals_site}), frozenset({p8scii.encode(name)})))
            case ir.Store(UpvalueRef(var), _):
                self.effects(context, EffectKind.CAPTURED_WRITE, (var,))
            case ir.Store(LocalRef(var), _) if var.boxed:
                self.effects(context, EffectKind.CAPTURED_WRITE, (var,))
            case ir.LoadIndex(_, owner, _, _):
                self.table_effects(context, EffectKind.TABLE_READ, owner)
            case ir.FoldedAllocate(result, contents=contents) if not op.fields and len(contents):
                # as a constructor's stores without slots
                self.table_effects(context, EffectKind.TABLE_WRITE, result)
                keys = folded_keys(contents)
                if any(type(key) is int for key in keys):
                    self.table_effects(context, EffectKind.ARRAY_WRITE, result)
                self.table_written(context, id(op), result, keys)
            case ir.StoreIndex(_, _, _, _, slot) if slot is not None:
                # a constructor filling the table it builds changes no table anything else can know of, and settle
                # drops the tables nothing reads with their constructors
                pass
            case ir.StoreIndex(owner, key, _, _):
                self.table_effects(context, EffectKind.TABLE_WRITE, owner)
                # what all() walks: a write by a key that can be a number
                if not isinstance(self.inputs.functions[function].constants.get(key), bytes) \
                        and self.inputs.numbers(function, key):
                    self.table_effects(context, EffectKind.ARRAY_WRITE, owner)
                self.table_written(context, id(op), owner, key)
            case ir.Append(owner, _, _, _):
                self.builtin_effects(function, "add", ir.Arguments((owner,)), self.own_targets(context))
                self.table_written(context, id(op), owner, frozenset({KeyClass.NUMBERS}))
            case ir.AppendResults(owner, _, _):
                self.table_effects(context, EffectKind.TABLE_WRITE, owner)
                self.table_effects(context, EffectKind.ARRAY_WRITE, owner)
                self.table_written(context, id(op), owner, frozenset({KeyClass.NUMBERS}))
            case ir.Random(_, owner):
                self.builtin_effects(function, "rnd", ir.Arguments((owner,)), self.own_targets(context))
            case ir.SetMetatable(_, owner, _):
                self.builtin_effects(function, "setmetatable", ir.Arguments((owner,)), self.own_targets(context))
                self.table_written(context, id(op), owner, frozenset({KeyClass.METATABLE}))
            case ir.IteratorState(_, kind, table):
                self.builtin_effects(function, kind.builtin, ir.Arguments((table,)), self.own_targets(context))
            case ir.IteratorNext(_, _, state, _, _, _):
                self.table_effects(context, EffectKind.TABLE_READ, state)

    def call_nodes(self, function: int, result: ir.Value, source: str) -> tuple[int, int]:
        """What function's call of result does to the tables passed through what it calls of source, its callees'
        or its builtins': those through function's parameters, and the others."""
        return (self.node("call parameter effects", source, function, result),
                self.node("call other effects", source, function, result))

    def own_call(self, context: "Context", result: ir.Value, call: OwnCall) -> None:
        function = context.function
        through, others = self.call_nodes(function, result, "callee")
        builtin_through, builtin_others = self.call_nodes(function, result, "builtin")
        made = self.node("call effects", function, result)
        own_through, own_others = self.own_targets(context)
        self.edges(through, own_through, made)
        self.edges(others, own_others, made)
        self.edges(builtin_through, own_through)
        self.edges(builtin_others, own_others)
        for name in call.builtins:
            # what the builtin does to the tables passed is the same in each context: the solve's tables of each
            # value are the function's
            done = self.builtins_done.setdefault((function, result), set())
            if name not in done:
                done.add(name)
                self.builtin_effects(function, name, call.arguments, (builtin_through, builtin_others))
            builtin = self.inputs.builtins[name]
            # one among a call's results could be any table the cart holds, which TableWrites takes as anything
            if not builtin.writes or not call.arguments.prefix:
                continue
            if name == "rawset":
                # rawset writes the one key its second argument names
                keys: ir.Value | frozenset[Key] = call.arguments.prefix[1] if len(call.arguments.prefix) > 1 \
                    else frozenset({KeyClass.ANY})
            else:
                keys = frozenset({KeyClass.NUMBERS if builtin.array_writes else KeyClass.ANY})
            self.table_written(context, (result, name), call.arguments.prefix[0], keys)

    def callees(self, caller: "Context", result: ir.Value, call: OwnCall, callees: frozenset["Context"]) -> None:
        """caller's call of result runs callees, whose effects and writes are the call's, its arguments for their
        parameters."""
        function = caller.function
        # what the callees do, joined once for every call running the same ones: a megamorphic call runs many
        for family in ("effects", "reaches", "older writes", "parameter effects"):
            joined = self.node("callees", family, callees)
            if self.once("callees", family, callees):
                for callee in callees:
                    self.edges(self.of(family, callee), joined)
            if family != "parameter effects":
                self.edges(joined, self.of(family, caller), self.node("call " + family, function, result))
                continue
            # what the callees do through their parameters, which the call's arguments then say the tables of: the
            # same in each context, which the call can find running different callees
            passed = self.node("callee parameter effects", function, result)
            self.edges(joined, passed)
            if self.once("passed from", function, result):
                through, others = self.call_nodes(function, result, "callee")
                self.mapped[passed] += [(through, _Passed(function, call.arguments, Part.THROUGH)),
                                        (others, _Passed(function, call.arguments, Part.OTHERS))]
        for callee in callees:
            # what each context writes through a parameter is joined over the function's contexts the calls entered
            if self.once("passed writes of", callee):
                for index in range(len(self.inputs.functions[callee.function].params)):
                    self.edges(self.of("passed writes", callee, index),
                               self.node("passed writes joined", callee.function, index))
            if call.arguments.tail is not None:
                # what the tail passes is anything the caller holds
                for index in range(len(call.arguments.prefix), len(self.inputs.functions[callee.function].params)):
                    self.edges(self.of("passed writes", callee, index), self.of("older writes", caller),
                               self.node("call older writes", function, result))
        called = self.called.get(callees)
        if called is None:
            called = self.called[callees] = frozenset(callee.function for callee in callees)
        self.passed_writes(caller, result, call, called)

    def passed_writes(self, caller: "Context", result: ir.Value, call: OwnCall, called: frozenset[int]) -> None:
        """What caller's call of result writes through the parameters of the functions of called."""
        function = caller.function
        # a parameter nothing is passed to is nil, which no write goes through
        for index in range(min(max(len(self.inputs.functions[callee].params) for callee in called),
                               len(call.arguments.prefix))):
            # what the functions write through the parameter, joined once for every call running the same ones
            joined = self.node("passed writes called", called, index)
            if self.once("passed writes called", called, index):
                for callee in called:
                    if index < len(self.inputs.functions[callee].params):
                        self.edges(self.node("passed writes joined", callee, index), joined)
            passed = self.node("call passed writes", function, result, index)
            self.edges(joined, passed)
            if not self.once("routes", caller, result, index):
                continue
            # the table written is the one passed, which can only have been built where the argument's are: what
            # each context of the caller passes there joined, as the solve gives the function's values, and what
            # each context of the callee writes there joined, as its record has it
            argument = call.arguments.prefix[index]
            written = self.node("written", function, ("call", result, index))
            if self.once("passed writes within", function, result, index):
                self.masked[passed].append((written, self.inputs.sites(function, argument)))
            self.edges(written, *self.routes(caller, argument))

    def build(self) -> None:
        for context, operations in self.inputs.ran.items():
            self.seed(self.of("reaches", context), self.item_bits((Running(context.function),)))
            for op in operations:
                self.operation(context, op)
        for (context, result), call in self.inputs.calls.items():
            self.own_call(context, result, call)
        for (caller, result), callees in self.inputs.entered.items():
            self.callees(caller, result, self.inputs.calls[caller, result], callees)

    def masks(self) -> list[list[tuple[int, int]]]:
        """Each masked edge's sites as the bits of the writes to them, now that every write is an item."""
        found: dict[frozenset[int], int] = {}
        result: list[list[tuple[int, int]]] = []
        for edges in self.masked:
            row = []
            for target, sites in edges:
                mask = found.get(sites)
                if mask is None:
                    mask = 0
                    for site in sites:
                        mask |= self.site_writes.get(site, 0)
                    found[sites] = mask
                row.append((target, mask))
            result.append(row)
        return result

    def components(self) -> list[list[int]]:
        """The strongly connected components of the nodes, each before those its nodes pass items to."""
        count = len(self.sets)
        successors = [list(self.plain[node]) + [target for target, _ in self.masked[node]]
                      + [target for target, _ in self.mapped[node]] for node in range(count)]
        index = [-1] * count
        low = [0] * count
        on_stack = [False] * count
        stack: list[int] = []
        found: list[list[int]] = []
        counter = 0
        for root in range(count):
            if index[root] != -1:
                continue
            work = [(root, 0)]
            index[root] = low[root] = counter
            counter += 1
            stack.append(root)
            on_stack[root] = True
            while work:
                node, position = work[-1]
                if position < len(successors[node]):
                    work[-1] = (node, position + 1)
                    target = successors[node][position]
                    if index[target] == -1:
                        index[target] = low[target] = counter
                        counter += 1
                        stack.append(target)
                        on_stack[target] = True
                        work.append((target, 0))
                    elif on_stack[target]:
                        low[node] = min(low[node], index[target])
                    continue
                work.pop()
                if work:
                    parent = work[-1][0]
                    low[parent] = min(low[parent], low[node])
                if low[node] != index[node]:
                    continue
                component = []
                while True:
                    member = stack.pop()
                    on_stack[member] = False
                    component.append(member)
                    if member == node:
                        break
                found.append(component)
        # Tarjan's order finishes a component after every one it reaches
        found.reverse()
        return found

    def propagate(self) -> EffectFlow:
        """Each node's items, passed on one component at a time: once a component's nodes have passed theirs on,
        only what the functions and calls are made of is kept of them."""
        masked = self.masks()
        sets = self.sets
        joined: dict[int, tuple[object, ...]] = {}
        for family, context, rest, node in self.context_nodes:
            if context in self.inputs.live:
                joined[node] = (family, context.function, *rest)
        kept = {node for key, node in self.ids.items()
                if key[0] in ("call effects", "call reaches", "call older writes", "written")}
        bits: dict[tuple[object, ...], int] = {}
        component_of = [0] * len(sets)
        components = self.components()
        for number, component in enumerate(components):
            for node in component:
                component_of[node] = number
        for number, component in enumerate(components):
            delta = {node: sets[node] for node in component if sets[node]}
            pending = list(delta)
            while pending:
                node = pending.pop()
                new = delta.pop(node, 0)
                if not new:
                    continue
                outgoing = [(target, new) for target in self.plain[node]]
                outgoing += [(target, new & mask) for target, mask in masked[node]]
                outgoing += [(target, self.passed(passed, new)) for target, passed in self.mapped[node]]
                for target, found in outgoing:
                    if not found:
                        continue
                    if component_of[target] != number:
                        # a later component's node passes on all it holds once its component's turn comes
                        sets[target] |= found
                        continue
                    gained = found & ~sets[target]
                    if not gained:
                        continue
                    sets[target] |= gained
                    if target not in delta:
                        pending.append(target)
                    delta[target] = delta.get(target, 0) | gained
            for node in component:
                key = joined.get(node)
                if key is not None:
                    bits[key] = bits.get(key, 0) | sets[node]
                if node in kept:
                    bits[self.keys[node]] = sets[node]
                sets[node] = 0
        return EffectFlow(self.items, {key: found for key, found in bits.items() if found})


def solve_effects(inputs: EffectInputs) -> EffectFlow:
    """What each function and each call does, its callees' effects included, joined over the function's
    contexts."""
    stratum = _Stratum(inputs)
    stratum.build()
    return stratum.propagate()
