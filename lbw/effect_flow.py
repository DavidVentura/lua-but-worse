"""What each context of the solve does to globals, captured variables and tables, and what it writes, its callees'
included, followed in the solve (EffectGraph) as it reaches each operation of a context and each context a call
enters: the forwarding of fields in the solve asks what each call can write as the solve finds it.

Each context's own items come from the operations the solve runs in it, on the tables the solve finds there. A call's
callees pass theirs on to it. What a callee writes through a parameter is joined over the contexts its calls entered,
and each call takes only the writes to the sites of the tables it passes there."""
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, AbstractSet, Callable, Collection, Iterable, Optional

from . import ir, p8scii
from .effect_facts import (UNKNOWN_TABLE, CapturedTable, EffectItem, EffectKind, EscapedTables, FreshTable, GlobalTable,
                           Key, KeyClass, Origins, Parameter, Reached, TableOrigin, WriteItem, builtin_tables,
                           folded_keys, is_origin, reached_origin)
from .resolve import GlobalRef, LocalRef, UpvalueRef, Var

if TYPE_CHECKING:
    from .nodes import Context, NodeId
    from .valueflow import AbstractValue, Batch, _Solver

# the site of a write: a table's constructor, or every escaped table at once
WrittenSite = int | EscapedTables


@dataclass(frozen=True)
class Running:
    """The code of a function a context runs, whose effects the solve doesn't follow are the context's too."""
    function: int


FlowItem = EffectItem | WriteItem | Running
# what the nodes of the effect graph hold: the items, and where the tables of values come from
GraphItem = FlowItem | TableOrigin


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
class EffectFlow:
    """The effect graph's items by function, by call and by a call's argument, each the bits of items."""
    items: list[GraphItem]
    bits: dict[tuple[object, ...], int]
    # the sites of the escaped tables, which a write to EscapedTables.ALL writes each of
    escaped: frozenset[int] = frozenset()

    def get(self, *key: object) -> int:
        return self.bits.get(key, 0)

    def members(self, bits: int) -> list[GraphItem]:
        return [self.items[index] for index in bit_indices(bits)]


def bit_indices(bits: int) -> list[int]:
    """The indices of the bits set in bits, lowest first."""
    # the items' universe is large and a set of them can hold many: taking the lowest bit off one at a time copies
    # the whole set again for each, and looking at each digit in turn looks at the whole universe
    digits = bin(bits)[:1:-1]
    found = []
    position = digits.find("1")
    while position >= 0:
        found.append(position)
        position = digits.find("1", position + 1)
    return found


@dataclass(frozen=True)
class _Passed:
    """What a callee does to the tables passed through its parameters, as a call of function's passing arguments
    does it: those through the caller's own parameters, or the others."""
    function: int
    arguments: ir.Arguments
    part: Part




@dataclass(eq=False)
class _Mask:
    """What target takes of the writes source holds: those to the sites of the tables a value holds, which grow,
    and once the value holds the bit of the escaped tables, those to any escaped table. A write through the bit is
    one to each escaped table among the sites, as a write to each of them was."""
    source: int
    target: int
    sites: set[int] = field(default_factory=set)
    escaped: bool = False


