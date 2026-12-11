"""What the value flow, and the passes after it that decide the C, found of a cart, as facts named by the source rather
than by the solve, so the findings of two solvers can be compared fact by fact.

usage: python -m lbw.solution dump CART [--api header.h:MACRO:PREFIX:DIRECT]... -o OUT.json
       python -m lbw.solution compare OLD.json NEW.json

compare lists every fact that got wider from OLD to NEW, and those that got narrower apart, and fails if any got
wider. A fact is what codegen reads: what a solve keeps apart per context only shows in it as the join codegen reads
over a function's contexts, or over a constructor's sites.
"""
import argparse
import json
import sys
from dataclasses import dataclass
from enum import Enum, auto
from pathlib import Path
from typing import Callable, Iterable, Mapping, Optional, Sequence

from . import ir
from .c import KindChecks
from .cartfold import Folding
from .codegen import CartGen, ReturnKind
from .compile import collections_paused, generated_cart
from .effect_facts import CapturedTable, Effects, FreshTable, GlobalTable, Parameter, Reached, TableOrigin, \
    UnknownTable
from .evaluate import Evaluator, evaluator_cache, load_evaluator
from .flow_facts import FunctionFacts
from .lattice import FALSE, FUN, NIL, NUM, STR, TAB, THREAD, TRUE, Body
from .resolve import GlobalRef, Var
from .results import ResultCount
from .slots import Bound, Counting, Elements, Holds, Kept, SlotKind
from .table_writes import Key, KeyClass, Summary
from .valueflow import GLOBALS, OTHER_KEYS, REST, AbstractValue, Coroutine, EmptyIterator, Fn, Iterator, Length, Native, Num, \
    Positions, Primitive, Shuffled, SiteSet, Str, Table, ValueFlow, Walking, Worklist, WorklistOrder

FORMAT = 3
# the families each format before FORMAT has no facts of, as they came later
LATER_FAMILIES = {1: frozenset({"escaped", "escaped values", "escapes", "escaped lookup"}),
                  2: frozenset({"escaped lookup"})}


class Order(Enum):
    """How a fact of a family gets wider."""
    # a set of abstract values, which gets wider by gaining one, and wider in kind by gaining a lattice kind
    VALUES = auto()
    # a set of names of what may happen, which gets wider by gaining one
    MAY = auto()
    # a set of names of what surely holds, which gets wider by losing one
    MUST = auto()
    # a result count, wider once it varies or is first found
    COUNT = auto()
    # where a constructor's tables are built, wider towards the heap
    PLACEMENT = auto()
    # how a slot or an array part keeps its values (slots.Elements), wider as it admits more
    KEPT = auto()
    # how a function's native entry gives its result, wider as it gives more kinds, and widest with no entry at all
    NATIVE = auto()


class Category(Enum):
    VALUES = "values"
    KINDS = "kinds"
    REACHED = "reached"
    COUNTS = "result counts"
    PLACEMENT = "placement"
    SLOT_KINDS = "slot kinds"
    ITERATORS = "iterators"
    ELEMENTS = "elements"
    KEEPS_SIZES = "keeps_sizes"
    METATABLES = "metatables"
    CONSTRUCTED = "constructed"
    INITIALIZED = "initialized"
    COROUTINES = "coroutines"
    READS_AND_WRITES = "reads and writes"
    NATIVE_ENTRIES = "native entries"
    # what escaped and what held the escaped values of a kind rather than each (valueflow.Escaped): no fact of how
    # wide a set is, as the escaped values stand for themselves, but what to look at for why a set is as wide
    ESCAPED = "escaped"
    # a must fact, placement or slot found on one side only, which neither side's order compares
    UNMATCHED = "unmatched"


@dataclass(frozen=True)
class Family:
    order: Order
    category: Category

    @property
    def holds_sets(self) -> bool:
        """Whether its facts are sets of names, or one value of a lattice that isn't a set (a count, a placement, a
        kept kind, a native entry's result)."""
        return self.order in (Order.VALUES, Order.MAY, Order.MUST)


FAMILIES: dict[str, Family] = {
    # per function, joined over its contexts: per body where codegen reads them per body
    "value": Family(Order.VALUES, Category.VALUES),
    "bundle": Family(Order.VALUES, Category.VALUES),
    "parameter": Family(Order.VALUES, Category.VALUES),
    "result": Family(Order.VALUES, Category.VALUES),
    "method": Family(Order.VALUES, Category.VALUES),
    "operator": Family(Order.VALUES, Category.VALUES),
    "variable": Family(Order.VALUES, Category.VALUES),
    # the lattice kinds codegen reads of each value per body, which rules after the solve can narrow
    "kind": Family(Order.VALUES, Category.KINDS),
    "count": Family(Order.COUNT, Category.COUNTS),
    "reached": Family(Order.MAY, Category.REACHED),
    "edges": Family(Order.MAY, Category.REACHED),
    "invoked": Family(Order.MAY, Category.REACHED),
    "through values": Family(Order.MAY, Category.REACHED),
    "walk": Family(Order.MAY, Category.ITERATORS),
    "found elements": Family(Order.MUST, Category.ELEMENTS),
    "kept elements": Family(Order.MUST, Category.ELEMENTS),
    "coroutine functions": Family(Order.MAY, Category.COROUTINES),
    "coroutine bodies": Family(Order.MAY, Category.COROUTINES),
    "effects": Family(Order.MAY, Category.READS_AND_WRITES),
    "table writes": Family(Order.MAY, Category.READS_AND_WRITES),
    "placement": Family(Order.PLACEMENT, Category.PLACEMENT),
    "result placement": Family(Order.PLACEMENT, Category.PLACEMENT),
    "frame holders": Family(Order.MAY, Category.PLACEMENT),
    "native": Family(Order.NATIVE, Category.NATIVE_ENTRIES),
    # per site: a constructor's, joined over its contexts' sites, a builtin call's over its contexts', the globals'
    "field": Family(Order.VALUES, Category.VALUES),
    "lookup": Family(Order.VALUES, Category.VALUES),
    "strings": Family(Order.VALUES, Category.VALUES),
    "others": Family(Order.VALUES, Category.VALUES),
    "keys": Family(Order.VALUES, Category.VALUES),
    "elements": Family(Order.VALUES, Category.VALUES),
    "metatable": Family(Order.VALUES, Category.VALUES),
    "coroutine body": Family(Order.VALUES, Category.VALUES),
    "lengths": Family(Order.MAY, Category.ELEMENTS),
    "resized": Family(Order.MAY, Category.ELEMENTS),
    "scattered": Family(Order.MAY, Category.ELEMENTS),
    "keyed": Family(Order.MAY, Category.ELEMENTS),
    "dense": Family(Order.MUST, Category.ELEMENTS),
    "made": Family(Order.MAY, Category.CONSTRUCTED),
    "keeps_sizes": Family(Order.MAY, Category.KEEPS_SIZES),
    "protected": Family(Order.MAY, Category.METATABLES),
    "metatabled": Family(Order.MUST, Category.METATABLES),
    "constructed": Family(Order.MUST, Category.CONSTRUCTED),
    "pinned": Family(Order.MUST, Category.PLACEMENT),
    "slot": Family(Order.KEPT, Category.SLOT_KINDS),
    "element kind": Family(Order.KEPT, Category.SLOT_KINDS),
    # the cart's
    "initialized": Family(Order.MUST, Category.INITIALIZED),
    "cart names": Family(Order.MAY, Category.VALUES),
    # by lattice kind, its escaped values; the writes they escape by, by function and line; and by fact, the kinds
    # whose escaped values its node held as one bit
    "escaped values": Family(Order.MAY, Category.ESCAPED),
    "escapes": Family(Order.MAY, Category.ESCAPED),
    "escaped": Family(Order.MAY, Category.ESCAPED),
    # by name and mode, what reading it from any escaped table gives, which a read through the bit of escaped tables
    # takes rather than each escaped table's lookup: those hold only what reads naming the table take
    "escaped lookup": Family(Order.VALUES, Category.ESCAPED),
}

