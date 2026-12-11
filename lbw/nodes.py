"""The solver's nodes (valueflow._Solver), by family: each family's key names what its nodes hold, and the solver finds
a node by its family and the parts of its key."""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from operator import itemgetter
from typing import TYPE_CHECKING, Callable, Generic, NewType, Optional, Protocol, Self, TypeVar, \
    TypeVarTuple, Unpack, cast, dataclass_transform

if TYPE_CHECKING:
    from . import ir
    from .bounds import Bound, Range
    from .resolve import Binding, GlobalRef
    from .valueflow import AbstractValue, Batch, Keyed, NumberStore, Positions, Sizing, Str

NodeId = NewType("NodeId", int)


class EntryMode(Enum):
    DIRECT = "direct"
    GENERIC = "generic"


@dataclass(frozen=True)
class Iteration:
    """One run of a loop's body the solve follows apart (unrolled): the index-th, or for the loop's last index
    every run from that one on."""
    loop: int
    index: int


@dataclass(frozen=True)
class Context:
    function: int
    site: tuple[object, ...]
    entry: EntryMode
    # the runs of the loops, outermost first, this frame of the context follows apart (Context.run): a frame runs
    # only those loops' blocks, and is one with its context everywhere the solve's facts leave it
    unrolled: tuple[Iteration, ...] = ()
    # nearly every solver node is keyed by a context, and a dataclass would hash its fields, the call site's
    # nested tuple and the enum included, on every lookup
    hashed: int = field(init=False, repr=False, compare=False)
    # the context itself, which a frame of it is one with, and the frame whose loop runs a frame's run
    root: Context = field(init=False, repr=False, compare=False)
    outer: Optional[Context] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "hashed", hash((self.function, self.site, self.entry, self.unrolled)))
        object.__setattr__(self, "root", self)
        object.__setattr__(self, "outer", None)

    def __hash__(self) -> int:
        return self.hashed

    def run(self, loop: int, index: int) -> Context:
        """This frame's frame of the index-th run of a loop it enters."""
        found = Context(self.function, self.site, self.entry, self.unrolled + (Iteration(loop, index),))
        object.__setattr__(found, "root", self.root)
        object.__setattr__(found, "outer", self)
        return found

    @property
    def parent(self) -> Context:
        """The frame whose loop runs this frame's run."""
        assert self.outer is not None, "a context runs no loop's run apart"
        return self.outer


# a call's or an operation's key, which a node of what it gives or calls is keyed by
OpKey = tuple[object, ...]
# a bundle of several values, whose positions are nodes of their own
BundleKey = tuple[object, ...]
# the merged call's frame, which every megamorphic call runs in
MergedFrame = tuple[str]


def _facts_context(part: object) -> Optional[Context]:
    return part.root if isinstance(part, Context) and part.site[0] == "facts" else None


# a key is the tuple of its parts, so that the family finds it by the parts' tuple and holds no other copy of them
class NodeKey(tuple[object, ...]):
    __slots__ = ()

    def __new__(cls, *parts: object) -> Self:
        return tuple.__new__(cls, parts)

    if TYPE_CHECKING:
        @classmethod
        def of(cls, parts: tuple[object, ...]) -> Self: ...
    else:
        # a family makes each key of its parts without a call into Python
        of = classmethod(tuple.__new__)

    def __repr__(self) -> str:
        return type(self).__name__ + tuple.__repr__(self)

    def owner(self) -> Optional[Context]:
        """The fact-keyed context the node belongs to, whose nodes go once it retires."""
        return None


_Key = TypeVar("_Key", bound=NodeKey)


# a dataclass's generated methods would cost every import of the solver, and a key of its own fields a second copy of
# the parts the family finds it by
@dataclass_transform(frozen_default=True, eq_default=False)
def node_key(cls: type[_Key]) -> type[_Key]:
    names = list(getattr(cls, "__match_args__", ()))
    names += [name for name in vars(cls).get("__annotations__", {}) if name not in names]
    namespace = {name: value for name, value in vars(cls).items() if name not in ("__dict__", "__weakref__")}
    namespace.update({name: property(itemgetter(index)) for index, name in enumerate(names)})
    namespace["__slots__"] = ()
    namespace["__match_args__"] = tuple(names)
    return type(cls.__name__, cls.__bases__, namespace)