class _ItemGraph:
    """Nodes holding sets of items, as bits of an index of their own, which pass what they gain along their edges and
    tell their watchers of it. The items are apart from the solve's values: a set of items numbered among the values
    the solve has met by then would be as wide as all of them. The nodes of a cycle of plain edges hold the same
    items, so each run makes such a cycle one node first."""

    def __init__(self) -> None:
        self.ids: dict[tuple[object, ...], int] = {}
        self.keys: list[tuple[object, ...]] = []
        self.sets: list[int] = []
        self.delta: list[int] = []
        self.representative: list[int] = []
        self.edges: list[Optional[set[int]]] = []
        self.watchers: list[Optional[list[Callable[[frozenset[object]], None]]]] = []
        # by node, what takes what it gains of the writes to some sites
        self.masks: list[Optional[list[_Mask]]] = []
        self.index: dict[object, int] = {}
        self.items: list[GraphItem] = []
        # by site, the bits of the writes to it
        self.site_writes: dict[WrittenSite, int] = {}
        # by site and key, the index of the write to it
        self.write_index: dict[WrittenSite, dict[Key, int]] = {}
        # by the sites and keys write_bits was asked, what it gave
        self.asked_writes: dict[tuple[frozenset[WrittenSite], frozenset[Key]], int] = {}
        # the constructors of the escaped tables, as the solve tells them once a write is through their bit, and the
        # bits of the writes to them
        self.escaped: set[int] = set()
        self.escaped_writes = 0
        # by site, the masks whose value holds its tables, and the masks whose value holds the escaped tables' bit:
        # what a site escaping changes of what they take
        self.site_masks: dict[int, list[_Mask]] = {}
        self.escaped_masks: list[_Mask] = []
        self.pending: list[int] = []
        self.reactions: list[tuple[Callable[[frozenset[object]], None], int]] = []
        # by what a node's key names second, its context where it has one, the nodes to clear when it retires
        self.owned: dict[object, list[int]] = {}
        # the representatives of nodes made one, whose sets hold what other nodes than a retired context's gave
        self.merged: set[int] = set()

    def node(self, key: tuple[object, ...]) -> int:
        found = self.ids.get(key)
        if found is not None:
            return found
        found = self.ids[key] = len(self.keys)
        self.keys.append(key)
        self.sets.append(0)
        self.delta.append(0)
        self.representative.append(found)
        self.edges.append(None)
        self.watchers.append(None)
        self.masks.append(None)
        self.owned.setdefault(key[1], []).append(found)
        return found

    def find(self, node: int) -> int:
        representative = self.representative
        while (parent := representative[node]) != node:
            representative[node] = node = representative[parent]
        return node

    def bits(self, items: Iterable[GraphItem]) -> int:
        result = 0
        for item in items:
            result |= 1 << self.item_index(item)
        return result

    def item_index(self, item: GraphItem) -> int:
        index = self.index.get(item)
        if index is None:
            index = self.index[item] = len(self.items)
            self.items.append(item)
            if isinstance(item, WriteItem):
                self.site_writes[item.site] = self.site_writes.get(item.site, 0) | 1 << index
                if item.site in self.escaped:
                    self.escaped_writes |= 1 << index
        return index

    def write_bits(self, sites: Collection[WrittenSite], keys: Collection[Key]) -> int:
        """The bits of the writes to each of sites under each of keys, found by site and key rather than by a
        WriteItem made and hashed for each pair, as a node can gain one for each pair of many sites and keys at once.
        Each is found once: the writes of many operations to the escaped tables ask the same sites and keys."""
        asked = (frozenset(sites), frozenset(keys))
        found = self.asked_writes.get(asked)
        if found is None:
            # in the order asked, which numbers the writes met first
            found = self.asked_writes[asked] = self.pairs_bits(sites, keys)
        return found

    def pairs_bits(self, sites: Iterable[WrittenSite], keys: Collection[Key]) -> int:
        """write_bits, found pair by pair."""
        indices: list[int] = []
        for site in sites:
            by_key = self.write_index.get(site)
            if by_key is None:
                by_key = self.write_index[site] = {}
            for key in keys:
                index = by_key.get(key)
                if index is None:
                    index = by_key[key] = self.item_index(WriteItem(site, key))
                indices.append(index)
        if len(indices) < 8:
            result = 0
            for index in indices:
                result |= 1 << index
            return result
        # a shift and an or per index would each make a new int as wide as the result
        bitmap = bytearray((max(indices) >> 3) + 1)
        for index in indices:
            bitmap[index >> 3] |= 1 << (index & 7)
        return int.from_bytes(bitmap, "little")

    def decode(self, bits: int) -> frozenset[object]:
        return frozenset(self.items[index] for index in bit_indices(bits))

    def held_bits(self, node: int) -> int:
        return self.sets[self.find(node)]

    def held(self, node: int) -> frozenset[object]:
        return self.decode(self.held_bits(node))

    def add_bits(self, node: int, bits: int) -> None:
        node = self.find(node)
        new = bits & ~self.sets[node]
        if not new:
            return
        self.sets[node] |= new
        if not self.delta[node]:
            self.pending.append(node)
        self.delta[node] |= new

    def edge(self, source: int, target: int) -> None:
        source, target = self.find(source), self.find(target)
        if source == target:
            return
        targets = self.edges[source]
        if targets is None:
            targets = self.edges[source] = set()
        elif target in targets:
            return
        targets.add(target)
        self.add_bits(target, self.sets[source])

    def watch(self, node: int, react: Callable[[frozenset[object]], None]) -> None:
        """Calls react with what node holds now, and again with every item it gains."""
        node = self.find(node)
        watchers = self.watchers[node]
        if watchers is None:
            watchers = self.watchers[node] = []
        watchers.append(react)
        if self.sets[node]:
            self.reactions.append((react, self.sets[node]))

    def masked(self, source: int, target: int) -> _Mask:
        """target takes what source holds of the writes to the sites mask_sites tells the mask, none at first."""
        mask = _Mask(source, target)
        source = self.find(source)
        masks = self.masks[source]
        if masks is None:
            masks = self.masks[source] = []
        masks.append(mask)
        return mask

    def mask_sites(self, mask: _Mask, sites: Collection[WrittenSite]) -> None:
        """mask's value holds the tables of sites as well, or the escaped tables' bit if they hold EscapedTables.ALL."""
        held = self.sets[self.find(mask.source)]
        if EscapedTables.ALL in sites and not mask.escaped:
            mask.escaped = True
            self.escaped_masks.append(mask)
            self.add_bits(mask.target, held & (self.site_writes.get(EscapedTables.ALL, 0) | self.escaped_writes))
        new = {site for site in sites if not isinstance(site, EscapedTables) and site not in mask.sites}
        if not new:
            return
        mask.sites.update(new)
        for site in new:
            self.site_masks.setdefault(site, []).append(mask)
        self.add_bits(mask.target, held & self.mask(new) | self.escaped_through(held, new & self.escaped))

    def through(self, mask: _Mask, bits: int) -> int:
        """What mask's target takes of bits."""
        found = bits & self.mask(mask.sites)
        if mask.escaped:
            found |= bits & (self.site_writes.get(EscapedTables.ALL, 0) | self.escaped_writes)
        if bits & self.site_writes.get(EscapedTables.ALL, 0):
            found |= self.escaped_through(bits, mask.sites & self.escaped)
        return found

    def escaped_through(self, bits: int, sites: set[int]) -> int:
        """The writes to each of sites, escaped ones, that the writes among bits through the escaped tables' bit
        are."""
        through = bits & self.site_writes.get(EscapedTables.ALL, 0)
        if not through or not sites:
            return 0
        keys = frozenset(item.key for index in bit_indices(through)
                         if isinstance(item := self.items[index], WriteItem))
        return self.write_bits(sites, keys)

    def escape(self, sites: frozenset[int]) -> None:
        """The tables of sites escaped: a write through the escaped tables' bit is one to them too, and a write to
        them one to what holds the bit."""
        new = sites - self.escaped
        if not new:
            return
        self.escaped.update(new)
        gained = self.mask(new)
        self.escaped_writes |= gained
        if gained:
            for mask in self.escaped_masks:
                self.add_bits(mask.target, self.sets[self.find(mask.source)] & gained)
        if not self.site_writes.get(EscapedTables.ALL, 0):
            return
        for site in new:
            for mask in self.site_masks.get(site, ()):
                self.add_bits(mask.target, self.escaped_through(self.sets[self.find(mask.source)], {site}))

    def mask(self, sites: Iterable[int]) -> int:
        found = 0
        for site in sites:
            found |= self.site_writes.get(site, 0)
        return found

    def retire(self, owner: object) -> None:
        """Clears the nodes of a context the solve no longer keeps, which pass nothing on from then."""
        for node in self.owned.get(owner, ()):
            if self.representative[node] != node or node in self.merged:
                continue
            self.edges[node] = None
            self.watchers[node] = None
            self.masks[node] = None
            self.sets[node] = 0
            self.delta[node] = 0

    def busy(self) -> bool:
        return bool(self.pending or self.reactions)

    def run(self) -> None:
        """Passes on what the nodes gained until nothing more is."""
        while self.pending or self.reactions:
            if self.reactions:
                reactions, self.reactions = self.reactions, []
                for react, bits in reactions:
                    react(self.decode(bits))
                continue
            roots = [node for node in self.pending if self.representative[node] == node and self.delta[node]]
            self.pending = []
            for component in self.components(roots, self.plain_targets):
                if len(component) > 1:
                    self.merge(component)
            roots = [node for node in roots + self.pending if self.representative[node] == node and self.delta[node]]
            self.pending = []
            # a component at a time, each after those passing it items: a node then passes on in one go what it
            # gains from all the nodes before it
            for component in self.components(roots, self.targets):
                waiting = [node for node in component if self.delta[node]]
                while waiting:
                    node = waiting.pop()
                    new, self.delta[node] = self.delta[node], 0
                    if not new:
                        continue
                    self.pass_on(node, new)
                    if len(component) > 1:
                        waiting.extend(node for node in component if self.delta[node])
            self.pending = [node for node in self.pending if self.delta[node]]

    def pass_on(self, node: int, new: int) -> None:
        for target in self.edges[node] or ():
            self.add_bits(target, new)
        for mask in self.masks[node] or ():
            self.add_bits(mask.target, self.through(mask, new))
        for react in self.watchers[node] or ():
            self.reactions.append((react, new))

    def merge(self, component: list[int]) -> None:
        """Makes the nodes of a cycle of plain edges one, which passes on what each of them hadn't yet."""
        held = 0
        for node in component:
            held |= self.sets[node]
        head = min(component)
        members = set(component)
        edges: set[int] = set()
        masks: list[_Mask] = []
        watchers: list[Callable[[frozenset[object]], None]] = []
        for node in component:
            # what the others held, which node's edges and watchers haven't passed on
            unseen = held & ~(self.sets[node] & ~self.delta[node])
            for target in self.edges[node] or ():
                target = self.find(target)
                if target not in members:
                    edges.add(target)
                    self.add_bits(target, unseen)
            for mask in self.masks[node] or ():
                if self.find(mask.target) not in members:
                    self.add_bits(mask.target, self.through(mask, unseen))
            masks.extend(self.masks[node] or ())
            for react in self.watchers[node] or ():
                if unseen:
                    self.reactions.append((react, unseen))
            watchers.extend(self.watchers[node] or ())
            self.representative[node] = head
            self.edges[node] = self.masks[node] = self.watchers[node] = None
            self.sets[node] = self.delta[node] = 0
        self.sets[head] = held
        self.delta[head] = 0
        self.edges[head] = edges
        self.masks[head] = masks
        self.watchers[head] = watchers
        self.merged.add(head)

    def plain_targets(self, node: int) -> list[int]:
        return [self.find(target) for target in self.edges[node] or ()]

    def targets(self, node: int) -> list[int]:
        return [*self.plain_targets(node), *(self.find(mask.target) for mask in self.masks[node] or ())]

    def components(self, roots: list[int], targets: Callable[[int], list[int]]) -> list[list[int]]:
        """The strongly connected components of the nodes roots reach along targets, each after every one with an
        edge into it."""
        index: dict[int, int] = {}
        low: dict[int, int] = {}
        stack: list[int] = []
        on_stack: set[int] = set()
        found: list[list[int]] = []
        for root in roots:
            if root in index:
                continue
            index[root] = low[root] = len(index)
            stack.append(root)
            on_stack.add(root)
            walk = [(root, iter(targets(root)))]
            while walk:
                node, rest = walk[-1]
                advanced = False
                for target in rest:
                    if target not in index:
                        index[target] = low[target] = len(index)
                        stack.append(target)
                        on_stack.add(target)
                        walk.append((target, iter(targets(target))))
                        advanced = True
                        break
                    if target in on_stack:
                        low[node] = min(low[node], index[target])
                if advanced:
                    continue
                walk.pop()
                if walk:
                    parent = walk[-1][0]
                    low[parent] = min(low[parent], low[node])
                if low[node] != index[node]:
                    continue
                component = []
                while True:
                    member = stack.pop()
                    on_stack.discard(member)
                    component.append(member)
                    if member == node:
                        break
                found.append(component)
        found.reverse()
        return found