SET_FAMILIES = [family for family, kind in FAMILIES.items() if kind.holds_sets]
ONE_FAMILIES = [family for family, kind in FAMILIES.items() if not kind.holds_sets]


@dataclass(frozen=True)
class Solution:
    cart: str
    # by family, then by what holds the fact, named by the source: the families whose facts are sets of names
    sets: dict[str, dict[str, frozenset[str]]]
    # and the families whose facts are one value each
    ones: dict[str, dict[str, str]]
    # where in the source each function, constructor and value is, by its name, for reading a comparison
    places: dict[str, str]


# ---- naming ----

PLACES = {ir.HeapStorage: "heap", ir.FrameStorage: "frame", ir.ArenaStorage: "arena", ir.CallerStorage: "caller"}


def _bytes(name: bytes) -> str:
    return "s:" + repr(name)[2:-1]


def _key(key: Key) -> str:
    if isinstance(key, KeyClass):
        return key.name
    if isinstance(key, int):
        return f"n:{key}"
    return _bytes(key)


def _value_index(value: object) -> str:
    assert isinstance(value, ir.Value), value
    return f"v{value.index}"


def _kept(kept: Elements) -> str:
    if isinstance(kept, Bound):
        return kept.name
    return f"{kept.kind.name}/{kept.counting.name}"


class _Names:
    """The source's names for what the solve numbers: functions by their place in the source, constructor sites by
    their expression's, builtin sites by the call making them, variables by their declaration."""

    def __init__(self, cart: CartGen, flow: ValueFlow):
        self.builtin_sites = {site: self.builtin_site(key) for site, key in flow.builtin_sites.items()}
        # a call the solve folded makes its table as a constructor, named as the call's site still, which a solve
        # that didn't fold it has
        self.builtin_sites |= {op.source.expression: self.builtin_site(("call", fid, result))
                               for (fid, result), call in flow.folded_calls.items()
                               for op in call.operations if isinstance(op, ir.Allocate)}
        infos = [cart.res.main, *cart.res.functions.values()]
        self.variables: dict[int, Var] = {id(var): var for info in infos for var in [*info.params, *info.locals]}

    @staticmethod
    def builtin_site(key: tuple[object, ...]) -> str:
        match key:
            case ("call", int(function), ir.Value(index)):
                return f"b{function}.v{index}"
            case ("cocreate", int(function), ir.Value(index)):
                return f"co{function}.v{index}"
            case ("native", str(name)):
                return f"native.{name}"
        raise ValueError(f"no name for the builtin site of {key}")

    def site(self, site: int) -> str:
        if site == GLOBALS:
            return "G"
        found = self.builtin_sites.get(site)
        if found is not None:
            return found
        # every other site is a constructor's, folded ones numbered below the globals
        return f"c{site}"

    @staticmethod
    def var(var: Var) -> str:
        return f"f{var.func.index}.{var.name}#{var.ordinal}"

    def variable(self, held: int) -> str:
        return self.var(self.variables[held])

    def value(self, value: object) -> str:
        match value:
            case Primitive():
                return value.value
            case Str(text):
                return _bytes(text)
            case Num(bits):
                return f"num:{bits:#x}"
            case Table(site):
                return f"t:{self.site(site)}"
            case Fn(function):
                return f"f:f{function}"
            case Native(name):
                return f"n:{name}"
            case Iterator(site):
                return f"i:{self.site(site)}"
            case EmptyIterator(kind):
                return f"e:{kind.name.lower()}"
            case Coroutine(site):
                return f"co:{self.site(site)}"
            case Walking(kind):
                return "walk:calling" if kind is None else f"walk:{kind.name}"
            case Length(n):
                return "len:?" if n is None else f"len:{n}"
        raise TypeError(f"no name for the abstract value {value!r}")

    def values(self, values: Iterable[AbstractValue]) -> frozenset[str]:
        return frozenset(self.value(value) for value in values)

    def origin(self, origin: TableOrigin) -> str:
        match origin:
            case Parameter(index):
                return f"p{index}"
            case Reached(index):
                return f"reached p{index}"
            case GlobalTable(binding):
                return f"global {binding.name}"
            case CapturedTable(var):
                return f"captured {self.var(var)}"
            case FreshTable(site):
                return f"fresh {self.site(site)}"
            case UnknownTable():
                return "unknown"
        raise TypeError(origin)


# ---- the dump ----

