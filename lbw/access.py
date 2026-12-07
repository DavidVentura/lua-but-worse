"""How a named access, a read or write of a constant string key, reaches the fields of its tables.

Each constructor keeps its own layout. An access whose tables all have one layout reads the slot where that layout
keeps the key; one whose tables have several reads a row of where each layout keeps it, indexed by the table's
layout, which for a table of none, such as an array's, has the key nowhere; a key no layout has is nowhere in them. What a read finds where its table has nothing comes from what can
put the key anywhere else: nothing, when no metatable answers and no write puts the key outside a layout; the
metatables' __index tables, read the same way, when every one of those is a constructor's table; or else the full
lookup the runtime makes.

Constructors that one access reaches together share their keys when that adds only a few slots to each, so their
tables have one layout and the access a slot.
"""
from dataclasses import dataclass
from enum import Enum
from typing import Callable, Iterable, Mapping, Optional

from .ir import IndexMode
from .layout import MAX_KEYS

# slots a constructor may gain from sharing the keys of the others one access reaches with it
MERGED_SLOTS = 4


@dataclass(frozen=True)
class Exact:
    """Tables of one layout: that of site's keys."""
    site: int


@dataclass(frozen=True)
class Rows:
    """Tables of several layouts, or of a layout and of none, a site of each, in order."""
    sites: tuple[int, ...]


@dataclass(frozen=True)
class Missing:
    """Tables of layouts none of which has the key."""


Placement = Exact | Rows | Missing


class Absence(Enum):
    # nothing can hold the key where the layout has nothing, so the read is nil
    NIL = 'nil'
    # the runtime's full lookup: the table's other keys and its metatables
    LOOKUP = 'lookup'


@dataclass(frozen=True)
class Inherit:
    """A read that, where the table has nothing, asks its metatable's __index table, as metatables reads __index
    from each metatable and then inherited reads the key from what it gives. The runtime walks the whole chain through
    one row of where each metatable keeps __index and one of where each __index table keeps the key, so every level's
    sites go in those rows."""
    metatables: 'Read'
    inherited: 'Read'


@dataclass(frozen=True)
class Read:
    key: bytes
    placement: Placement
    absent: Absence | Inherit
    # every site the read reaches: a placement names one of each layout, but where a table lives is the site's own
    sites: frozenset[int]


@dataclass(frozen=True)
class Write:
    key: bytes
    placement: Exact | Rows
    # a write over a nil slot asks __newindex
    asks: bool


@dataclass(frozen=True)
class Tables:
    """What planning knows of the cart's constructor sites."""
    # the keys of each site whose tables have a layout
    keys: Mapping[int, tuple[bytes, ...]]
    # the sites of the cart's constructors, whose tables hold no string key but what the cart writes
    constructed: frozenset[int]
    # whether a key a site's layout lacks can still be in one of its tables
    held: Callable[[int, bytes], bool]
    # the sites of the tables a site's tables can have as metatables, None when one can be anything else
    metatables: Callable[[int], Optional[frozenset[int]]]
    # the sites of the tables the metatables of these sites hold under a name, None when one can be anything else;
    # those without it are left out
    handlers: Callable[[frozenset[int], bytes], Optional[frozenset[int]]]


def placement(sites: frozenset[int], key: bytes, tables: Tables) -> Optional[Placement]:
    """Where key is in the tables of these sites, None when one of them isn't a constructor's."""
    if not sites or not sites <= tables.constructed:
        return None
    layouts: dict[frozenset[bytes], int] = {}
    for site in sorted(sites):
        layouts.setdefault(frozenset(tables.keys.get(site, ())), site)
    having = [site for names, site in layouts.items() if key in names]
    if not having:
        return Missing()
    if len(layouts) == 1:
        return Exact(having[0])
    return Rows(tuple(sorted(layouts.values())))


def read(sites: frozenset[int], key: bytes, tables: Tables, mode: IndexMode = IndexMode.LUA,
         followed: frozenset[frozenset[int]] = frozenset()) -> Optional[Read]:
    """A read of key from tables of these sites; a raw one asks no metatable. followed holds the sites of the tables
    the read already went through on its way up __index tables."""
    found = placement(sites, key, tables)
    if found is None:
        return None
    if any(tables.held(site, key) for site in sites if key not in tables.keys.get(site, ())):
        return Read(key, found, Absence.LOOKUP, sites)
    if mode == IndexMode.RAW:
        return Read(key, found, Absence.NIL, sites)
    return Read(key, found, absence(sites, key, tables, followed | {sites}), sites)


def absence(sites: frozenset[int], key: bytes, tables: Tables, followed: frozenset[frozenset[int]]) -> Absence | Inherit:
    """What a read finds where its table has nothing, its own other keys aside."""
    handlers = tables.handlers(sites, b"__index")
    if handlers is not None and not handlers:
        return Absence.NIL
    # __index tables that lead back to tables the read came through loop, which the runtime's lookup reports
    if handlers is None or handlers in followed:
        return Absence.LOOKUP
    metatables = frozenset().union(*(tables.metatables(site) or frozenset() for site in sites))
    if any(tables.metatables(site) is None for site in sites):
        return Absence.LOOKUP
    found = read(metatables, b"__index", tables, IndexMode.RAW)
    # a metatable's __index outside its layout would take the runtime's raw lookup
    if found is None or isinstance(found.placement, Missing) or found.absent != Absence.NIL:
        return Absence.LOOKUP
    # __index tables of no layout, such as the globals', take the runtime's lookup from there
    inherited = read(handlers, key, tables, IndexMode.LUA, followed) or Read(key, Missing(), Absence.LOOKUP, handlers)
    if inherited == Read(key, Missing(), Absence.NIL, handlers):
        return Absence.NIL
    return Inherit(found, inherited)


def write(sites: frozenset[int], key: bytes, tables: Tables) -> Optional[Write]:
    """A write of key to tables of these sites, None when it can't go to a slot of each."""
    found = placement(sites, key, tables)
    if found is None or isinstance(found, Missing):
        return None
    return Write(key, found, tables.handlers(sites, b"__newindex") != frozenset())


def merged_keys(accesses: Iterable[frozenset[int]], keys: Mapping[int, frozenset[bytes]]) -> dict[int, frozenset[bytes]]:
    """The keys each constructor gains by sharing them with the others an access reaches with it, which then all have
    one layout: accesses join their constructors in turn, but only while no constructor of a group gains more than
    MERGED_SLOTS keys. A constructor of no keys builds an array, which takes no slots for the keys beside it."""
    groups: dict[int, tuple[frozenset[int], frozenset[bytes]]] = {}
    group_of: dict[int, int] = {}
    for sites in accesses:
        if len(sites) < 2 or not all(keys.get(site) for site in sites):
            continue
        joined = {group_of.get(site, site) for site in sites}
        if len(joined) < 2:
            continue
        parts = [groups.get(leader, (frozenset({leader}), keys[leader])) for leader in joined]
        members = frozenset().union(*(part for part, _ in parts))
        names = frozenset().union(*(part for _, part in parts))
        if len(names) > MAX_KEYS or any(len(names) - len(keys[site]) > MERGED_SLOTS for site in members):
            continue
        leader = min(joined)
        for other in joined:
            groups.pop(other, None)
        groups[leader] = members, names
        group_of.update(dict.fromkeys(members, leader))
    return {site: names - keys[site] for members, names in groups.values() for site in members if names - keys[site]}