Ts = TypeVarTuple("Ts")
K = TypeVar("K", bound=NodeKey)
T = TypeVar("T")


class Graph(Protocol):
    def new_node(self, key: NodeKey) -> NodeId: ...

    # whether node_made is told of each node of a kind, asked once for each family
    def notices(self, kind: type[NodeKey]) -> bool: ...

    # once the node is found by its key: what it makes then can find it
    def node_made(self, key: NodeKey, node: NodeId) -> None: ...


class Family(dict[tuple[Unpack[Ts]], NodeId], Generic[Unpack[Ts], K]):
    """A family's nodes by the parts of their keys, each made as it is first asked for."""
    __slots__ = ("kind", "graph", "noticed")

    def __init__(self, make: Callable[[Unpack[Ts]], K], graph: Graph) -> None:
        super().__init__()
        self.kind, self.graph = cast("type[NodeKey]", make), graph
        self.noticed = graph.notices(self.kind)

    def __missing__(self, parts: tuple[Unpack[Ts]]) -> NodeId:
        key = self.kind.of(parts)
        node = self[cast("tuple[Unpack[Ts]]", key)] = self.graph.new_node(key)
        if self.noticed:
            self.graph.node_made(key, node)
        return node

    def made_now(self, parts: tuple[Unpack[Ts]]) -> tuple[NodeId, bool]:
        """The node of parts, and whether it was made now."""
        node = self.get(parts)
        if node is not None:
            return node, False
        return self[parts], True


class Family1(dict[T, NodeId], Generic[T, K]):
    """A family whose keys have one part, by that part."""
    __slots__ = ("kind", "graph", "noticed")

    def __init__(self, make: Callable[[T], K], graph: Graph) -> None:
        super().__init__()
        self.kind, self.graph = cast("type[NodeKey]", make), graph
        self.noticed = graph.notices(self.kind)

    def __missing__(self, part: T) -> NodeId:
        key = self.kind.of((part,))
        node = self[part] = self.graph.new_node(key)
        if self.noticed:
            self.graph.node_made(key, node)
        return node

    def made_now(self, part: T) -> tuple[NodeId, bool]:
        node = self.get(part)
        if node is not None:
            return node, False
        return self[part], True


class Single(Generic[K]):
    """A family of one node, made as it is first asked for."""
    __slots__ = ("key", "graph", "node")

    def __init__(self, key: K, graph: Graph) -> None:
        self.key, self.graph = key, graph
        self.node: Optional[NodeId] = None

    def __call__(self) -> NodeId:
        if self.node is None:
            self.node = self.graph.new_node(self.key)
            self.graph.node_made(self.key, self.node)
        return self.node


# what a batch of sites' nodes of a family hold together (valueflow._Solver.batch_union): the node of a batch, and
# whether it was made now
BatchFamily = Callable[["Batch"], tuple[NodeId, bool]]


class Batched(Generic[Unpack[Ts], K]):
    """The nodes of a family keyed by a batch of sites last, the rest of their keys given."""
    __slots__ = ("family", "head")

    def __init__(self, family: Family[Unpack[Ts], Batch, K], *head: Unpack[Ts]) -> None:
        self.family, self.head = family, head

    def __call__(self, sites: Batch) -> tuple[NodeId, bool]:
        return self.family.made_now((*self.head, sites))


# ---- what values and calls hold ----

@node_key
class Const(NodeKey):
    values: frozenset[AbstractValue]


@node_key
class InFunction(NodeKey):
    """A node of a function's own, in one of its contexts or, as the join of them all, the function itself."""
    function: Context | int

    def owner(self) -> Optional[Context]:
        function = self.function
        return function.root if type(function) is Context and function.site[0] == "facts" else None


@node_key
class V(InFunction):
    value: ir.Value


@node_key
class Variable(NodeKey):
    var: int