class _Facts:
    def __init__(self) -> None:
        self.sets: dict[str, dict[str, frozenset[str]]] = {family: {} for family in SET_FAMILIES}
        self.ones: dict[str, dict[str, str]] = {family: {} for family in ONE_FAMILIES}

    def may(self, family: str, key: str, names: Iterable[str]) -> None:
        """A set that is empty unless found, so an empty one is left out: a fact a solve didn't find is no fact."""
        assert FAMILIES[family].order in (Order.VALUES, Order.MAY), family
        found = frozenset(names)
        if not found:
            return
        held = self.sets[family].get(key)
        self.sets[family][key] = found if held is None else held | found

    def must(self, family: str, key: str, names: Iterable[str]) -> None:
        assert FAMILIES[family].order == Order.MUST, family
        assert key not in self.sets[family], (family, key)
        self.sets[family][key] = frozenset(names)

    def one(self, family: str, key: str, fact: str) -> None:
        assert self.ones[family].get(key, fact) == fact, (family, key, fact)
        self.ones[family][key] = fact


def _lines(function: ir.Function[ir.Lowered]) -> dict[ir.Value, int]:
    """The source line each value of the function is made on."""
    found = {}
    line = 0
    for block in function.blocks + function.unreachable:
        for op in block.operations:
            if isinstance(op, ir.Line):
                line = op.number
            for value in ir.results(op):
                found[value] = line
    return found


def _places(cart: CartGen, functions: Iterable[ir.Function[ir.Lowered]]) -> dict[str, str]:
    places = {}
    for info in [cart.res.main, *cart.res.functions.values()]:
        places[f"f{info.index}"] = "main chunk" if info.node is None else \
            f"{info.node.name or 'function'} at line {info.node.line}"
    for function in functions:
        lines = _lines(function)
        for value, line in lines.items():
            places[f"f{function.index} v{value.index}"] = f"line {line}"
        for block in function.blocks + function.unreachable:
            for op in block.operations:
                if isinstance(op, ir.Allocate):
                    places[f"c{op.source.expression}"] = f"line {lines[op.result]}"
    return places


def _bodies(flow: ValueFlow, fid: int) -> list[Body]:
    return [body for body in Body if flow.body_contexts(fid, body)]


def _constructor_values(function: ir.Function[ir.Lowered], names: _Names) -> dict[ir.Value, str]:
    """The keys a constructor stores under, and what it stores there, named by its site and key rather than by
    their numbers."""
    # a folded table's keys come in the order the evaluator's table kept them, which another solve of the same
    # cart can have changed, numbering the same constants differently
    sites = {op.result: op.source.expression for block in function.blocks for op in block.operations
             if isinstance(op, ir.Allocate)}
    constants = {op.result: op.value for block in function.blocks for op in block.operations
                 if isinstance(op, ir.Constant)}
    found: dict[ir.Value, str] = {}
    named = set()
    for block in function.blocks:
        for op in block.operations:
            if not isinstance(op, ir.StoreIndex) or op.slot is None or op.owner not in sites or op.key not in constants:
                continue
            key = repr(constants[op.key]).replace(" ", "\\x20")
            site = names.site(sites[op.owner])
            if (site, key) in named:
                continue
            named.add((site, key))
            found[op.key] = f"{site}.key[{key}]"
            found[op.value] = f"{site}[{key}]"
    return found


def _function_facts(facts: _Facts, names: _Names, cart: CartGen, flow: ValueFlow) -> None:
    infos = {info.index: info for info in [cart.res.main, *cart.res.functions.values()]}
    # the values a folded call's constants and tables are made in are no value of the cart's code, which a solve
    # that didn't fold the call has other values by the same numbers of
    folded = {(fid, value) for (fid, _), call in flow.folded_calls.items() for value in call.fresh}
    stored = {(function.index, value): name for function in cart.lowered_functions.values()
              for value, name in _constructor_values(function, names).items()}
    for fid, value in flow.sets.function_values:
        if (fid, value) in folded:
            continue
        for body in _bodies(flow, fid):
            facts.may("value", f"f{fid} {body.value} {stored.get((fid, value), _value_index(value))}",
                      names.values(flow.body_value(fid, body, value)))
    for fid, position in flow.sets.function_results:
        facts.may("result", f"f{fid} r{position}", names.values(flow.result(fid, position)))
    for fid, call in flow.sets.methods:
        facts.may("method", f"f{fid} {_value_index(call)}", names.values(flow.method(fid, call)))
    for fid, operation in flow.sets.operators:
        facts.may("operator", f"f{fid} {_value_index(operation)}", names.values(flow.operator(fid, operation)))
    for fid, loop in flow.sets.walks:
        facts.may("walk", f"f{fid} loop{loop}", names.values(flow.walks(fid, loop)))
    for variable in flow.sets.variables:
        facts.may("variable", names.variable(variable), names.values(flow.variable(names.variables[variable])))
    for context, value in flow.bundles:
        for body in _bodies(flow, context.function):
            for position in range(REST + 1):
                facts.may("bundle", f"f{context.function} {body.value} {_value_index(value)} #{position}",
                          names.values(flow.body_bundle(context.function, body, value, position)))
    for fid, info in infos.items():
        for body in _bodies(flow, fid):
            contexts = flow.body_contexts(fid, body)
            for index in range(len(info.params)):
                facts.may("parameter", f"f{fid} {body.value} p{index}",
                          names.values(value for context in contexts for value in flow.context_parameter(context, index)))
            facts.may("reached", f"f{fid} {body.value}",
                      (f"b{block}.{position}" for block, position in flow.reached(fid, body).positions))
            facts.may("edges", f"f{fid} {body.value}", (f"b{source}>b{target}" for source, target in flow.edges(fid, body)))
            returned = flow.return_count(fid, body)
            if returned is not None:
                facts.one("count", f"f{fid} {body.value} return", _count(returned))
    facts.may("invoked", "functions", (f"f{fid}" for fid in flow.invoked))
    facts.may("through values", "functions", (f"f{fid}" for fid in flow.through_values))
    facts.may("coroutine functions", "functions", (f"f{fid}" for fid in flow.coroutine_functions()))
    facts.may("coroutine bodies", "functions", (f"f{fid}" for fid in flow.coroutine_bodies()))
    facts.must("initialized", "globals", flow.initialized)
    facts.may("cart names", "cart", [*map(_bytes, flow.cart_names.names), *(["unknown"] if flow.cart_names.unknown else [])])


