"""The solution dump names every fact by the source, so two solves of a cart compare fact by fact: the comparison
lists what got wider apart from what got narrower, and what the solve finds doesn't depend on the order it takes its
work in."""
import subprocess
import sys

import pytest

from conftest import EVALUATOR
from lbw.solution import (FAMILIES, ONE_FAMILIES, SET_FAMILIES, Category, Direction, Solution, compare, dump, from_json,
                          main, to_json, widened)
from lbw.valueflow import MEGAMORPHIC, Shuffled, Worklist
from test_lbw_cases import ROOT
from test_lbw_deterministic import cart_lua

CONSOLE = (ROOT.parent / "src" / "console_api.h", "CONSOLE_API", "p8_", "CONSOLE_DIRECT_API")
# the console's own carts: many contexts of few functions, chains of __index tables, all() and foreach walks; and
# carts where which context a call entered, or which calls kept apart were made first, once hung on the order
CARTS = tuple(ROOT.parent / "carts" / f"{name}.p8" for name in ("celeste", "terranova", "nano_villager", "pumpkin",
                                                                "rockets"))

POINTS = '''
function point(x) return {x=x, y=0} end
function _init()
    -- rnd(1) is below 1, so k is 0, which the compiler can't fold
    local k = flr(rnd(1))
    local p, q = point(k), point("a"..k)
    local items = {1, 2, 3}
    local s = 0
    for v in all(items) do s += v end
    print(p.x..q.x..s)
end
'''


@pytest.mark.parametrize("cart", CARTS, ids=lambda cart: cart.stem)
def test_what_the_solve_finds_is_the_same_in_any_order_it_takes_its_work_in(cart):
    lua = cart_lua(cart)
    queued = dump(EVALUATOR, lua, cart.stem, [CONSOLE], Worklist.QUEUED)
    for order in (Worklist.REVERSED, Shuffled(1), Shuffled(2)):
        other = dump(EVALUATOR, lua, cart.stem, [CONSOLE], order)
        assert compare(queued, other) == [], order
        assert to_json(other) == to_json(queued), order


# each holds foreach alone and it pairs alone until the concatenation naming the field the other function is stored
# under gives its text, once the solve rests; walk holds foreach alone throughout, and odd pairs and a number, which
# can't be called
LATE_CALLEE = '''
g = {}
function h(x) end
function step(t, k) return nil end
function iter(t) return step, t, nil end
function name(n) g["f"..n] = h g["i"..n] = iter end
function _update()
    name(1)
end
function _init()
    local each = g.f1 or foreach
    each({1, 2}, h)
    local walk = foreach
    walk({1, 2}, h)
    local it = g.i1 or pairs
    for k, v in it({1, 2}) do h(v) end
    local odd = rnd() < 0.5 and 1 or pairs
    for k, v in odd({1, 2}) do h(v) end
end
'''


def test_a_loop_is_the_loop_of_each_value_its_callee_holds_whichever_order_the_solve_takes_its_work_in():
    for order in (Worklist.QUEUED, Worklist.REVERSED, Shuffled(1), Shuffled(2)):
        found = dump(EVALUATOR, LATE_CALLEE, "late", [], order)
        assert sorted(found.sets["walk"].values(), key=sorted) == [
            frozenset({"walk:ALL"}), frozenset({"walk:ALL", "walk:calling"}),
            frozenset({"walk:NEXT", "walk:PAIRS", "walk:calling"}), frozenset({"walk:PAIRS"})], order


# each holds foreach and next among more than MEGAMORPHIC functions, so the statement's call and the loop's step are
# merged with the other megamorphic calls, which make their calls of foreach and next
MANY = [f"f{i}" for i in range(MEGAMORPHIC + 1)]
MERGED_CALLEE = "\n".join(f"function {name}() end" for name in MANY) + f'''
fs = {{foreach, next, {", ".join(MANY)}}}
function h(x) end
function _init()
    local each = fs[flr(rnd(#fs)) + 1]
    each({{1, 2}}, h)
    for k, v in each, {{1, 2}} do h(v) end
end
'''


def test_a_loop_whose_call_is_merged_is_the_merged_call_alone_whichever_order_the_solve_takes_its_work_in():
    for order in (Worklist.QUEUED, Worklist.REVERSED, Shuffled(1), Shuffled(2)):
        found = dump(EVALUATOR, MERGED_CALLEE, "merged", [], order)
        assert sorted(found.sets["walk"].values(), key=sorted) == [frozenset({"walk:calling"})] * 2, order


PAIRS_TRIPLE = '''
function step(s, c) return nil end
t = setmetatable({}, {__pairs=function(t) return step, t, 5 end})
function g(f, s, c) end
function _init()
    g(pairs(t))
    for k, v in pairs(t) do end
end
'''