@node_key
class Param(InFunction):
    parameter: int


@node_key
class BindingAt(InFunction):
    block: int
    binding: Binding | ir.Cell


@node_key
class CorrelatedOrigins(InFunction):
    """What the origins can give that a branch's arm leaves a local, by what other branches on the tested value
    decided (correlation.py)."""
    predecessor: int
    target: int
    binding: Binding


@node_key
class Correlated(InFunction):
    """What a local holds entering a branch's arm that its origins there (CorrelatedOrigins) can give."""
    predecessor: int
    target: int
    binding: Binding


@node_key
class CellVar(InFunction):
    cell: int


@node_key
class GlobalAfter(InFunction):
    block: int
    offset: int
    binding: GlobalRef


@node_key
class OperationWrites(InFunction):
    block: int
    offset: int


@node_key
class GlobalWrites(NodeKey):
    frame: Context | int | MergedFrame

    def owner(self) -> Optional[Context]:
        return _facts_context(self.frame)


@node_key
class Coroutines(NodeKey):
    frame: Context | int | MergedFrame

    def owner(self) -> Optional[Context]:
        return _facts_context(self.frame)


@node_key
class NormalReturn(InFunction):
    pass


@node_key
class Normal(NodeKey):
    result: BundleKey


@node_key
class NormalAccess(NodeKey):
    access: OpKey


@node_key
class NormalOperation(InFunction):
    result: ir.Value


@node_key
class Method(InFunction):
    result: ir.Value


@node_key
class Operator(InFunction):
    result: ir.Value


@node_key
class LoopWalks(InFunction):
    loop: int


@node_key
class CalledApart(InFunction):
    call: ir.Value


@node_key
class CallMerged(InFunction):
    call: ir.Value


@node_key
class IterationValue(InFunction):
    result: ir.Value
    position: int


@node_key
class RootValue(InFunction):
    """What a value holds in a context and in each frame of it that follows runs of a loop apart."""
    value: ir.Value


@node_key
class Concat(InFunction):
    result: ir.Value
    step: int


@node_key
class Forwarded(InFunction):
    result: ir.Value


@node_key
class FoldedStored(InFunction):
    result: ir.Value
    key: AbstractValue


@node_key
class Position(NodeKey):
    bundle: BundleKey
    position: int

    def owner(self) -> Optional[Context]:
        return _facts_context(self.bundle[1]) if len(self.bundle) > 1 else None


# ---- what a table site's tables hold ----

# the nodes of a table site's sets the solved flow keeps by site, which a context's site gives its constructor's
@node_key
class SiteNode(NodeKey):
    site: int


# the nodes of a site a clone of it (valueflow._Solver.clone) holds all of besides its own
@node_key
class ClonedNode(SiteNode):
    def at(self, site: int) -> Self:
        return self.of((site, *self[1:]))


@node_key
class Field(ClonedNode):
    name: bytes


@node_key
class Fields(ClonedNode):
    pass


@node_key
class Elem(ClonedNode):
    pass


@node_key
class AtPosition(ClonedNode):
    position: int


@node_key
class Unpositioned(ClonedNode):
    pass


@node_key
class Beyond(ClonedNode):
    pass


@node_key
class Strings(ClonedNode):
    pass


@node_key
class Others(ClonedNode):
    pass


@node_key
class Keys(ClonedNode):
    pass


@node_key
class Meta(ClonedNode):
    pass


@node_key
class Resized(ClonedNode):
    pass


@node_key
class Lengths(ClonedNode):
    pass


@node_key
class Scattered(ClonedNode):
    pass


@node_key
class Entries(SiteNode):
    pass


@node_key
class Lookup(SiteNode):
    k: Keyed
    mode: ir.IndexMode


@node_key
class CoroutineBody(NodeKey):
    site: int


@node_key
class PositionsStored(NodeKey):
    site: int
    where: Positions


@node_key
class Absent(NodeKey):
    site: int
    name: bytes


@node_key
class Unmetatabled(NodeKey):
    site: int


@node_key
class Shown(NodeKey):
    site: int