def _escape_facts(facts: _Facts, names: _Names, flow: ValueFlow) -> None:
    escapes = flow.escapes
    for escaping in escapes.values:
        facts.may("escaped values", _KIND_NAMES[escaping], names.values(flow.escaped(escaping)))
    facts.may("escapes", "G", (f"f{function} line {line}" for function, line in escapes.sources))
    for k, mode in flow.sets.escaped_lookups:
        # as a lookup at known positions (_site_facts)
        if isinstance(k, Positions):
            continue
        shown = "other" if k == OTHER_KEYS else names.value(k)
        facts.may("escaped lookup", f"{shown} {mode.name}", names.values(flow.escaped_lookup(k, mode)))
    for (family, key), kinds in escapes.held.items():
        match family, key:
            case "function_values", (int(function), ir.Value() as value):
                name = f"value f{function} {_value_index(value)}"
            case "function_results", (int(function), int(position)):
                name = f"result f{function} r{position}"
            case "bundle_positions", (int(function), ir.Value() as value, int(position)):
                name = f"bundle f{function} {_value_index(value)} #{position}"
            case "parameters", (int(function), int(index)):
                name = f"parameter f{function} p{index}"
            case "variables", int(variable):
                name = f"variable {names.variable(variable)}"
            case "fields", (int(site), bytes(field_name)):
                name = f"field {names.site(site)} {_bytes(field_name)}"
            case "lookups", (int(site), looked, ir.IndexMode() as mode):
                if isinstance(looked, Positions):
                    continue
                shown = "other" if looked == OTHER_KEYS else names.value(looked)
                name = f"lookup {names.site(site)} {shown} {mode.name}"
            case "escaped_lookups", (looked, ir.IndexMode() as mode):
                if isinstance(looked, Positions):
                    continue
                shown = "other" if looked == OTHER_KEYS else names.value(looked)
                name = f"escaped lookup {shown} {mode.name}"
            case "site_sets", (SiteSet() as site_family, int(site)):
                name = f"{site_family.value} {names.site(site)}"
            case _:
                raise AssertionError((family, key))
        facts.may("escaped", name, (kind_name for bit, kind_name in _KIND_NAMES.items() if kinds & bit))


def _count(count: ResultCount) -> str:
    return "varying" if count.value is None else str(count.value)


def _site_facts(facts: _Facts, names: _Names, cart: CartGen, flow: ValueFlow) -> None:
    families = {SiteSet.ELEMENTS: "elements", SiteSet.STRINGS: "strings", SiteSet.OTHERS: "others",
                SiteSet.KEYS: "keys", SiteSet.METATABLES: "metatable", SiteSet.LENGTHS: "lengths",
                SiteSet.BODIES: "coroutine body"}
    sites: set[int] = set()
    for site, field_name in flow.sets.fields:
        facts.may("field", f"{names.site(site)} {_bytes(field_name)}", names.values(flow.field(site, field_name)))
        sites.add(site)
    for site, looked, mode in flow.sets.lookups:
        # reads at known positions look up keys a solve without positions has no lookups of; what they find is
        # in what their results hold
        if isinstance(looked, Positions):
            continue
        looked_up = "other" if looked == OTHER_KEYS else names.value(looked)
        facts.may("lookup", f"{names.site(site)} {looked_up} {mode.name}", names.values(flow.lookup(site, looked, mode)))
        sites.add(site)
    for site_family, site in flow.sets.site_sets:
        if site_family in families:
            facts.may(families[site_family], names.site(site), names.values(flow.site_set(site_family, site)))
            sites.add(site)
    sites |= {value.site for value in flow.values if isinstance(value, Table)}
    # a builtin call's sites in each of its contexts are one site to the dump: it is one only where every one is
    joined: dict[str, list[int]] = {}
    for site in sites:
        joined.setdefault(names.site(site), []).append(site)
    # a site no value holds is one the solve found no code making, whose facts of other families it has none of
    facts.may("made", "sites", joined)
    for family, holds in (("resized", flow.resized), ("scattered", flow.scattered), ("keeps_sizes", flow.keeps_sizes),
                          ("protected", flow.protected), ("keyed", flow.keyed_sites.__contains__)):
        facts.may(family, "sites", (name for name, members in joined.items() if any(holds(site) for site in members)))
    for family, surely in (("dense", flow.dense_sites), ("metatabled", flow.metatabled), ("pinned", cart.pinned)):
        facts.must(family, "sites", (name for name, members in joined.items() if all(site in surely for site in members)))
    # the names of each site's fields no read can find missing
    fields: dict[int, list[bytes]] = {}
    for site, field_name in flow.sets.fields:
        fields.setdefault(site, []).append(field_name)
    constructed: dict[str, list[frozenset[bytes]]] = {}
    for site in flow.absence:
        present = frozenset(name for name in fields.get(site, ()) if not flow.absent(site, name))
        constructed.setdefault(names.site(site), []).append(present)
    for site_name, each in constructed.items():
        facts.must("constructed", site_name, map(_bytes, frozenset.intersection(*each)))
    for site, keys in cart.type_summaries.shape_keys.items():
        layout = cart.arranged[keys]
        for key, kept in zip(layout.keys, layout.kinds, strict=True):
            facts.one("slot", f"{names.site(site)} {_bytes(key)}", _kept(kept))
    for site, elements in cart.element_kinds.items():
        facts.one("element kind", names.site(site), _kept(elements))


def _effects(names: _Names, effect: Effects) -> list[str]:
    found = [f"global read {binding.name}" for binding in effect.global_reads]
    found += [f"global write {binding.name}" for binding in effect.global_writes]
    found += [f"captured write {names.var(var)}" for var in effect.captured_writes]
    for kind, origins in (("table write", effect.table_writes),
                          ("array write", effect.array_writes)):
        found += [f"{kind} {names.origin(origin)}" for origin in origins]
    flags = {"callbacks": effect.callbacks, "suspends": effect.suspends, "unknown": effect.unknown,
             "external": effect.external, "allocates": effect.allocates, "may error": effect.may_error}
    return found + [flag for flag, holds in flags.items() if holds]


def _table_writes(names: _Names, summary: Summary) -> list[str]:
    found = ["anything"] if summary.anything else []
    found += [f"older {names.site(site)} {_key(key)}" for site, keys in summary.older.items() for key in keys]
    found += [f"passed p{index} {names.site(site)} {_key(key)}"
              for index, sites in summary.passed.items() for site, keys in sites.items() for key in keys]
    return found


def _store(op: ir.StoreIndex[ir.Lowered]) -> str:
    return f"v{op.owner.index}[v{op.key.index}]=v{op.value.index}"


