"""How long what holds a value lasts: a node of a call's own run is gone once the call returns, a table's lasts as long
as the table, and a global's or a captured variable's lasts as long as the cart. The solve asks it of a table a
factory made (whether it can be reached by another route than what the factory hands back), and storage asks it of
every binding a function stores to (whether what it stores outlasts the frame)."""
from typing import AbstractSet

from .ir import Cell
from .nodes import BindingAt, Chain, Chained, Chains, Correlated, CorrelatedOrigins, CustomTables, \
    EscapedHandled, EscapedHandledChain, EscapedKeyedChain, EscapedStored, EscapedWritten, IndexTables, KeyedChain, \
    KeyedChains, MergedChain, MergedStored, NewindexTables, NodeKey, Normal, NormalAccess, NormalOperation, \
    NormalReturn, NumberChained, NumbersChained, NumberStored, NumbersStored, Param, Position, SetMetatables, SetTables, \
    SiteStored, SitesStored, SlotWritten, TablesKeys, V, Variable
from .resolve import LocalRef

# the nodes a call's run keeps to itself, through which a table it made can't be reached once it has returned: one
# reaching any other node can be reached by another route than what the call returns (valueflow's _Solver.escape),
# as can one reaching the arguments of the context that made it, as another run of that context can return it
CALL_NODES = (V, Param, Normal, NormalAccess, NormalOperation, NormalReturn)
# the tables along a site's chains of __index or __newindex tables, its own included, any other held by a metatable
# already; and the tables an access or operator calls a metamethod with, as a call's arguments are
CHAIN_NODES = (Chain, Chains, KeyedChain, KeyedChains, MergedChain, Chained, CustomTables, IndexTables,
               NewindexTables, EscapedKeyedChain, EscapedHandledChain, EscapedHandled)
# what a write stores on its way into the tables it writes, each of which looks at what it gains for itself
STORE_NODES = (SiteStored, SitesStored, SlotWritten, MergedStored, NumberStored, NumbersStored, NumberChained,
               NumbersChained, TablesKeys, EscapedStored, EscapedWritten)
# the tables a call of setmetatable is given, which only its result hands back, and the metatables it installs on
# their way into those tables' metatables, each of which looks at what it gains for itself
SET_METATABLE_NODES = (SetTables, SetMetatables)
_KEPT_BY_RUNS = CALL_NODES + CHAIN_NODES + STORE_NODES + SET_METATABLE_NODES
CALL_BUNDLES = frozenset({"b", "va", "ret", "args", "call args", "context args", "invoke args", "vals", "shift",
                          "prepend", "receiver", "merged args", "merged params", "merged result", "native result",
                          "each"})


def binding_lasts(binding: object) -> bool:
    """Whether what a binding holds outlasts the call writing it: a global, an upvalue or a local a closure
    captures. A generic for's control is a cell of the call's own."""
    if isinstance(binding, Cell):
        return False
    return not isinstance(binding, LocalRef) or binding.var.captured


def node_lasts(key: NodeKey, captured: AbstractSet[int]) -> bool:
    """Whether what the node of key holds outlasts the call whose run it belongs to: captured holds the ids of the
    variables closures capture."""
    match key:
        case Position(bundle):
            return bundle[0] not in CALL_BUNDLES
        case Variable(var):
            return var in captured
        case BindingAt(binding=binding) | Correlated(binding=binding) | CorrelatedOrigins(binding=binding):
            return binding_lasts(binding)
    return not isinstance(key, _KEPT_BY_RUNS)