# the families of a context's nodes, joined by function over the contexts the solve keeps, and of a call's, by its
# function and result, which the passes after the solve read (EffectFlow)
CONTEXT_FAMILIES = ("parameter effects", "passed writes")
CALL_FAMILIES = ("written",)
# a context's effects, what it reaches and its writes to older tables pass to each caller the same way, so one node
# holds all three, and one a call's; each item's kind tells which family it is of
OUTWARD = "outward"
CALL_OUTWARD = "call outward"
OUTWARD_FAMILIES = {EffectItem: "effects", Running: "reaches", WriteItem: "older writes"}


class _Call:
    """The nodes of a function's call, and those of what its callees write through each parameter, made as the solve
    finds a callee with the parameter."""

    def __init__(self, graph: "EffectGraph", function: int, result: ir.Value, arguments: ir.Arguments, outward: int,
                 passed: int):
        self.graph, self.function, self.result, self.arguments = graph, function, result, arguments
        self.outward, self.passed = outward, passed
        self.written_nodes: dict[int, tuple[int, int]] = {}

    def passed_writes(self, index: int) -> int:
        return self.nodes(index)[0]

    def written(self, index: int) -> int:
        return self.nodes(index)[1]

    def nodes(self, index: int) -> tuple[int, int]:
        found = self.written_nodes.get(index)
        if found is not None:
            return found
        graph = self.graph
        passed = graph.node("call passed writes", self.function, self.result, index)
        written = graph.node("written", self.function, ("call", self.result, index))
        # the table written is the one passed, which can only have been built where the argument's are: what each
        # context of the caller passes there joined, as the solve gives the function's values, and what each context
        # of the callee writes there joined, as its record has it
        graph.masked(passed, graph.value(self.function, self.arguments.prefix[index]), written)
        found = self.written_nodes[index] = passed, written
        return found


