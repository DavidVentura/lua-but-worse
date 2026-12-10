"""How long what holds a value lasts: a node of a call's own run is gone once the call returns, a table's lasts as long
as the table, and a global's or a captured variable's lasts as long as the cart. The solve asks it of a table a
factory made (whether it can be reached by another route than what the factory hands back), and storage asks it of
every binding a function stores to (whether what it stores outlasts the frame)."""
from typing import AbstractSet

from .ir import Cell
from .resolve import LocalRef

# the nodes a call's run keeps to itself, through which a table it made can't be reached once it has returned: one
# reaching any other node can be reached by another route than what the call returns (valueflow's _Solver.escape),
# as can one reaching the arguments of the context that made it, as another run of that context can return it
CALL_NODES = frozenset({"v", "param", "normal", "normal access", "normal operation", "normal return"})
# the tables along a site's chains of __index or __newindex tables, its own included, any other held by a metatable
# already; and the tables an access or operator calls a metamethod with, as a call's arguments are
CHAIN_NODES = frozenset({"chain", "chains", "keyed chain", "keyed chains", "merged chain", "chained", "asking",
                         "askings", "custom tables", "index tables", "newindex tables", "escaped keyed chain",
                         "escaped handled chain", "escaped handled"})
# what a write stores on its way into the tables it writes, each of which looks at what it gains for itself
STORE_NODES = frozenset({"site stored", "sites stored", "slot written", "merged stored", "number stored",
                         "numbers stored", "number chained", "numbers chained", "tables keys", "escaped stored",
                         "escaped written"})
CALL_BUNDLES = frozenset({"b", "va", "ret", "args", "call args", "context args", "invoke args", "vals", "shift",
                          "prepend", "receiver", "merged args", "merged result", "each"})


def binding_lasts(binding: object) -> bool:
    """Whether what a binding holds outlasts the call writing it: a global, an upvalue or a local a closure
    captures. A generic for's control is a cell of the call's own."""
    if isinstance(binding, Cell):
        return False
    return not isinstance(binding, LocalRef) or binding.var.captured


def node_lasts(key: tuple[object, ...], captured: AbstractSet[int]) -> bool:
    """Whether what the node of key holds outlasts the call whose run it belongs to: captured holds the ids of the
    variables closures capture."""
    head = key[0]
    if type(head) is tuple:
        return head[0] not in CALL_BUNDLES
    if head == "var":
        return key[1] in captured
    if head == "binding":
        return binding_lasts(key[3])
    return head not in CALL_NODES and head not in CHAIN_NODES and head not in STORE_NODES