def _body_facts(facts: _Facts, fid: int, body: Body, found: FunctionFacts) -> None:
    for value, held in found.values.items():
        facts.may("kind", f"f{fid} {body.value} v{value.index}", (name for bit, name in _KIND_NAMES.items() if held & bit))
    for value, count in found.counts.items():
        if count is not None:
            facts.one("count", f"f{fid} {body.value} v{value.index}", _count(count))
    facts.must("found elements", f"f{fid} {body.value}", (f"v{value.index}" for value in found.found_elements))
    stores = {id(op): op for block in found.function.blocks for op in block.operations if isinstance(op, ir.StoreIndex)}
    facts.must("kept elements", f"f{fid} {body.value}", (_store(stores[op]) for op in found.kept_elements))


def _pass_facts(facts: _Facts, names: _Names, cart: CartGen) -> None:
    for (fid, body), found in cart.analyses.bodies.items():
        _body_facts(facts, fid, body, found)
    for fid, record in cart.type_summaries.functions.items():
        if record.effect is not None:
            facts.may("effects", f"f{fid}", _effects(names, record.effect))
    for fid, summary in cart.table_writes.summaries.items():
        facts.may("table writes", f"f{fid}", _table_writes(names, summary))
    for fid, plan in cart.allocations.items():
        for role, function in (("normal", plan.normal), ("caller", plan.caller)):
            if function is None:
                continue
            for block in function.blocks:
                for op in block.operations:
                    if isinstance(op, ir.Allocate):
                        facts.one("placement", f"f{fid} {role} v{op.result.index}", PLACES[type(op.storage)])
                    elif isinstance(op, (ir.Call, ir.Compute)):
                        facts.one("result placement", f"f{fid} {role} v{op.result.index}",
                                  PLACES[type(op.result_storage)])
    facts.may("frame holders", "cart", (names.site(site) for site in cart.frame_holders))
    for fid, entry in cart.native_functions.items():
        facts.one("native", f"f{fid}", entry.result.name)


def solution(cart: CartGen, name: str) -> Solution:
    """The facts of a cart its generator found once it generated the cart's C."""
    flow = cart.type_summaries.flow
    assert flow is not None, "generating a cart solves its value flow"
    names = _Names(cart, flow)
    facts = _Facts()
    _function_facts(facts, names, cart, flow)
    _site_facts(facts, names, cart, flow)
    # an unknown length is any length, so what other lengths a site's tables are built at tells nothing more
    # (valueflow.ArrayFacts.within), and the solve stops looking for them once it has one
    lengths = facts.sets["lengths"]
    for site, held in lengths.items():
        if "len:?" in held:
            lengths[site] = frozenset({"len:?"})
    _pass_facts(facts, names, cart)
    _escape_facts(facts, names, flow)
    return Solution(name, facts.sets, facts.ones, _places(cart, cart.lowered_functions.values()))


def dump(evaluator: Evaluator, source: str, name: str, apis: Sequence[tuple[Path, str, str, str]],
         order: WorklistOrder = Worklist.QUEUED) -> Solution:
    """The facts of the cart's Lua as its compile finds them, solving in the order given."""
    with collections_paused():
        cart, _ = generated_cart(evaluator, source, apis, source_name=f"{name}.lua",
                                 kind_checks=KindChecks.TRUSTED, folding=Folding.BUILTINS_AND_FUNCTIONS, order=order)
        return solution(cart, name)


# ---- reading and writing ----

def to_json(found: Solution) -> str:
    """JSON with a line for each fact, so two dumps diff fact by fact too."""
    def entries(held: Mapping[str, object]) -> str:
        return ",\n".join(f"  {json.dumps(key)}: {json.dumps(value)}" for key, value in sorted(held.items()))
    def held(family: str) -> Mapping[str, object]:
        if FAMILIES[family].holds_sets:
            return {key: sorted(names) for key, names in found.sets[family].items()}
        return found.ones[family]
    families = ",\n".join(f"{json.dumps(family)}: {{\n{entries(held(family))}\n}}" for family in FAMILIES)
    return (f'{{"format": {FORMAT}, "cart": {json.dumps(found.cart)},\n"facts": {{\n{families}\n}},\n'
            f'"places": {{\n{entries(found.places)}\n}}}}\n')


class DumpError(ValueError):
    pass


def _strings(held: object, what: str) -> dict[str, object]:
    if not isinstance(held, dict) or not all(isinstance(key, str) for key in held):
        raise DumpError(f"{what} is not an object")
    return {str(key): value for key, value in held.items()}


def _names(held: object, what: str) -> frozenset[str]:
    if not isinstance(held, list) or not all(isinstance(name, str) for name in held):
        raise DumpError(f"{what} is not a list of names")
    return frozenset(str(name) for name in held)


def _name(held: object, what: str) -> str:
    if not isinstance(held, str):
        raise DumpError(f"{what} is not a name")
    return held


def from_json(text: str) -> Solution:
    top = _strings(json.loads(text), "the dump")
    version = top.get("format")
    if not isinstance(version, int) or version != FORMAT and version not in LATER_FAMILIES:
        raise DumpError(f"the dump is format {version!r}, not {FORMAT}")
    cart = top.get("cart")
    if not isinstance(cart, str):
        raise DumpError("the dump names no cart")
    families = _strings(top.get("facts"), "the facts")
    for family in LATER_FAMILIES.get(version, frozenset()):
        families.setdefault(family, {})
    if families.keys() != FAMILIES.keys():
        raise DumpError(f"the dump has families {sorted(families.keys() - FAMILIES.keys())} besides and lacks "
                        f"{sorted(FAMILIES.keys() - families.keys())}")
    sets = {family: {key: _names(held, f"{family} {key}") for key, held in _strings(families[family], family).items()}
            for family in SET_FAMILIES}
    ones = {family: {key: _name(held, f"{family} {key}") for key, held in _strings(families[family], family).items()}
            for family in ONE_FAMILIES}
    places = {key: place for key, place in _strings(top.get("places"), "the places").items() if isinstance(place, str)}
    return Solution(cart, sets, ones, places)


# ---- comparing ----

class Direction(Enum):
    WIDER = "wider"
    NARROWER = "narrower"
    UNMATCHED = "unmatched"
    # a fact whose constant strings moved to or from any string, or whose name's read sees the same (_seen_by_name)
    MOVED = "moved"


