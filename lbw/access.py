"""How a named access, a read or write of a constant string key, reaches the fields of its tables.

Each constructor keeps its own layout. An access whose tables all have one layout reads the slot where that layout
keeps the key; one whose tables have several reads a row of where each layout keeps it, indexed by the table's
layout, which for a table of none, such as an array's, has the key nowhere; a key no layout has is nowhere in them. What a read finds where its table has nothing comes from what can
put the key anywhere else: nothing, when no metatable answers and no write puts the key outside a layout; the
metatables' __index tables, read the same way, when every one of those is a constructor's table; or else the full
lookup the runtime makes. Where every table has a metatable from the start and every such metatable always holds a
table as __index, the read goes straight to that table, or to the global when it is the global table, rather than
having the runtime walk there.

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


class Metatables(Enum):
    # every table a read reaches has a metatable from when anything else can see it
    ALWAYS = 'always'
    # a table may have none, where the read is nil past its own fields
    MAYBE = 'maybe'


@dataclass(frozen=True)
class Fixed:
    """The tables the metatables of some sites' tables always hold as __index, by site."""
    handlers: frozenset[int]
    metatables: Metatables


@dataclass(frozen=True)
class Through:
    """A read that, where the table has nothing, reads the key from the table its metatable holds as __index: every
    metatable its tables have holds a table as __index from when it is built, never nil or anything but a table.
    index reads that table from the metatable, and inherited reads the key from it, so the read goes straight to
    the table that holds the key rather than walking there; where a table may have no metatable, it gives nil."""
    index: 'Read'
    inherited: 'Read'
    metatables: Metatables


@dataclass(frozen=True)
class Global:
    """A read that, where the table has nothing, reads the cart's global of the key: every metatable its tables
    have holds the global table as __index from when it is built, never anything else, and the global table's
    fields are the globals."""
    key: bytes
    metatables: Metatables


@dataclass(frozen=True)
class Read:
    key: bytes
    placement: Placement
    absent: Absence | Inherit | Through | Global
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
    # the tables the metatables of these sites hold as __index when each metatable surely holds a table there
    # (Through), None when one may not
    fixed: Callable[[frozenset[int]], Optional[Fixed]] = lambda _sites: None
    # the site of the global table, when the cart keeps every global it names in a slot of its own
    globals: Optional[int] = None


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


class Chain(Enum):
    # a read that nothing walks to may go straight to the table that holds its key
    DIRECT = 'direct'
    # one the runtime's walk reaches, through the rows of every level below it
    WALKED = 'walked'


def read(sites: frozenset[int], key: bytes, tables: Tables, mode: IndexMode = IndexMode.LUA,
         followed: frozenset[frozenset[int]] = frozenset(), chain: Chain = Chain.DIRECT) -> Optional[Read]:
    """A read of key from tables of these sites; a raw one asks no metatable. followed holds the sites of the tables
    the read already went through on its way up __index tables."""
    found = placement(sites, key, tables)
    if found is None:
        return None
    if any(tables.held(site, key) for site in sites if key not in tables.keys.get(site, ())):
        return Read(key, found, Absence.LOOKUP, sites)
    if mode == IndexMode.RAW:
        return Read(key, found, Absence.NIL, sites)
    return Read(key, found, absence(sites, key, tables, followed | {sites}, chain), sites)


def absence(sites: frozenset[int], key: bytes, tables: Tables, followed: frozenset[frozenset[int]],
            chain: Chain = Chain.DIRECT) -> Absence | Inherit | Through | Global:
    """What a read finds where its table has nothing, its own other keys aside."""
    fixed = fixed_absence(sites, key, tables, followed) if chain == Chain.DIRECT else None
    if fixed is not None:
        return fixed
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
    inherited = read(handlers, key, tables, IndexMode.LUA, followed, Chain.WALKED) \
        or Read(key, Missing(), Absence.LOOKUP, handlers)
    if inherited == Read(key, Missing(), Absence.NIL, handlers):
        return Absence.NIL
    return Inherit(found, inherited)


def fixed_absence(sites: frozenset[int], key: bytes, tables: Tables,
                  followed: frozenset[frozenset[int]]) -> Optional[Through | Global]:
    """A read through metatables that always hold a table as __index, straight to the one that holds the key."""
    fixed = tables.fixed(sites)
    if fixed is None or fixed.handlers in followed:
        return None
    handlers = fixed.handlers
    if tables.globals is not None and handlers == {tables.globals}:
        return Global(key, fixed.metatables)
    if tables.globals in handlers:
        return None
    metatables = frozenset().union(*(tables.metatables(site) or frozenset() for site in sites))
    if not all(b"__index" in tables.keys.get(site, ()) for site in metatables):
        return None
    index = read(metatables, b"__index", tables, IndexMode.RAW)
    inherited = read(handlers, key, tables, IndexMode.LUA, followed)
    if index is None or inherited is None or index.absent != Absence.NIL:
        return None
    if inherited == Read(key, Missing(), Absence.NIL, handlers):
        return None
    return Through(index, inherited, fixed.metatables)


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