def test_pairs_gives_what_pairs_gives_called_or_walked():
    found = dump(EVALUATOR, PAIRS_TRIPLE, "triple", [], Worklist.QUEUED)
    step, g = (next(key for key, place in found.places.items() if place.startswith(f"{name} at"))
               for name in ("step", "g"))
    parameters = found.sets["parameter"]
    assert parameters[f"{g} direct p0"] == {f"f:{step}", "n:next"}
    assert parameters[f"{g} direct p2"] == {"nil", "num:0x50000"}
    assert "num:0x50000" in parameters[f"{step} generic p1"]


# names and the nil a miss gives fill an access's keys up to MEGAMORPHIC, and a number takes them past it
NAMES = ",".join(f'"k{i}"' for i in range(MEGAMORPHIC - 1))
PAST_MEGAMORPHIC = f'''
names={{{NAMES}}}
function _init()
    local t={{k0=1, k1="a"}}
    local k=names[flr(rnd(#names))+1]
    if rnd(1)<0.5 then k=flr(rnd(2)) end
    print(t[k])
end
'''


def test_an_access_past_megamorphic_reads_any_string_whichever_key_took_it_past():
    for order in (Worklist.QUEUED, Worklist.REVERSED, Shuffled(1), Shuffled(2)):
        found = dump(EVALUATOR, PAST_MEGAMORPHIC, "keys", [], order)
        assert any(key.endswith(" string LUA") for key in found.sets["lookup"]), order


def test_facts_are_named_by_the_source_and_joined_over_contexts():
    found = dump(EVALUATOR, POINTS, "points", [], Worklist.QUEUED)
    fields = {key: values for key, values in found.sets["field"].items() if key.endswith(" s:x")}
    # both calls of point build their own site, which the dump joins into the constructor's
    assert len(fields) == 1 and set(next(iter(fields.values()))) == {"number", "string"}
    assert set(found.sets["walk"].values()) == {frozenset({"walk:ALL"})}
    assert "frame" in found.ones["placement"].values() or "heap" in found.ones["placement"].values()
    assert found.places["f0"] == "main chunk"
    assert from_json(to_json(found)) == found


def test_a_constructors_keys_and_what_it_stores_are_named_by_its_site_and_key():
    source = """
    t={a=1,b="x"}
    function f() printh(t.a) printh(t.b) end
    """
    found = dump(EVALUATOR, source, "constructor", [], Worklist.QUEUED)
    named = {key.partition(" ")[2].partition(" ")[2]: values for key, values in found.sets["value"].items()
             if "[" in key}
    assert {name: values for name, values in named.items() if "key" not in name} == \
        {"c4[b'a']": frozenset({"num:0x10000"}), "c4[b'b']": frozenset({"s:x"})}
    assert named["c4.key[b'a']"] == frozenset({"s:a"})


def test_a_forwarded_read_has_the_value_stored_and_not_the_field_s():
    source = """
    function f(p) p.x = flr(rnd(3)) printh(p.x) end
    local p = {} f(p) p.x = nil f(p)
    """
    found = dump(EVALUATOR, source, "forwarded", [], Worklist.QUEUED)
    # the field holds nil too, which the read forwarded to the number just stored never finds
    assert {"nil", "number"} not in found.sets["value"].values()
    assert any(values == {"number"} for key, values in found.sets["value"].items() if key.startswith("f1 "))


def solution(facts: dict[str, dict[str, frozenset[str] | str]]) -> Solution:
    sets: dict[str, dict[str, frozenset[str]]] = {family: {} for family in SET_FAMILIES}
    ones: dict[str, dict[str, str]] = {family: {} for family in ONE_FAMILIES}
    for family, held in facts.items():
        for key, fact in held.items():
            if FAMILIES[family].holds_sets:
                assert isinstance(fact, frozenset), (family, key)
                sets[family][key] = fact
            else:
                assert isinstance(fact, str), (family, key)
                ones[family][key] = fact
    return Solution("cart", sets, ones, {"f1": "point at line 2", "f1 v3": "line 2"})