@dataclass(frozen=True)
class _BuiltinWrites:
    """What a builtin does to the tables a call passes it, by the parameter each is passed at, and whether it writes
    the key its second argument names (rawset) rather than any key or any number: builtins alike in it do alike to a
    call's tables, so a call of many of them does it once for each kind of them."""
    table_writes: Origins
    array_writes: Origins
    by_key: bool


class _EscapedCall:
    """The one call of the escaped functions and builtins (valueflow.Escaped) that every call whose callees hold the
    bit of them makes: what they do is joined here once, as they escape, and each such call takes it as it would
    take each one's, by the arguments it passes."""

    def __init__(self, graph: "EffectGraph") -> None:
        self.outward = graph.node("escaped outward", None)
        self.passed = graph.node("escaped parameter effects", None)
        # the merged contexts of the escaped functions, the ones the escaped call entered once a call entered it, and
        # the most parameters one of those has
        self.contexts: list["Context"] = []
        self.entered: list["Context"] = []
        self.params = 0
        # by how many arguments a call passes before its tail, the node of what the escaped functions write through
        # the parameters past those
        self.tails: dict[int, int] = {}
        # the merged calls entering the escaped functions, which the escaped call follows once the first does
        self.entering: list[tuple["Context", ir.Value, ir.Arguments]] = []
        # what the escaped builtins do to the tables passed them, and the calls of them
        self.builtins: list[_BuiltinWrites] = []
        self.calling: list[tuple["Context", ir.Value, ir.Arguments]] = []
        # whether it follows what escapes, which it does once a call first makes it
        self.following = False