@dataclass(frozen=True)
class Change:
    direction: Direction
    category: Category
    family: str
    key: str
    detail: str


_KIND_PREFIXES = {"s:": STR, "num:": NUM, "t:": TAB, "f:": FUN, "n:": FUN, "i:": FUN, "e:": FUN, "co:": THREAD}
_KIND_NAMES = {NIL: "nil", FALSE: "false", TRUE: "true", NUM: "number", STR: "string", TAB: "table", FUN: "function",
               THREAD: "thread"}
_KINDS = {name: bit for bit, name in _KIND_NAMES.items()}


def _value_kinds(names: Iterable[str]) -> int:
    found = 0
    for name in names:
        prefix = name[:name.index(":") + 1] if ":" in name else ""
        found |= _KINDS[name] if not prefix else _KIND_PREFIXES[prefix]
    return found


def _kind_names(kinds: int) -> str:
    return ",".join(name for bit, name in _KIND_NAMES.items() if kinds & bit)


def _set_detail(gained: frozenset[str], lost: frozenset[str]) -> str:
    return " ".join([*(f"+{name}" for name in sorted(gained)), *(f"-{name}" for name in sorted(lost))])


def _parse_kept(name: str) -> Elements:
    if name in Bound.__members__:
        return Bound[name]
    kind, counting = name.split("/")
    return Kept(SlotKind[kind], Counting[counting])


def _admitted(kept: Kept) -> tuple[int, frozenset[Holds]]:
    """The lattice kinds and the counting of the values a kept kind can keep."""
    kinds = {SlotKind.BOXED: -1, SlotKind.MAYBE_NUMBER: NUM | NIL, SlotKind.NUMBER: NUM, SlotKind.TRUTH: NIL | FALSE | TRUE}
    handle = kept.kind.facts.handle
    held = kinds[kept.kind] if handle is None else handle.bit | NIL
    match kept.holds:
        case Holds.NEVER_COUNTED:
            return held, frozenset({Holds.NEVER_COUNTED})
        case Holds.ALWAYS_COUNTED:
            return held, frozenset({Holds.ALWAYS_COUNTED})
    return held, frozenset(Holds)


def _kept_within(narrow: Elements, wide: Elements) -> bool:
    if narrow == wide or narrow == Bound.EMPTY or wide == Bound.MIXED:
        return True
    if not isinstance(narrow, Kept) or not isinstance(wide, Kept):
        return False
    narrow_kinds, narrow_holds = _admitted(narrow)
    wide_kinds, wide_holds = _admitted(wide)
    return not narrow_kinds & ~wide_kinds and narrow_holds <= wide_holds


PLACEMENT_RANKS = {"frame": 0, "arena": 1, "caller": 1, "heap": 2}


Compared = Optional[tuple[Direction, Optional[Category], str]]


def _within(name: str, names: frozenset[str]) -> bool:
    """Whether names covers name without holding it: a constant within any of its kind, a cart's name within
    unknown ones, a length within an unknown one, an effect on a table a function makes within the same effect on
    any table, or a table write under a key within one under any key, or a constant key within any of its kind, a
    write to a passed table within the same write to any table the caller holds, every write within anything, and a
    loop stepping by a builtin within one calling its function at each step."""
    if name.startswith("walk:") and "walk:calling" in names:
        return True
    if name.startswith("s:") and ("string" in names or "unknown" in names) \
            or name.startswith("num:") and "number" in names or name.startswith("len:") and "len:?" in names:
        return True
    effect, fresh, _ = name.partition(" fresh ")
    if fresh:
        return f"{effect} unknown" in names
    # older SITE KEY, passed pN SITE KEY (_table_writes)
    words = {"older": 2, "passed": 3}.get(name.partition(" ")[0])
    if words is None:
        return False
    parts = name.split(" ", words)
    if len(parts) <= words:
        return False
    if "anything" in names:
        return True
    key = parts[words]
    # a write to the table passed as a parameter is one to a table the caller holds, which older writes cover
    writes = [" ".join(parts[:words])] + ([f"older {parts[2]}"] if parts[0] == "passed" else [])
    return any(f"{written} {key}" in names and written != " ".join(parts[:words]) or f"{written} ANY" in names
               or key.startswith("s:") and f"{written} STRINGS" in names
               or key.startswith("n:") and f"{written} NUMBERS" in names for written in writes)


def _compare_sets(order: Order, old: Optional[frozenset[str]], new: Optional[frozenset[str]]) -> Compared:
    """How a set fact changed, with the category it changed in where its family's isn't it, or None if it didn't."""
    if old == new:
        return None
    if order == Order.MUST and (old is None or new is None):
        return Direction.UNMATCHED, Category.UNMATCHED, "only in the old" if new is None else "only in the new"
    before = old or frozenset()
    after = new or frozenset()
    # a constant string is among a set holding any string, and a constant number among one holding any number
    gained = frozenset(k for k in after - before if not _within(k, before))
    lost = frozenset(k for k in before - after if not _within(k, after))
    if not gained and not lost:
        return Direction.MOVED, None, _set_detail(after - before, before - after)
    detail = _set_detail(gained, lost)
    widens = bool(lost) if order == Order.MUST else bool(gained)
    direction = Direction.WIDER if widens else Direction.NARROWER
    if order != Order.VALUES:
        return direction, None, detail
    changed = gained if widens else lost
    kinds = _value_kinds(changed) & ~_value_kinds(before if widens else after)
    if kinds:
        return direction, Category.KINDS, f"{'+' if widens else '-'}{_kind_names(kinds)}: {detail}"
    return direction, None, detail


def _compare_ones(order: Order, old: Optional[str], new: Optional[str]) -> Compared:
    """How a fact holding one value changed, as _compare_sets says of a set."""
    if old == new:
        return None
    detail = f"{old or '(none)'} -> {new or '(none)'}"
    match order:
        case Order.COUNT:
            if new is None or old == "varying":
                return Direction.NARROWER, None, detail
            return Direction.WIDER, None, detail
        case Order.PLACEMENT:
            if old is None or new is None:
                return Direction.UNMATCHED, Category.UNMATCHED, detail
            wider = PLACEMENT_RANKS[new] >= PLACEMENT_RANKS[old]
            return Direction.WIDER if wider else Direction.NARROWER, None, detail
        case Order.KEPT:
            if old is None or new is None:
                return Direction.UNMATCHED, Category.UNMATCHED, detail
            within = _kept_within(_parse_kept(new), _parse_kept(old))
            return Direction.NARROWER if within else Direction.WIDER, None, detail
        case Order.NATIVE:
            if new is None:
                return Direction.WIDER, None, detail
            if old is None:
                return Direction.NARROWER, None, detail
            gives_more = ReturnKind[new].type & ~ReturnKind[old].type
            return Direction.WIDER if gives_more else Direction.NARROWER, None, detail
    raise AssertionError(order)