@pytest.mark.parametrize("old, new, expected", [
    ({"value": {"f1 generic v3": frozenset({"t:c5"})}}, {"value": {"f1 generic v3": frozenset({"t:c5", "t:c6"})}},
     (Direction.WIDER, Category.VALUES)),
    ({"value": {"f1 generic v3": frozenset({"t:c5"})}}, {"value": {"f1 generic v3": frozenset({"t:c5", "number"})}},
     (Direction.WIDER, Category.KINDS)),
    ({"value": {"f1 generic v3": frozenset({"t:c5", "number"})}}, {"value": {"f1 generic v3": frozenset({"number"})}},
     (Direction.NARROWER, Category.KINDS)),
    ({}, {"value": {"f1 generic v3": frozenset({"nil"})}}, (Direction.WIDER, Category.KINDS)),
    ({"reached": {"f1 generic": frozenset({"b0.0"})}}, {"reached": {"f1 generic": frozenset({"b0.0", "b1.0"})}},
     (Direction.WIDER, Category.REACHED)),
    ({"found elements": {"f1 generic": frozenset({"v3"})}, "value": {"f1 generic v3": frozenset({"number"})}},
     {"found elements": {"f1 generic": frozenset()}, "value": {"f1 generic v3": frozenset({"number"})}},
     (Direction.WIDER, Category.ELEMENTS)),
    # a load a solve folds to a constant, or never reaches, leaves nothing to test
    ({"found elements": {"f1 generic": frozenset({"v3"})}, "value": {"f1 generic v3": frozenset({"number"})}},
     {"found elements": {"f1 generic": frozenset()}, "value": {"f1 generic v3": frozenset({"num:0x10000"})}},
     (Direction.NARROWER, Category.VALUES)),
    ({"walk": {"f1 loop7": frozenset({"walk:ALL"})}}, {"walk": {"f1 loop7": frozenset({"walk:ALL", "walk:calling"})}},
     (Direction.WIDER, Category.ITERATORS)),
    ({}, {"keeps_sizes": {"sites": frozenset({"c5"})}}, (Direction.WIDER, Category.KEEPS_SIZES)),
    ({"initialized": {"globals": frozenset({"a", "b"})}}, {"initialized": {"globals": frozenset({"a"})}},
     (Direction.WIDER, Category.INITIALIZED)),
    ({"placement": {"f1 normal v3": "frame"}}, {"placement": {"f1 normal v3": "heap"}},
     (Direction.WIDER, Category.PLACEMENT)),
    ({"placement": {"f1 normal v3": "heap"}}, {"placement": {"f1 normal v3": "arena"}},
     (Direction.NARROWER, Category.PLACEMENT)),
    ({"slot": {"c5 s:x": "NUMBER/NEVER"}}, {"slot": {"c5 s:x": "MAYBE_NUMBER/NEVER"}},
     (Direction.WIDER, Category.SLOT_KINDS)),
    ({"slot": {"c5 s:x": "BOXED/MAYBE"}}, {"slot": {"c5 s:x": "TABLE/MAYBE"}}, (Direction.NARROWER, Category.SLOT_KINDS)),
    ({"slot": {"c5 s:x": "TABLE/NEVER"}}, {"slot": {"c5 s:x": "TABLE/MAYBE"}}, (Direction.WIDER, Category.SLOT_KINDS)),
    ({"element kind": {"c5": "EMPTY"}}, {"element kind": {"c5": "NUMBER/NEVER"}}, (Direction.WIDER, Category.SLOT_KINDS)),
    ({"element kind": {"c5": "STRING/NEVER"}}, {"element kind": {"c5": "NUMBER/NEVER"}},
     (Direction.WIDER, Category.SLOT_KINDS)),
    ({"count": {"f1 generic v3": "1"}}, {"count": {"f1 generic v3": "varying"}}, (Direction.WIDER, Category.COUNTS)),
    ({"count": {"f1 generic v3": "varying"}}, {"count": {"f1 generic v3": "2"}}, (Direction.NARROWER, Category.COUNTS)),
    ({"native": {"f1": "NUMBER"}}, {}, (Direction.WIDER, Category.NATIVE_ENTRIES)),
    ({"native": {"f1": "VALUE"}}, {"native": {"f1": "NUMBER"}}, (Direction.NARROWER, Category.NATIVE_ENTRIES)),
    ({"found elements": {"f1 generic": frozenset({"v3"})}}, {}, (Direction.UNMATCHED, Category.UNMATCHED)),
    # a write to a passed table is one to a table the caller holds, and anything covers every write
    ({"table writes": {"f1": frozenset({"older c5 s:x"})}}, {"table writes": {"f1": frozenset({"passed p0 c5 s:x"})}},
     (Direction.NARROWER, Category.READS_AND_WRITES)),
    ({"table writes": {"f1": frozenset({"anything"})}}, {"table writes": {"f1": frozenset({"older c5 s:x"})}},
     (Direction.NARROWER, Category.READS_AND_WRITES)),
    ({"walk": {"f1 loop7": frozenset({"walk:calling"})}}, {"walk": {"f1 loop7": frozenset({"walk:NEXT"})}},
     (Direction.NARROWER, Category.ITERATORS)),
    # a function, or a site, the new solve never reaches has none of its facts
    ({"native": {"f2": "NONE"}, "value": {"f1 generic v3": frozenset({"number"}), "f2 generic v1": frozenset({"nil"})}},
     {"value": {"f1 generic v3": frozenset({"number"})}}, (Direction.UNMATCHED, Category.UNMATCHED)),
    ({"dense": {"sites": frozenset({"c5"})}, "made": {"sites": frozenset({"c5"})}},
     {"dense": {"sites": frozenset()}, "made": {"sites": frozenset()}}, (Direction.NARROWER, Category.CONSTRUCTED)),
    # a constant string is among any string, and a read of a name sees what writes put under any string
    ({"value": {"f1 generic v3": frozenset({"string"})}}, {"value": {"f1 generic v3": frozenset({"s:a", "s:b"})}},
     (Direction.NARROWER, Category.VALUES)),
    ({"value": {"f1 generic v3": frozenset({"s:a", "string"})}}, {"value": {"f1 generic v3": frozenset({"string"})}},
     (Direction.MOVED, Category.VALUES)),
    ({"field": {"c5 x": frozenset({"number"})}, "strings": {"c5": frozenset({"t:c6"})}},
     {"field": {"c5 x": frozenset({"number", "t:c6"})}, "strings": {"c5": frozenset({"t:c6"})}},
     (Direction.MOVED, Category.KINDS)),
    ({"lookup": {"c5 string LUA": frozenset({"number", "nil"})}},
     {"lookup": {"c5 string LUA": frozenset({"number", "nil"}), "c5 s:x LUA": frozenset({"number"})}},
     (Direction.MOVED, Category.KINDS)),
    ({"lookup": {"c5 string LUA": frozenset({"number", "nil"}), "c5 s:x LUA": frozenset({"number"})}},
     {"lookup": {"c5 string LUA": frozenset({"number"}), "c5 s:x LUA": frozenset({"number"})}},
     (Direction.NARROWER, Category.KINDS)),
    ({"lookup": {"c5 string LUA": frozenset({"number"})}},
     {"lookup": {"c5 string LUA": frozenset({"number"}), "c5 s:x LUA": frozenset({"number", "nil"})}},
     (Direction.WIDER, Category.KINDS)),
    ({"kind": {"f1 generic v3": frozenset({"nil", "table"})}}, {"kind": {"f1 generic v3": frozenset({"table"})}},
     (Direction.NARROWER, Category.KINDS)),
])
def test_a_fact_is_wider_as_its_family_orders_it(old, new, expected):
    before, after = solution(old), solution(new)
    found = {(change.direction, change.category) for change in compare(before, after)}
    assert found == {expected}
    assert widened(compare(before, after)) == (expected[0] == Direction.WIDER)