@node_key
class Shows(NodeKey):
    meta: int


@node_key
class Handlers(NodeKey):
    site: int
    name: bytes


@node_key
class Iterated(NodeKey):
    site: int


@node_key
class YieldControl(NodeKey):
    site: int


@node_key
class ResumeControl(NodeKey):
    site: int


# ---- chains of __index and __newindex tables ----

@node_key
class ChainEnd(NodeKey):
    site: int


@node_key
class Unhandled(NodeKey):
    meta: int


@node_key
class Chain(NodeKey):
    site: int
    name: bytes


@node_key
class ChainFunctions(NodeKey):
    site: int
    name: bytes


@node_key
class ChainHandlers(NodeKey):
    site: int
    name: bytes


@node_key
class KeyedChain(NodeKey):
    site: int
    name: bytes
    k: Str


@node_key
class KeyedChainFunctions(NodeKey):
    site: int
    name: bytes
    k: Str


@node_key
class KeyedChainHandlers(NodeKey):
    site: int
    name: bytes
    k: Str


@node_key
class Misses(NodeKey):
    site: int
    k: Str


@node_key
class ChainMember(NodeKey):
    site: int
    k: Keyed


@node_key
class SiteLookup(NodeKey):
    site: int
    k: Keyed
    mode: ir.IndexMode


@node_key
class SiteSlots(NodeKey):
    site: int
    k: Keyed


@node_key
class Chained(NodeKey):
    name: bytes


@node_key
class FunctionsHandled(NodeKey):
    name: bytes


@node_key
class MetatablesHandlers(NodeKey):
    sites: Batch
    name: bytes


@node_key
class MergedChain(NodeKey):
    name: bytes


@node_key
class MergedLookup(NodeKey):
    k: Keyed
    mode: ir.IndexMode


@node_key
class EscapedMisses(NodeKey):
    pass


@node_key
class EscapedHandled(NodeKey):
    name: bytes


@node_key
class EscapedKeyedChain(NodeKey):
    name: bytes
    k: Str


@node_key
class EscapedKeyedChainHandlers(NodeKey):
    name: bytes
    k: Str


@node_key
class EscapedKeyedChainFunctions(NodeKey):
    name: bytes
    k: Str


@node_key
class EscapedHandledChain(NodeKey):
    name: bytes
    k: Str


@node_key
class EscapedLookup(NodeKey):
    """What reading k from any escaped table gives (valueflow._EscapedReads)."""
    k: Keyed
    mode: ir.IndexMode


class EscapedGroup(Enum):
    """Some of the escaped tables, whose slots of a key are joined for all of them (valueflow._EscapedReads)."""
    ALL = "every escaped table"
    # those along the merged chains of __index tables, which a read along any of them reads (_Solver.merged_lookup)
    MERGED = "escaped tables along merged chains"


@node_key
class EscapedStrings(NodeKey):
    group: EscapedGroup


@node_key
class EscapedSlots(NodeKey):
    group: EscapedGroup
    k: Keyed


# ---- reads of elements within a bound ----

@node_key
class AskingFunctions(NodeKey):
    bound: Range
    site: int


@node_key
class Missing(NodeKey):
    bound: Range
    site: int


@node_key
class BoundedLookup(NodeKey):
    bound: Range
    site: int
    k: Keyed
    mode: ir.IndexMode


@node_key
class BoundedAsked(NodeKey):
    bound: Range
    site: int
    k: Keyed
    mode: ir.IndexMode


@node_key
class BoundedChainFunctions(NodeKey):
    access: OpKey


@node_key
class BoundedAskingFunctions(NodeKey):
    access: OpKey


@node_key
class ReadKeys(NodeKey):
    access: OpKey


# ---- an access's or a call's own ----

@node_key
class IndexResults(NodeKey):
    access: OpKey


@node_key
class MethodFound(NodeKey):
    call: OpKey


@node_key
class MethodHolders(NodeKey):
    name: bytes
    callee: AbstractValue


@node_key
class IndexTables(NodeKey):
    access: OpKey