def _seen_by_name(solution: Solution, family: str, key: str) -> Optional[frozenset[str]]:
    """What a read by a constant string sees of a field or lookup fact of key: what writes put under any string
    besides the name's own field, and what a read of any string finds besides the lookup of the name. A solve
    can keep a name to itself or take it as any string, so it's this two solves are compared by."""
    facts = solution.sets
    if family == "field":
        site = key.partition(" ")[0]
        return facts["field"].get(key, frozenset()) | facts["strings"].get(site, frozenset())
    site, _, rest = key.partition(" ")
    looked_up, _, mode = rest.rpartition(" ")
    if not looked_up.startswith("s:"):
        return facts["lookup"].get(key)
    found = facts["lookup"].get(key)
    anything = facts["lookup"].get(f"{site} string {mode}")
    if found is None or anything is None:
        return found if found is not None else anything
    # a read whose key the solve took as any string can be one by this name as well: which reads list the name
    # among their keys besides any string is no fact of what a read of it finds
    return found | anything


def _read_by_escaped_lookup(solution: Solution, other: Solution, key: str) -> bool:
    """Whether what other's lookup of key holds beyond solution's is within what solution's reads of the name from any
    escaped table take (escaped lookup), the site being an escaped table's: such a read takes the name's escaped
    lookup rather than each escaped table's own, which then holds only what reads naming the table take, if any. A
    read of any string from them can be one by the name as well (_seen_by_name)."""
    held = solution.sets["lookup"].get(key, frozenset())
    beyond = [name for name in other.sets["lookup"].get(key, frozenset()) if name not in held and not _within(name, held)]
    if not beyond:
        return True
    site, _, read = key.partition(" ")
    if f"t:{site}" not in solution.sets["escaped values"].get(_KIND_NAMES[TAB], frozenset()):
        return False
    looked_up, _, mode = read.rpartition(" ")
    lookups = solution.sets["escaped lookup"]
    shared = lookups.get(read, frozenset()) | (lookups.get(f"string {mode}", frozenset())
                                               if looked_up.startswith("s:") else frozenset())
    return all(name in shared or _within(name, shared) for name in beyond)


def _value_place(key: str) -> Optional[str]:
    """The place of the value a fact's key names, as "f<function> v<value>", if it names one."""
    parts = key.split(" ")
    if len(parts) < 2 or not parts[0].startswith("f") or not parts[-1].startswith("v"):
        return None
    return f"{parts[0]} {parts[-1]}"


def _reached_functions(solution: Solution) -> frozenset[str]:
    """The functions a solve reaches: those it has a value of."""
    return frozenset(key.partition(" ")[0] for key in solution.sets["value"])


def _must_or_unreached(family: str, solution: Solution, other: Solution, key: str) -> Optional[frozenset[str]]:
    """A must fact, with what the other solve has in it taken as held where this one never reaches it: a site no
    value of this one holds, a load or store whose table it has no value of. A load found within its table counts
    as found as well where this one's value of it is one constant: it folds them, and no load is left to test."""
    held = solution.sets[family].get(key)
    if held is None:
        return None
    missing = other.sets[family].get(key, frozenset()) - held
    values = solution.sets["value"]
    made = solution.sets["made"].get("sites", frozenset())
    match family:
        case "dense" | "metatabled" | "pinned":
            return held | {site for site in missing if site not in made}
        case "constructed" if key not in made:
            return held | missing
        case "kept elements":
            return held | {store for store in missing if f"{key} {store.partition('[')[0]}" not in values}
        case "found elements":
            return held | {load for load in missing
                           if f"{key} {load}" not in values
                           or len(found := values[f"{key} {load}"]) == 1 and _constant(next(iter(found)))}
    return held


def _constant(name: str) -> bool:
    return name.startswith(("num:", "s:")) or name in ("nil", "true", "false")


def compare(old: Solution, new: Solution) -> list[Change]:
    """The facts that changed, a name's field or lookup judged by what reading the name sees (_seen_by_name), with
    those that only moved between a name and any string as MOVED, and those of a value only one side's code has
    (a folded call's, say) as UNMATCHED."""
    changes = []
    reached = [_reached_functions(old), _reached_functions(new)]
    for family, kind in FAMILIES.items():
        if kind.category == Category.ESCAPED:
            continue
        keys = (old.sets[family].keys() | new.sets[family].keys() if kind.holds_sets
                else old.ones[family].keys() | new.ones[family].keys())
        for key in sorted(keys):
            function = key.partition(" ")[0]
            # a function the new solve finds no way to reach has none of the facts the old one gave it
            if function.startswith("f") and function[1:].isdigit() and function in reached[0] - reached[1]:
                changes.append(Change(Direction.UNMATCHED, Category.UNMATCHED, family, key,
                                      "a function only the old reaches"))
                continue
            place = _value_place(key)
            if place is not None and (place in old.places) != (place in new.places):
                changes.append(Change(Direction.UNMATCHED, Category.UNMATCHED, family, key,
                                      "a value only the old has" if place in old.places else
                                      "a value only the new has"))
                continue
            if kind.order == Order.MUST:
                changed = _compare_sets(kind.order, _must_or_unreached(family, old, new, key),
                                        _must_or_unreached(family, new, old, key))
            elif kind.holds_sets:
                changed = _compare_sets(kind.order, old.sets[family].get(key), new.sets[family].get(key))
            else:
                changed = _compare_ones(kind.order, old.ones[family].get(key), new.ones[family].get(key))
            if changed is None:
                continue
            # an escaped table's lookup that one solve reads by the name's escaped lookup holds less of its own
            if family == "lookup" and _read_by_escaped_lookup(new, old, key) and _read_by_escaped_lookup(old, new, key):
                continue
            direction, category, detail = changed
            if family in ("field", "lookup"):
                seen = _compare_sets(kind.order, _seen_by_name(old, family, key), _seen_by_name(new, family, key))
                if seen is None:
                    direction = Direction.MOVED
                else:
                    direction, category, _ = seen
            changes.append(Change(direction, category or kind.category, family, key, detail))
    return changes