def test_a_read_naming_a_key_of_escaped_tables_sees_what_the_other_solve_reads_of_any_string_from_them():
    old = solution({"escaped values": {"table": frozenset({"t:c5"})},
                    "escaped lookup": {"string LUA": frozenset({"number", "nil"})}})
    new = solution({"escaped values": {"table": frozenset({"t:c5"})},
                    "escaped lookup": {"string LUA": frozenset({"number", "nil"}), "s:x LUA": frozenset({"number"})},
                    "lookup": {"c5 s:x LUA": frozenset({"number"})}})
    assert compare(old, new) == []
    wider = solution({"escaped values": {"table": frozenset({"t:c5"})},
                      "lookup": {"c5 s:x LUA": frozenset({"t:c6"})}})
    assert widened(compare(old, wider))


def test_compare_fails_only_when_a_fact_got_wider(tmp_path):
    narrow = solution({"value": {"f1 generic v3": frozenset({"number"})}})
    wide = solution({"value": {"f1 generic v3": frozenset({"number", "nil"})}})
    (tmp_path / "narrow.json").write_text(to_json(narrow))
    (tmp_path / "wide.json").write_text(to_json(wide))
    assert main(["compare", str(tmp_path / "narrow.json"), str(tmp_path / "wide.json")]) == 1
    assert main(["compare", str(tmp_path / "wide.json"), str(tmp_path / "narrow.json")]) == 0


def test_the_corpus_script_compares_directories_cart_by_cart(tmp_path):
    for side, values in (("old", {"number"}), ("new", {"number", "nil"})):
        (tmp_path / side).mkdir()
        (tmp_path / side / "a.json").write_text(to_json(solution({"value": {"f1 generic v3": frozenset(values)}})))
    (tmp_path / "old" / "b.json").write_text(to_json(solution({})))
    done = subprocess.run([sys.executable, str(ROOT / "scripts" / "solution_corpus.py"), "compare",
                           str(tmp_path / "old"), str(tmp_path / "new")], capture_output=True, text=True)
    assert done.returncode == 1, done.stdout + done.stderr
    assert "wider in: a" in done.stdout and "no new dump of: b" in done.stdout