@node_key
class NewindexTables(NodeKey):
    access: OpKey


@node_key
class WrittenKeys(NodeKey):
    access: OpKey


@node_key
class AccessChainFunctions(NodeKey):
    name: bytes
    access: OpKey


# what the __index or __newindex calls of an access can call
@node_key
class AccessHandlers(NodeKey):
    access: OpKey


@node_key
class IndexHandlers(AccessHandlers):
    pass


@node_key
class NewindexHandlers(AccessHandlers):
    pass


@node_key
class CopiedElements(NodeKey):
    access: OpKey


@node_key
class Stepped(NodeKey):
    step: OpKey


@node_key
class EqHandlers(NodeKey):
    compared: OpKey


@node_key
class Searched(NodeKey):
    call: OpKey


@node_key
class CustomTables(NodeKey):
    custom: OpKey


@node_key
class CustomHandlers(NodeKey):
    custom: OpKey


@node_key
class OperatorHandlers(NodeKey):
    operation: BundleKey


@node_key
class CallHandlers(NodeKey):
    call: OpKey


@node_key
class SetTables(NodeKey):
    call: OpKey


@node_key
class SetMetatables(NodeKey):
    call: OpKey


@node_key
class Unpacked(NodeKey):
    result: BundleKey


@node_key
class SuspendedOrFinished(NodeKey):
    result: BundleKey


@node_key
class MergedReached(NodeKey):
    pass


@node_key
class EscapedMetatables(NodeKey):
    """What every escaped table's metatables hold: what the calls of setmetatable given every escaped table install."""


@node_key
class MergedCallees(NodeKey):
    pass


# ---- what writes store ----

@node_key
class SiteStored(NodeKey):
    site: int
    k: AbstractValue
    mode: ir.IndexMode


@node_key
class SlotWritten(NodeKey):
    site: int
    k: AbstractValue


@node_key
class NumberStored(NodeKey):
    site: int
    ends: NumberStore
    mode: ir.IndexMode
    sizing: Sizing | Bound
    where: Optional[Positions]


@node_key
class NumberChained(NodeKey):
    site: int
    ends: NumberStore
    mode: ir.IndexMode
    sizing: Sizing | Bound
    where: Optional[Positions]


@node_key
class MergedStored(NodeKey):
    k: AbstractValue


@node_key
class EscapedStored(NodeKey):
    k: Str
    mode: ir.IndexMode


# ---- what a batch of sites' nodes hold together, made once for the batch (valueflow._Solver.batch_union) ----

@node_key
class SiteLookups(NodeKey):
    k: Keyed
    mode: ir.IndexMode
    sites: Batch


@node_key
class BoundedLookups(NodeKey):
    bound: Range
    k: Keyed
    mode: ir.IndexMode
    sites: Batch


@node_key
class Chains(NodeKey):
    name: bytes
    sites: Batch


@node_key
class ChainsFunctions(NodeKey):
    name: bytes
    sites: Batch


@node_key
class ChainsHandlers(NodeKey):
    name: bytes
    sites: Batch


@node_key
class KeyedChains(NodeKey):
    name: bytes
    k: Str
    sites: Batch


@node_key
class KeyedChainsFunctions(NodeKey):
    name: bytes
    k: Str
    sites: Batch


@node_key
class KeyedChainsHandlers(NodeKey):
    name: bytes
    k: Str
    sites: Batch


@node_key
class EscapedHandlers(NodeKey):
    name: bytes
    sites: Batch


@node_key
class TablesHandlers(NodeKey):
    name: bytes
    sites: Batch


@node_key
class MetatablesShown(NodeKey):
    sites: Batch


@node_key
class Unhandleds(NodeKey):
    metas: Batch


@node_key
class AskingsFunctions(NodeKey):
    bound: Range
    sites: Batch


@node_key
class SitesStored(NodeKey):
    k: Keyed
    mode: ir.IndexMode
    sites: Batch


@node_key
class NumbersStored(NodeKey):
    ends: NumberStore
    mode: ir.IndexMode
    sizing: Sizing | Bound
    where: Optional[Positions]
    sites: Batch