class EffectGraph:
    """What each context writes to globals, captured variables and tables, as nodes of an item graph the solve runs
    once the rest of it is at rest: each operation a context runs gives its own as the solve reaches it, and each
    call takes its callees' as it enters their contexts. A node's key is its family, then the context or the call's
    function, so the solve retires a context's nodes with it."""

    def __init__(self, solver: "_Solver", globals_site: int, site: Callable[["AbstractValue"], Optional[int]],
                 key: Callable[["AbstractValue"], Key], number: Callable[["AbstractValue"], bool],
                 builtin: Callable[["AbstractValue"], Optional[str]],
                 function: Callable[["AbstractValue"], Optional[int]]):
        """site gives the constructor of the table a value is, or None for any other value; key the key a write by
        a key holding the value writes under; number whether the value is a number; builtin the name of the builtin
        a value is, if it is one; function the cart function a value is, if it is one."""
        self.solver, self.globals_site, self.site, self.key = solver, globals_site, site, key
        self.graph = _ItemGraph()
        self.calls: dict[tuple[int, ir.Value], _Call] = {}
        self.joined_contexts: set["Context"] = set()
        self.joined_calls: set[tuple[_Call, int]] = set()
        # by context and call, how many of its arguments' writes go where their origins say
        self.routed: dict[tuple["Context", ir.Value], int] = {}
        self.number, self.builtin, self.function = number, builtin, function
        # by node of what a value holds, what waits for it to hold a table
        self.waiting: dict["NodeId", Optional[list[Callable[[], None]]]] = {}
        self.writes_of: dict[str, _BuiltinWrites] = {}
        self.escaped = _EscapedCall(self)
        # whether the graph is told the escaped tables, which it is once a write is through their bit
        self.escapes_followed = False

    def node(self, family: str, *rest: object) -> int:
        return self.graph.node((family, *rest))

    def value(self, function: int, value: ir.Value) -> "NodeId":
        return self.solver.function_value(function, value)

    def items(self, items: Iterable[GraphItem]) -> int:
        return self.graph.bits(items)

    def origins(self, function: int, value: ir.Value) -> int:
        """The node of where the tables of function's value come from, as the operations the solve reaches say."""
        return self.node("origins", function, value)

    def origin_rule(self, function: int, op: ir.Operation[ir.Solved]) -> None:
        """Where op's results' tables come from (effect_facts.table_origins), the first time a context reaches it."""
        if not self.solver.once(("fx origin rule", function, id(op))):
            return
        edge, add = self.graph.edge, self.graph.add_bits

        def put(result: ir.Value, origin: TableOrigin) -> None:
            add(self.origins(function, result), self.items((origin,)))
        match op:
            case ir.Load(result, GlobalRef() as binding):
                put(result, GlobalTable(binding))
            case ir.Load(result, UpvalueRef(var)):
                put(result, CapturedTable(var))
            case ir.Load(result, LocalRef(var) as binding):
                edge(self.node("local origins", function, binding), self.origins(function, result))
                # a closure sharing the variable can have stored any table in it
                if var.boxed:
                    put(result, UNKNOWN_TABLE)
            case ir.Load(result, ir.Cell() as cell):
                edge(self.node("local origins", function, cell), self.origins(function, result))
            case ir.Store(LocalRef() | ir.Cell() as binding, value):
                edge(self.origins(function, value), self.node("local origins", function, binding))
            case ir.Allocate(result, source, _):
                put(result, FreshTable(source.expression))
            case ir.LoadIndex(result, owner, _, _):
                # a field of a table is put down to the table itself; a field of a fresh one could be anything
                target = self.origins(function, result)
                self.graph.watch(self.origins(function, owner), lambda origins: add(target, self.items(
                    reached_origin(origin) for origin in origins if is_origin(origin))))
            case ir.Alias(result, value) | ir.SetMetatable(result, value, _) | ir.Pick(result, value, 0):
                edge(self.origins(function, value), self.origins(function, result))
            case ir.Call(result, ir.Builtin(name), _, source) if self.solver.facts[name].fresh:
                # as the constructor the call becomes where it folds (valueflow._folded_calls)
                put(result, FreshTable(source.expression))
            case ir.Pick(result, _, _) | ir.Call(result, _, _, _) | ir.Variadic(result) | ir.Random(result, _) \
                    | ir.Compute(result, _, _) | ir.IterationStep(result):
                put(result, UNKNOWN_TABLE)

    def edge_taken(self, function: int, predecessor: int, block: ir.Block[ir.Solved]) -> None:
        """Some context of function takes the edge from predecessor into block, so the tables of its phis can come
        from what the edge brings: compiling drops the edges no context takes, and a phi's tables are only those
        of the edges kept."""
        if not self.solver.once(("fx edge taken", function, predecessor, block.index)):
            return
        for op in block.operations:
            if not isinstance(op, ir.Phi):
                continue
            for source, value in op.incoming:
                if source == predecessor:
                    self.graph.edge(self.origins(function, value), self.origins(function, op.result))

    def origin_effects(self, function: int, value: ir.Value, kind: EffectKind, depth: Depth) -> tuple[int, int]:
        """The nodes of the effects of kind on the tables of value, or on those reached through their fields: those
        through function's parameters, and the others."""
        through = self.node("origin effects", function, value, kind, depth, Part.THROUGH)
        others = self.node("origin effects", function, value, kind, depth, Part.OTHERS)
        if self.solver.once(("fx origin effects", function, value, kind, depth)):
            def gained(origins: frozenset[object]) -> None:
                # a table the call made itself is no table its callers knew of before it, which is all the passes
                # after the solve ask of writes; such a table that nothing observes isn't even built
                items = [EffectItem(kind, target) for origin in origins if is_origin(origin)
                         if not isinstance(target := reached_origin(origin) if depth == Depth.FIELDS else origin,
                                           FreshTable)]
                self.graph.add_bits(through, self.items(item for item in items if item.through_parameter()))
                self.graph.add_bits(others, self.items(item for item in items if not item.through_parameter()))
            self.graph.watch(self.origins(function, value), gained)
        return through, others

    def passed_effects(self, function: int, arguments: ir.Arguments, kind: EffectKind, origin: Parameter | Reached,
                       targets: tuple[int, int]) -> None:
        """targets take what a callee does of kind to the tables passed at origin's parameter, or reached through
        them, as a call of function's passing arguments does it (passed_origins): those through function's
        parameters, and the others."""
        if origin.index >= len(arguments.prefix):
            if arguments.tail is not None:
                self.graph.add_bits(targets[1], self.items((EffectItem(kind, UNKNOWN_TABLE),)))
            return
        argument = arguments.prefix[origin.index]

        def take() -> None:
            # what the caller built holds tables older than it, so through its fields it is no longer fresh
            found = self.origin_effects(function, argument, kind,
                                        Depth.FIELDS if isinstance(origin, Reached) else Depth.TABLE)
            for source, target in zip(found, targets):
                self.graph.edge(source, target)
        self.when_table(function, argument, take)

    def passed(self, passed: _Passed, items: Iterable[object], target: int) -> None:
        """target takes the items a call has of a callee's items through its parameters."""
        for item in items:
            assert isinstance(item, EffectItem) and isinstance(item.target, (Parameter, Reached)), item
            if not self.solver.once(("fx passed", passed, item)):
                continue
            # the part of a callee's item it isn't goes nowhere
            ignored = self.node("passed elsewhere", passed.function)
            targets = (target, ignored) if passed.part == Part.THROUGH else (ignored, target)
            self.passed_effects(passed.function, passed.arguments, item.kind, item.target, targets)

    def when_table(self, function: int, value: ir.Value, then: Callable[[], None]) -> None:
        """Calls then once the value holds a table in some context: the effects on the tables of a value that can't
        be one are on none, as compiling makes it the constant it is (known.settle)."""
        node = self.value(function, value)
        waiting = self.waiting.get(node, [])
        if waiting is None:
            then()
            return
        waiting.append(then)
        if node in self.waiting:
            return
        self.waiting[node] = waiting

        def gained(values: frozenset["AbstractValue"]) -> None:
            if self.waiting[node] is None or not any(self.site(value) is not None for value in values):
                return
            found = self.waiting[node]
            self.waiting[node] = None
            assert found is not None
            for each in found:
                each()
        self.solver.watch(node, gained)

    def sites(self, node: "NodeId", react: Callable[[frozenset[WrittenSite]], None]) -> None:
        """Tells react of the sites of the tables node holds, as it gains them, and of EscapedTables.ALL once it
        holds the bit of the escaped tables, which stands for each of them."""
        found: set[WrittenSite] = set()

        def gained(batch: "Batch") -> None:
            sites: frozenset[WrittenSite] = frozenset({batch}) if isinstance(batch, EscapedTables) else batch
            new = sites - found
            if not new:
                return
            if EscapedTables.ALL in new:
                self.follow_escapes()
            found.update(new)
            react(new)
        self.solver.each_constructor_batch(node, gained)

    def escaped_sites(self) -> AbstractSet[int]:
        """The constructors of the escaped tables, as far as a write through their bit is told them: all of them once
        there is such a write."""
        return self.graph.escaped

    def follow_escapes(self) -> None:
        """Tells the graph each table that escapes, which a write through the escaped tables' bit writes."""
        if self.escapes_followed:
            return
        self.escapes_followed = True
        self.solver.each_escaped_constructor(self.graph.escape)

    def written(self, function: int, marker: object, table: ir.Value, keys: ir.Value | frozenset[Key]) -> int:
        """The node of the writes of function's operation of marker to the tables of table under keys, or the keys a
        key value can be, as the solve finds them in any context."""
        node = self.node("op writes", function, marker)
        if not self.solver.once(("fx op writes", function, marker)):
            return node
        if isinstance(keys, ir.Value):
            constant = self.solver.functions[function].constants.get(keys)
            if isinstance(constant, (bytes, int)) and not isinstance(constant, bool):
                keys = frozenset({constant})
        sites: set[WrittenSite] = set()
        found_keys: set[Key] = set()

        def add(new_sites: Collection[WrittenSite], new_keys: Collection[Key]) -> None:
            self.graph.add_bits(node, self.graph.write_bits(new_sites, new_keys))

        def gained_sites(new: frozenset[WrittenSite]) -> None:
            sites.update(new)
            add(new, found_keys)
        if isinstance(keys, frozenset):
            found_keys.update(keys)
        else:
            def gained_keys(values: frozenset["AbstractValue"]) -> None:
                new = {self.key(value) for value in values} - found_keys
                if new:
                    found_keys.update(new)
                    add(sites, new)
            self.solver.watch(self.value(function, keys), gained_keys)
        self.sites(self.value(function, table), gained_sites)
        return node

    def routes(self, context: "Context", table: ir.Value, writes: int) -> None:
        """Where context's writes, of node writes, to the tables of table go, as their origins say: to the writes of
        the tables its callers hold, and to those of each parameter's."""
        # a table built during the call didn't exist before it, so nothing a caller knows can be one; a parameter's
        # table is exactly the one passed, which the caller tells apart by what it passes
        def gained(origins: frozenset[object]) -> None:
            for origin in origins:
                if isinstance(origin, Parameter):
                    self.graph.edge(writes, self.node("passed writes", context, origin.index))
                elif is_origin(origin) and not isinstance(origin, FreshTable):
                    self.graph.edge(writes, self.node(OUTWARD, context))
        self.graph.watch(self.origins(context.function, table), gained)

    def table_written(self, context: "Context", marker: object, table: ir.Value, keys: ir.Value | frozenset[Key]) -> None:
        self.routes(context, table, self.written(context.function, marker, table, keys))

    def table_effects(self, context: "Context", kind: EffectKind, table: ir.Value) -> None:
        def take() -> None:
            through, others = self.origin_effects(context.function, table, kind, Depth.TABLE)
            self.graph.edge(through, self.node("parameter effects", context))
            self.graph.edge(others, self.node(OUTWARD, context))
        self.when_table(context.function, table, take)

    def effects(self, context: "Context", kind: EffectKind, targets: Iterable[GlobalRef | Var]) -> None:
        self.graph.add_bits(self.node(OUTWARD, context), self.items(EffectItem(kind, target) for target in targets))

    def builtin_writes(self, name: str) -> _BuiltinWrites:
        found = self.writes_of.get(name)
        if found is None:
            tables = builtin_tables(self.solver.facts[name])
            found = self.writes_of[name] = _BuiltinWrites(tables.table_writes, tables.array_writes, name == "rawset")
        return found

    def builtin_effects(self, function: int, writes: _BuiltinWrites, arguments: ir.Arguments,
                        targets: tuple[int, int]) -> None:
        """What a builtin doing writes called with arguments does to the tables they hold, which targets take: those
        through function's parameters, and the others."""
        for kind, origins in ((EffectKind.TABLE_WRITE, writes.table_writes),
                              (EffectKind.ARRAY_WRITE, writes.array_writes)):
            for origin in origins:
                assert isinstance(origin, Parameter)
                self.passed_effects(function, arguments, kind, origin, targets)

    def own_targets(self, context: "Context") -> tuple[int, int]:
        return self.node("parameter effects", context), self.node(OUTWARD, context)

    def running(self, context: "Context") -> None:
        """context runs its function's code, whose effects the solve doesn't follow are its own too."""
        self.graph.add_bits(self.node(OUTWARD, context), self.items((Running(context.function),)))
        function = context.function
        if self.solver.once(("fx parameters", function)):
            for index, binding in enumerate(self.solver.functions[function].params):
                self.graph.add_bits(self.node("local origins", function, binding), self.items((Parameter(index),)))

    def operation(self, context: "Context", op: ir.Operation[ir.Solved]) -> None:
        """What op writes to captured variables, globals and tables, which each call of context does too."""
        function = context.function
        self.origin_rule(function, op)
        match op:
            case ir.Store(GlobalRef(name) as binding, _):
                self.effects(context, EffectKind.GLOBAL_WRITE, (binding,))
                # the globals are the global table's fields, which a read through an __index chain can find
                self.graph.add_bits(self.node(OUTWARD, context),
                                     self.items((WriteItem(self.globals_site, p8scii.encode(name)),)))
            case ir.Store(UpvalueRef(var), _):
                self.effects(context, EffectKind.CAPTURED_WRITE, (var,))
            case ir.Store(LocalRef(var), _) if var.boxed:
                self.effects(context, EffectKind.CAPTURED_WRITE, (var,))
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
                if not isinstance(self.solver.functions[function].constants.get(key), bytes):
                    def numbers(values: frozenset["AbstractValue"]) -> None:
                        if any(map(self.number, values)) and self.solver.once(("fx array write", context, id(op))):
                            self.table_effects(context, EffectKind.ARRAY_WRITE, owner)
                    self.solver.watch(self.value(function, key), numbers)
                self.table_written(context, id(op), owner, key)
            case ir.Append(owner, _, _, _):
                self.builtin_effects(function, self.builtin_writes("add"), ir.Arguments((owner,)),
                                     self.own_targets(context))
                self.table_written(context, id(op), owner, frozenset({KeyClass.NUMBERS}))
            case ir.AppendResults(owner, _, _):
                self.table_effects(context, EffectKind.TABLE_WRITE, owner)
                self.table_effects(context, EffectKind.ARRAY_WRITE, owner)
                self.table_written(context, id(op), owner, frozenset({KeyClass.NUMBERS}))
            case ir.Random(_, owner):
                self.builtin_effects(function, self.builtin_writes("rnd"), ir.Arguments((owner,)),
                                     self.own_targets(context))
            case ir.SetMetatable(_, owner, _):
                self.builtin_effects(function, self.builtin_writes("setmetatable"), ir.Arguments((owner,)),
                                     self.own_targets(context))
                self.table_written(context, id(op), owner, frozenset({KeyClass.METATABLE}))

    def call_nodes(self, function: int, result: ir.Value, source: str) -> tuple[int, int]:
        """What function's call of result does to the tables passed through what it calls of source, its callees'
        or its builtins': those through function's parameters, and the others."""
        return (self.node("call parameter effects", function, result, source),
                self.node("call other effects", function, result, source))

    def own_call(self, context: "Context", result: ir.Value, arguments: ir.Arguments, builtin: Optional[str],
                 callees: Optional["NodeId"]) -> None:
        """context runs a call or operator of result passing arguments, which calls builtin, or what the node
        callees holds."""
        function = context.function
        through, others = self.call_nodes(function, result, "callee")
        builtin_through, builtin_others = self.call_nodes(function, result, "builtin")
        made = self.node(CALL_OUTWARD, function, result)
        own_through, own_others = self.own_targets(context)
        for source, targets in ((through, (own_through, made)), (others, (own_others, made)),
                                (builtin_through, (own_through,)), (builtin_others, (own_others,))):
            for target in targets:
                self.graph.edge(source, target)
        if builtin is not None:
            self.builtin_called(context, result, arguments, self.builtin_writes(builtin))
        if callees is None:
            return

        def called(values: frozenset["AbstractValue"]) -> None:
            for value in values:
                name = self.builtin(value)
                if name is not None:
                    self.builtin_called(context, result, arguments, self.builtin_writes(name))
        self.solver.watch_calls(callees, called, lambda: self.escaped_builtins_called(context, result, arguments))

    def builtin_called(self, context: "Context", result: ir.Value, arguments: ir.Arguments,
                       writes: _BuiltinWrites) -> None:
        """context's call of result passing arguments calls a builtin doing writes to the tables passed."""
        function = context.function
        # what the builtin does to the tables passed is the same in each context: the tables of each value are the
        # function's
        if self.solver.once(("fx builtin effects", function, result, writes)):
            self.builtin_effects(function, writes, arguments, self.call_nodes(function, result, "builtin"))
        # one among a call's results could be any table the cart holds, which TableWrites takes as anything
        if not writes.table_writes or not arguments.prefix \
                or not self.solver.once(("fx builtin writes", context, result, writes)):
            return
        keys: ir.Value | frozenset[Key]
        if writes.by_key:
            # rawset writes the one key its second argument names
            keys = arguments.prefix[1] if len(arguments.prefix) > 1 else frozenset({KeyClass.ANY})
        else:
            keys = frozenset({KeyClass.NUMBERS if writes.array_writes else KeyClass.ANY})
        self.table_written(context, (result, writes), arguments.prefix[0], keys)

    def entered(self, caller: "Context", result: ir.Value, arguments: ir.Arguments, callee: "Context") -> None:
        """caller's call of result passing arguments entered callee, whose effects and writes are the call's, its
        arguments for its parameters. The solve tells of each callee each time it finds the call reaching it."""
        edge = self.graph.edge
        call = self.function_call(caller.function, result, arguments)
        outward, caller_outward = self.node(OUTWARD, callee), self.node(OUTWARD, caller)
        edge(outward, caller_outward)
        edge(outward, call.outward)
        edge(self.node("parameter effects", callee), call.passed)
        params = self.join_context(callee)
        if arguments.tail is not None:
            # what the tail passes is anything the caller holds
            for index in range(len(arguments.prefix), params):
                edge(self.node("passed writes", callee, index), caller_outward)
                edge(self.node("passed writes", callee, index), call.outward)
        # a parameter nothing is passed to is nil, which no write goes through
        count = min(params, len(arguments.prefix))
        if (call, callee.function) not in self.joined_calls:
            self.joined_calls.add((call, callee.function))
            for index in range(count):
                edge(self.node("passed writes joined", callee.function, index), call.passed_writes(index))
        self.route(caller, result, arguments, count)

    def function_call(self, function: int, result: ir.Value, arguments: ir.Arguments) -> "_Call":
        call = self.calls.get((function, result))
        if call is None:
            call = self.calls[function, result] = self.call(function, result, arguments)
        return call

    def join_context(self, callee: "Context") -> int:
        """What callee writes through each parameter is joined over its function's contexts the calls entered; the
        count of its parameters."""
        params = len(self.solver.functions[callee.function].params)
        if callee not in self.joined_contexts:
            self.joined_contexts.add(callee)
            for index in range(params):
                self.graph.edge(self.node("passed writes", callee, index),
                                self.node("passed writes joined", callee.function, index))
        return params

    def route(self, caller: "Context", result: ir.Value, arguments: ir.Arguments, count: int) -> None:
        """caller's call of result writes through its first count arguments where their origins say."""
        routed = self.routed.get((caller, result), 0)
        if routed < count:
            self.routed[caller, result] = count
            call = self.calls[caller.function, result]
            for index in range(routed, count):
                self.routes(caller, arguments.prefix[index], call.written(index))

    def escaped_call(self) -> _EscapedCall:
        escaped = self.escaped
        if not escaped.following:
            escaped.following = True
            self.solver.watch_escaped(self.escaped_values)
        return escaped

    def escaped_values(self, values: frozenset["AbstractValue"]) -> None:
        """More functions and builtins escaped: each call through the bit of them (valueflow.Escaped) calls them
        too."""
        escaped = self.escaped
        retired = self.solver.retired
        for value in values:
            name = self.builtin(value)
            if name is not None:
                writes = self.builtin_writes(name)
                if writes in escaped.builtins:
                    continue
                escaped.builtins.append(writes)
                for context, result, arguments in escaped.calling:
                    if context not in retired:
                        self.builtin_called(context, result, arguments, writes)
                continue
            function = self.function(value)
            if function is None:
                continue
            callee = self.solver.merged_context(function)
            escaped.contexts.append(callee)
            if escaped.entering:
                self.escaped_entering(callee)

    def escaped_entering(self, callee: "Context") -> None:
        """The escaped call enters callee, an escaped function's merged context, as the calls entering the escaped
        functions would each."""
        escaped = self.escaped
        edge = self.graph.edge
        escaped.entered.append(callee)
        edge(self.node(OUTWARD, callee), escaped.outward)
        edge(self.node("parameter effects", callee), escaped.passed)
        params = self.join_context(callee)
        for index in range(params):
            edge(self.node("passed writes joined", callee.function, index),
                 self.node("escaped passed writes", None, index))
        for start, tail in escaped.tails.items():
            for index in range(start, params):
                edge(self.node("passed writes", callee, index), tail)
        if params <= escaped.params:
            return
        before, escaped.params = escaped.params, params
        retired = self.solver.retired
        for caller, result, arguments in escaped.entering:
            if caller not in retired:
                self.escaped_parameters(caller, result, arguments, before)

    def escaped_parameters(self, caller: "Context", result: ir.Value, arguments: ir.Arguments, done: int) -> None:
        """caller's call of result passing arguments takes what the escaped functions write through its arguments
        past the first done, as far as one of them has parameters for."""
        escaped = self.escaped
        count = min(escaped.params, len(arguments.prefix))
        call = self.calls[caller.function, result]
        for index in range(done, count):
            self.graph.edge(self.node("escaped passed writes", None, index), call.passed_writes(index))
        self.route(caller, result, arguments, count)

    def escaped_entered(self, caller: "Context", result: ir.Value, arguments: ir.Arguments) -> None:
        """caller's merged call of result passing arguments enters the merged context of every escaped function,
        now and as more escape, as one call of all of them (_EscapedCall)."""
        escaped = self.escaped_call()
        edge = self.graph.edge
        call = self.function_call(caller.function, result, arguments)
        caller_outward = self.node(OUTWARD, caller)
        edge(escaped.outward, caller_outward)
        edge(escaped.outward, call.outward)
        edge(escaped.passed, call.passed)
        if arguments.tail is not None:
            # what the tail passes is anything the caller holds
            tail = self.escaped_tail(len(arguments.prefix))
            edge(tail, caller_outward)
            edge(tail, call.outward)
        first = not escaped.entering
        escaped.entering.append((caller, result, arguments))
        if not first:
            self.escaped_parameters(caller, result, arguments, 0)
            return
        for callee in escaped.contexts:
            self.escaped_entering(callee)

    def escaped_tail(self, start: int) -> int:
        """The node of what the escaped functions the escaped call entered write through their parameters from
        start on."""
        escaped = self.escaped
        tail = escaped.tails.get(start)
        if tail is None:
            tail = escaped.tails[start] = self.node("escaped tail", None, start)
            for callee in escaped.entered:
                for index in range(start, len(self.solver.functions[callee.function].params)):
                    self.graph.edge(self.node("passed writes", callee, index), tail)
        return tail

    def escaped_builtins_called(self, context: "Context", result: ir.Value, arguments: ir.Arguments) -> None:
        """context's call of result passing arguments calls every escaped builtin, now and as more escape."""
        escaped = self.escaped_call()
        escaped.calling.append((context, result, arguments))
        for writes in escaped.builtins:
            self.builtin_called(context, result, arguments, writes)

    def passer(self, mapping: _Passed, target: int) -> Callable[[frozenset[object]], None]:
        return lambda items: self.passed(mapping, items, target)

    def call(self, function: int, result: ir.Value, arguments: ir.Arguments) -> "_Call":
        """The nodes of function's call of result, which pass what its callees do through their parameters on as the
        call's arguments say: the same in each context, which the call can find running different callees."""
        passed = self.node("callee parameter effects", function, result)
        through, others = self.call_nodes(function, result, "callee")
        for target, part in ((through, Part.THROUGH), (others, Part.OTHERS)):
            mapping = _Passed(function, arguments, part)
            self.graph.watch(passed, self.passer(mapping, target))
        return _Call(self, function, result, arguments, self.node(CALL_OUTWARD, function, result), passed)

    def masked(self, writes: int, table: "NodeId", target: int) -> None:
        """target gets the writes of writes to the sites of the tables table holds."""
        mask = self.graph.masked(writes, target)
        self.sites(table, lambda new: self.graph.mask_sites(mask, new))

    def release(self) -> None:
        vars(self.graph).clear()
        vars(self).clear()

    def flow(self, live: Callable[["Context"], bool], site: Callable[[int], int],
             escaped: frozenset[int]) -> EffectFlow:
        """What the passes after the solve read: each context family joined over the function's contexts that live,
        and each call's, the sites of writes as site gives them, and escaped the sites of the escaped tables as
        site gives them."""
        graph = self.graph
        kinds: dict[str, int] = {}
        for index, item in enumerate(graph.items):
            family = OUTWARD_FAMILIES.get(type(item))
            if family is not None:
                kinds[family] = kinds.get(family, 0) | 1 << index
        bits: dict[tuple[object, ...], int] = {}

        def put(key: tuple[object, ...], held: int) -> None:
            if held:
                bits[key] = bits.get(key, 0) | held
        for key, node in graph.ids.items():
            family, owner, rest = str(key[0]), key[1], key[2:]
            held = graph.held_bits(node)
            if family in (OUTWARD, *CONTEXT_FAMILIES):
                if not live(owner):  # type: ignore[arg-type]
                    continue
                function = owner.function  # type: ignore[attr-defined]
                if family != OUTWARD:
                    put((family, function, *rest), held)
                    continue
                for name, mask in kinds.items():
                    put((name, function), held & mask)
            elif family == CALL_OUTWARD:
                for name, mask in kinds.items():
                    put(("call " + name, owner, *rest), held & mask)
            elif family in CALL_FAMILIES:
                put(key, held)
        items: list[GraphItem] = [
            WriteItem(site(item.site), item.key)
            if isinstance(item, WriteItem) and not isinstance(item.site, EscapedTables) else item
            for item in graph.items]
        return EffectFlow(items, bits, escaped)