def _where(places: Mapping[str, str], key: str) -> str:
    parts = key.split(" ")
    found = [places[part] for part in parts if part in places]
    if len(parts) > 2 and parts[0].startswith("f") and f"{parts[0]} {parts[2]}" in places:
        found.append(places[f"{parts[0]} {parts[2]}"])
    return f" ({'; '.join(found)})" if found else ""


def escape_summary(solution: Solution) -> str:
    """How many values of each kind escaped, by how many writes, and how many facts held them as one bit."""
    values = solution.sets["escaped values"]
    if not values:
        return "nothing escaped"
    held: dict[str, int] = {}
    for kinds in solution.sets["escaped"].values():
        for kind_name in kinds:
            held[kind_name] = held.get(kind_name, 0) + 1
    return (", ".join(f"{len(names)} {kind_name}" for kind_name, names in sorted(values.items()))
            + f" escaped by {len(solution.sets['escapes'].get('G', ()))} writes; held as one bit by "
            + ", ".join(f"{count} {kind_name}" for kind_name, count in sorted(held.items())))


def report(old: Solution, new: Solution, changes: list[Change], show: Callable[[str], None]) -> None:
    show(f"{new.cart}:")
    show(f"  escaped: {escape_summary(new)}" + ("" if escape_summary(old) == escape_summary(new)
                                                 else f" (old: {escape_summary(old)})"))
    for direction in Direction:
        among = [change for change in changes if change.direction == direction]
        counts: dict[Category, int] = {}
        for change in among:
            counts[change.category] = counts.get(change.category, 0) + 1
        show(f"  {direction.value}: {len(among)}" + "".join(f", {category.value} {count}"
                                                         for category, count in counts.items()))
    for direction in Direction:
        for change in changes:
            if change.direction == direction:
                show(f"  {direction.value} [{change.category.value}] {change.family} {change.key}"
                     f"{_where(new.places | old.places, change.key)}: {change.detail}")


class Detail(Enum):
    COUNTS = "counts"
    FACTS = "facts"


def escape_report(found: Solution, detail: Detail, show: Callable[[str], None]) -> None:
    """What escaped in a dump, the writes it escaped by, and the facts holding the escaped values of a kind as one
    bit: how many of each family, or with Detail.FACTS each with its place."""
    show(f"{found.cart}: {escape_summary(found)}")
    for kind_name, names in sorted(found.sets["escaped values"].items()):
        show(f"  {kind_name}: {len(names)}: {' '.join(sorted(names))}")
    for write in sorted(found.sets["escapes"].get("G", frozenset())):
        function = write.partition(" ")[0]
        show(f"  escapes by the write at {write.partition(' ')[2]} in {function} ({found.places.get(function, '?')})")
    families: dict[str, int] = {}
    for key in found.sets["escaped"]:
        family = key.partition(" ")[0]
        families[family] = families.get(family, 0) + 1
    if families:
        show("  held as one bit: " + ", ".join(f"{family} {count}" for family, count in sorted(families.items())))
    if detail == Detail.COUNTS:
        return
    for key, kinds in sorted(found.sets["escaped"].items()):
        named = key.partition(" ")[2]
        line = found.places.get(" ".join(named.split(" ")[:2]))
        show(f"  {key}{_where(found.places, named)}{'' if line is None else f' {line}'}: {','.join(sorted(kinds))}")


def widened(changes: Iterable[Change]) -> bool:
    return any(change.direction == Direction.WIDER for change in changes)


# ---- the command ----

def parse_order(text: str) -> WorklistOrder:
    if text.startswith("shuffled:"):
        return Shuffled(int(text.removeprefix("shuffled:")))
    return Worklist[text.upper()]


def cart_source(path: Path) -> str:
    """A cart's Lua: a .p8's __lua__ section, or a .lua file whole."""
    text = path.read_text(encoding="utf-8")
    if path.suffix != ".p8":
        return text
    lines = text.splitlines()
    start = lines.index("__lua__") + 1
    end = next((i for i in range(start, len(lines)) if lines[i].startswith("__") and lines[i].endswith("__")
                and len(lines[i]) > 4), len(lines))
    return "\n".join(lines[start:end]) + "\n"


def main(arguments: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    commands = p.add_subparsers(dest="command", required=True)
    dumping = commands.add_parser("dump", help="write a cart's facts")
    dumping.add_argument("cart", type=Path, help="a .p8 cart or a .lua file")
    dumping.add_argument("-o", "--output", type=Path, required=True)
    dumping.add_argument("--api", action="append", default=[], help="HEADER:MACRO:PREFIX:DIRECT, as lbw.compile takes")
    dumping.add_argument("--order", type=parse_order, default=Worklist.QUEUED,
                         help="the order the solve takes its work in: queued (what compiles use), reversed, or "
                              "shuffled:SEED; a test of the solver, which must find the same in each")
    dumping.add_argument("--cache", type=Path, default=evaluator_cache())
    comparing = commands.add_parser("compare", help="list the facts that got wider or narrower")
    comparing.add_argument("old", type=Path)
    comparing.add_argument("new", type=Path)
    escaping = commands.add_parser("escaped", help="list what escaped, why, and what held it as one bit")
    escaping.add_argument("dumps", type=Path, nargs="+")
    escaping.add_argument("--list", action="store_true", help="each fact holding escaped values as one bit")
    args = p.parse_args(arguments)
    if args.command == "escaped":
        for path in args.dumps:
            escape_report(from_json(path.read_text()), Detail.FACTS if args.list else Detail.COUNTS, print)
        return 0
    if args.command == "dump":
        apis = []
        for spec in args.api:
            header, macro, prefix, direct = spec.split(":")
            apis.append((Path(header), macro, prefix, direct))
        found = dump(load_evaluator(args.cache), cart_source(args.cart), args.cart.stem, apis, args.order)
        args.output.write_text(to_json(found))
        return 0
    old, new = from_json(args.old.read_text()), from_json(args.new.read_text())
    changes = compare(old, new)
    report(old, new, changes, print)
    return 1 if widened(changes) else 0


if __name__ == "__main__":
    sys.exit(main())