@node_key
class NumbersChained(NodeKey):
    ends: NumberStore
    mode: ir.IndexMode
    sizing: Sizing | Bound
    where: Optional[Positions]
    sites: Batch


@node_key
class TablesKeys(NodeKey):
    sites: Batch


@node_key
class EscapedWritten(NodeKey):
    k: Str
    sites: Batch


class Nodes:
    def __init__(self, graph: Graph) -> None:
        self.const = Family1(Const, graph)
        self.v = Family(V, graph)
        self.variable = Family1(Variable, graph)
        self.param = Family(Param, graph)
        self.binding_at = Family(BindingAt, graph)
        self.correlated_origins = Family(CorrelatedOrigins, graph)
        self.correlated = Family(Correlated, graph)
        self.cell_var = Family(CellVar, graph)
        self.global_after = Family(GlobalAfter, graph)
        self.operation_writes = Family(OperationWrites, graph)
        self.global_writes = Family1(GlobalWrites, graph)
        self.coroutines = Family1(Coroutines, graph)
        self.normal_return = Family1(NormalReturn, graph)
        self.normal = Family1(Normal, graph)
        self.normal_access = Family1(NormalAccess, graph)
        self.normal_operation = Family(NormalOperation, graph)
        self.method = Family(Method, graph)
        self.operator = Family(Operator, graph)
        self.loop_walks = Family(LoopWalks, graph)
        self.called_apart = Family(CalledApart, graph)
        self.call_merged = Family(CallMerged, graph)
        self.iteration_value = Family(IterationValue, graph)
        self.root_value = Family(RootValue, graph)
        self.concat = Family(Concat, graph)
        self.forwarded = Family(Forwarded, graph)
        self.folded_stored = Family(FoldedStored, graph)
        self.position = Family(Position, graph)
        self.field = Family(Field, graph)
        self.fields = Family1(Fields, graph)
        self.elem = Family1(Elem, graph)
        self.at_position = Family(AtPosition, graph)
        self.unpositioned = Family1(Unpositioned, graph)
        self.beyond = Family1(Beyond, graph)
        self.strings = Family1(Strings, graph)
        self.others = Family1(Others, graph)
        self.keys = Family1(Keys, graph)
        self.meta = Family1(Meta, graph)
        self.resized = Family1(Resized, graph)
        self.lengths = Family1(Lengths, graph)
        self.scattered = Family1(Scattered, graph)
        self.entries = Family1(Entries, graph)
        self.lookup = Family(Lookup, graph)
        self.coroutine_body = Family1(CoroutineBody, graph)
        self.positions_stored = Family(PositionsStored, graph)
        self.absent = Family(Absent, graph)
        self.unmetatabled = Family1(Unmetatabled, graph)
        self.shown = Family1(Shown, graph)
        self.shows = Family1(Shows, graph)
        self.handlers = Family(Handlers, graph)
        self.iterated = Family1(Iterated, graph)
        self.yield_control = Family1(YieldControl, graph)
        self.resume_control = Family1(ResumeControl, graph)
        self.chain_end = Family1(ChainEnd, graph)
        self.unhandled = Family1(Unhandled, graph)
        self.chain = Family(Chain, graph)
        self.chain_functions = Family(ChainFunctions, graph)
        self.chain_handlers = Family(ChainHandlers, graph)
        self.keyed_chain = Family(KeyedChain, graph)
        self.keyed_chain_functions = Family(KeyedChainFunctions, graph)
        self.keyed_chain_handlers = Family(KeyedChainHandlers, graph)
        self.misses = Family(Misses, graph)
        self.chain_member = Family(ChainMember, graph)
        self.site_lookup = Family(SiteLookup, graph)
        self.site_slots = Family(SiteSlots, graph)
        self.chained = Family1(Chained, graph)
        self.functions_handled = Family1(FunctionsHandled, graph)
        self.metatables_handlers = Family(MetatablesHandlers, graph)
        self.merged_chain = Family1(MergedChain, graph)
        self.merged_lookup = Family(MergedLookup, graph)
        self.escaped_misses = Single(EscapedMisses(), graph)
        self.escaped_handled = Family1(EscapedHandled, graph)
        self.escaped_keyed_chain = Family(EscapedKeyedChain, graph)
        self.escaped_keyed_chain_handlers = Family(EscapedKeyedChainHandlers, graph)
        self.escaped_keyed_chain_functions = Family(EscapedKeyedChainFunctions, graph)
        self.escaped_handled_chain = Family(EscapedHandledChain, graph)
        self.escaped_lookup = Family(EscapedLookup, graph)
        self.escaped_strings = Family1(EscapedStrings, graph)
        self.escaped_slots = Family(EscapedSlots, graph)
        self.asking_functions = Family(AskingFunctions, graph)
        self.missing = Family(Missing, graph)
        self.bounded_lookup = Family(BoundedLookup, graph)
        self.bounded_asked = Family(BoundedAsked, graph)
        self.bounded_chain_functions = Family1(BoundedChainFunctions, graph)
        self.bounded_asking_functions = Family1(BoundedAskingFunctions, graph)
        self.read_keys = Family1(ReadKeys, graph)
        self.index_results = Family1(IndexResults, graph)
        self.index_tables = Family1(IndexTables, graph)
        self.method_found = Family1(MethodFound, graph)
        self.method_holders = Family(MethodHolders, graph)
        self.newindex_tables = Family1(NewindexTables, graph)
        self.written_keys = Family1(WrittenKeys, graph)
        self.access_chain_functions = Family(AccessChainFunctions, graph)
        self.index_handlers = Family1(IndexHandlers, graph)
        self.newindex_handlers = Family1(NewindexHandlers, graph)
        self.copied_elements = Family1(CopiedElements, graph)
        self.stepped = Family1(Stepped, graph)
        self.eq_handlers = Family1(EqHandlers, graph)
        self.searched = Family1(Searched, graph)
        self.custom_tables = Family1(CustomTables, graph)
        self.custom_handlers = Family1(CustomHandlers, graph)
        self.operator_handlers = Family1(OperatorHandlers, graph)
        self.call_handlers = Family1(CallHandlers, graph)
        self.set_tables = Family1(SetTables, graph)
        self.set_metatables = Family1(SetMetatables, graph)
        self.unpacked = Family1(Unpacked, graph)
        self.suspended_or_finished = Family1(SuspendedOrFinished, graph)
        self.merged_reached = Single(MergedReached(), graph)
        self.escaped_metatables = Single(EscapedMetatables(), graph)
        self.merged_callees = Single(MergedCallees(), graph)
        self.site_stored = Family(SiteStored, graph)
        self.slot_written = Family(SlotWritten, graph)
        self.number_stored = Family(NumberStored, graph)
        self.number_chained = Family(NumberChained, graph)
        self.merged_stored = Family1(MergedStored, graph)
        self.escaped_stored = Family(EscapedStored, graph)
        self.site_lookups = Family(SiteLookups, graph)
        self.bounded_lookups = Family(BoundedLookups, graph)
        self.chains = Family(Chains, graph)
        self.chains_functions = Family(ChainsFunctions, graph)
        self.chains_handlers = Family(ChainsHandlers, graph)
        self.keyed_chains = Family(KeyedChains, graph)
        self.keyed_chains_functions = Family(KeyedChainsFunctions, graph)
        self.keyed_chains_handlers = Family(KeyedChainsHandlers, graph)
        self.escaped_handlers = Family(EscapedHandlers, graph)
        self.tables_handlers = Family(TablesHandlers, graph)
        self.metatables_shown = Family(MetatablesShown, graph)
        self.unhandleds = Family(Unhandleds, graph)
        self.askings_functions = Family(AskingsFunctions, graph)
        self.sites_stored = Family(SitesStored, graph)
        self.numbers_stored = Family(NumbersStored, graph)
        self.numbers_chained = Family(NumbersChained, graph)
        self.tables_keys = Family(TablesKeys, graph)
        self.escaped_written = Family(EscapedWritten, graph)
