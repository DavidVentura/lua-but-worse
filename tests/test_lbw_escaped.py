"""Values a cart stores into the global table under a computed string key have escaped: any read of a global can give
them. A node they reach by edges letting all of a kind through holds one bit for the kind's escaped values rather than
each (valueflow.Escaped), which every rule reading it sees as the values themselves."""
from collections import defaultdict

import pytest

from conftest import EVALUATOR
from lbw.effect_facts import WriteItem
from lbw.solution import compare, dump, main, to_json
from lbw import ir, valueflow
from lbw.nodes import Batched
from lbw.valueflow import EscapedTables, Num, Primitive, Shuffled, Str, Table, Worklist
from test_lbw_valueflow import solved, solved_with_solver

ESCAPING = '''
function one() return 1 end
function text() return "x" end
box={}
function late() return box end
function call(name) return _ENV[name]() end
function _init()
    local k = "f"..flr(rnd(2))
    _ENV[k] = one
    _ENV[k.."t"] = box
    local g = _ENV[k]
    if type(g) == "function" then printh(g()) end
    if type(g) == "table" then printh(g.n) end
    printh(call(k))
end
function _update()
    -- escapes after the reads above hold the bit: they still see it, and call it
    _ENV["g"..flr(rnd(2))] = text
    _ENV["h"..flr(rnd(2))] = late
end
'''


def facts(order=Worklist.QUEUED):
    return dump(EVALUATOR, ESCAPING, "escaping", [], order)


def test_what_escaped_is_listed_by_kind_with_the_writes_it_escaped_by():
    found = facts()
    escaped = found.sets["escaped values"]
    assert {"f:f1", "f:f2", "f:f3"} <= escaped["function"]
    assert any(name.startswith("t:") for name in escaped["table"])
    assert len(found.sets["escapes"]["G"]) == 4
    # the reads of a global by name hold the bit, and a read of what holds it holds it too
    assert any(key.startswith("value ") for key in found.sets["escaped"])


def test_a_read_holding_escaped_values_gives_each_of_them_to_what_reads_it():
    found = facts()
    called = [values for key, values in found.sets["value"].items() if key.startswith("f4 ") and "f:f2" in values]
    # call's read of _ENV[name] holds every escaped function, the one escaping last as well
    assert called and all({"f:f1", "f:f2", "f:f3"} <= values for values in called)
    # what calling them gives: one's number, text's string and late's table
    results = found.sets["result"]["f4 r0"]
    assert {"number", "s:x"} <= results and any(name.startswith("t:") for name in results)


def test_a_type_test_of_escaped_values_keeps_those_of_its_kind():
    found = facts()
    narrowed = [values for values in found.sets["value"].values()
                if "f:f1" in values and not any(name.startswith("t:") for name in values)]
    assert narrowed, "type(g) == 'function' lets the functions through without the tables"


def test_escaped_values_are_the_same_in_any_order_the_solve_takes_its_work_in():
    queued = facts()
    for order in (Worklist.REVERSED, Shuffled(1), Shuffled(2), Shuffled(3)):
        other = facts(order)
        assert compare(queued, other) == [], order
        assert to_json(other) == to_json(queued), order


def test_a_node_holding_a_value_from_before_it_escaped_holds_escaped_values_of_its_kind():
    found = dump(EVALUATOR, '''
function _init()
    local co = cocreate(function() yield() end)
    _ENV["c"..flr(rnd(2))] = co
    coresume(co)
end
''', "early", [], Worklist.QUEUED)
    assert "thread" in found.sets["escaped values"]
    # the local never takes the bit: it held the coroutine before it escaped
    assert "thread" in found.sets["escaped"].get("variable f1.co#0", ())


def test_the_escape_report_names_the_writes_and_the_facts(tmp_path, capsys):
    (tmp_path / "escaping.json").write_text(to_json(facts()))
    assert main(["escaped", "--list", str(tmp_path / "escaping.json")]) == 0
    shown = capsys.readouterr().out
    assert "escapes by the write at line" in shown and "held as one bit: " in shown
    assert "function" in shown.splitlines()[0]


TABLES = '''
box={n=1}
other={n="s"}
function _init()
    local k = "t"..flr(rnd(2))
    _ENV[k] = box
    local a = _ENV[k]
    printh(a.n)
    local b = _ENV["u"..flr(rnd(2))]
    printh(b.n)
    a.m = true
    printh(box.m)
end
function _update()
    -- escapes after the accesses above hold the bit: they still read and write it
    _ENV["v"..flr(rnd(2))] = other
    _ENV["w"..flr(rnd(2))] = _ENV
    local c = _ENV["x"..flr(rnd(2))]
    c.y = 5
    printh(y)
end
'''


def table_of(flow, name):
    (table,) = [value for value in flow.global_(name) if isinstance(value, Table)]
    return table


def test_accesses_of_escaped_tables_by_one_name_share_one_node_fed_as_tables_escape(monkeypatch):
    flow, _, solver = solved_with_solver(monkeypatch, TABLES)
    shared = solver.nodes.site_lookups[Str(b"n"), ir.IndexMode.LUA, EscapedTables.ALL]
    assert {Num(1 << 16), Str(b"s")} <= solver.held(shared)
    # no access is told the escaped tables one by one
    assert not any(isinstance(react, valueflow._Sites) for react, _, _ in solver.top_watchers.values())
    assert Primitive.TRUE in flow.field(table_of(flow, "box").site, b"m")
    assert Primitive.TRUE in flow.field(table_of(flow, "other").site, b"m")
    # the global table escaped too, so a write into the escaped tables writes globals
    assert Num(5 << 16) in flow.global_("y")


def test_escaped_table_accesses_are_the_same_in_any_order_the_solve_takes_its_work_in():
    queued = dump(EVALUATOR, TABLES, "tables", [], Worklist.QUEUED)
    for order in (Worklist.REVERSED, Shuffled(1), Shuffled(2), Shuffled(3)):
        other = dump(EVALUATOR, TABLES, "tables", [], order)
        assert compare(queued, other) == [], order
        assert to_json(other) == to_json(queued), order


# more escaped functions than a call reaches before it is merged with the other megamorphic calls, two builtins
# among them, and one escaping only after the call is made
MANY = 70
CALLED_THROUGH_ESCAPED = "\n".join(f"function f{i}(t, u) t.a{i} = 1 g{i} = u end" for i in range(MANY)) + f'''
fs = {{{", ".join(f"f{i}" for i in range(MANY))}, add, rawset}}
function late(t) t.late = 1 late_global = t end
function run(name, t, u) _ENV[name](t, u) end
function _init()
    for i = 1, #fs do _ENV["n"..i] = fs[i] end
    local t = {{}}
    run("n"..flr(rnd(9)), t, t)
    printh(t.a1)
end
function _update()
    _ENV["l"..flr(rnd(2))] = late
end
'''


def run_effects(source, name, order=Worklist.QUEUED):
    found = dump(EVALUATOR, source, name, [], order)
    run = next(function for function, place in found.places.items() if "run" in place)
    return found, found.sets["effects"][run], found.sets["table writes"][run]


def test_a_merged_call_through_escaped_functions_does_what_each_of_them_does():
    _, effects, writes = run_effects(CALLED_THROUGH_ESCAPED, "many")
    # each function's write to its first parameter's table and to its global, the one escaping last's too
    assert {"table write p1", "global write g0", f"global write g{MANY - 1}", "global write late_global"} <= effects
    # add appends to its first argument, rawset writes any key of it: passed through the merged call, the table
    # escaped, so the write is to the table itself rather than to run's parameter
    assert "array write p1" in effects
    table = next(write.split()[1] for write in writes if write.startswith("older c"))
    assert f"older {table} ANY" in writes


# a global no write names can be any escaped value, which is only rawset here: called, it gets the bit standing for it
WRITTEN_THROUGH_ESCAPED_BUILTIN = '''
function inner(t) maybe_set(t, "x", "two") end
function run(t)
    inner(t)
    return t.x
end
function _init()
    _ENV["r"..flr(rnd(2))] = rawset
    printh(run({}))
end
'''


def effect_flows(monkeypatch, source, name):
    flows = []
    solve = valueflow.solve
    monkeypatch.setattr(valueflow, "solve", lambda *given, **named: flows.append(solve(*given, **named)) or flows[-1])
    dump(EVALUATOR, source, name, [])
    return [{key: frozenset(flow.effect_flow.members(bits)) for key, bits in flow.effect_flow.bits.items()}
            for flow in flows]


@pytest.mark.parametrize("source, written", [(CALLED_THROUGH_ESCAPED, b"late"), (WRITTEN_THROUGH_ESCAPED_BUILTIN, b"x")],
                         ids=["functions", "builtin"])
def test_the_escaped_call_does_for_each_call_what_calling_each_escaped_function_and_builtin_would(monkeypatch, source,
                                                                                                    written):
    shared = effect_flows(monkeypatch, source, "shared")
    # each call told each escaped function and builtin itself, never the bit standing for them
    monkeypatch.setattr(valueflow._Solver, "watch_calls", lambda self, node, called, escaped: self.watch(node, called))
    each = effect_flows(monkeypatch, source, "each")
    assert shared == each
    assert any(isinstance(item, WriteItem) and item.key == written
               for flow in shared for items in flow.values() for item in items)


def test_calls_through_escaped_functions_do_the_same_in_any_order_the_solve_takes_its_work_in():
    for source, name in ((CALLED_THROUGH_ESCAPED, "many"), (WRITTEN_THROUGH_ESCAPED_BUILTIN, "written")):
        queued = run_effects(source, name)[0]
        for order in (Worklist.REVERSED, Shuffled(1), Shuffled(2)):
            other = run_effects(source, name, order)[0]
            assert compare(queued, other) == [], (name, order)
            assert to_json(other) == to_json(queued), (name, order)
def test_the_bits_of_escaped_values_are_the_lowest_of_every_set(monkeypatch):
    _, _, solver = solved_with_solver(monkeypatch, ESCAPING)
    assert solver.values[:4] == [valueflow.Escaped(kind) for kind in valueflow.ESCAPING_KINDS]
    assert solver.top_bits and solver.top_bits < 1 << 4
    assert solver.escaped_tables_bit == solver.top_bit[valueflow.TAB]


def test_watchers_of_nil_and_of_sites_never_follow_escaped_values(monkeypatch):
    _, _, solver = solved_with_solver(monkeypatch, TABLES)
    assert not any(isinstance(react, (valueflow._Nil, valueflow._Sites)) for react, _, _ in solver.top_watchers.values())


def test_the_writes_to_the_same_tables_under_the_same_keys_are_found_once():
    from lbw.effect_flow import _ItemGraph
    graph = _ItemGraph()
    first = graph.write_bits({3, 1, 2}, {b"a", b"b"})
    assert graph.write_bits(frozenset({1, 2, 3}), frozenset({b"b", b"a"})) == first
    assert len(graph.asked_writes) == 1
    assert first == graph.pairs_bits([1, 2, 3], [b"a", b"b"])


def test_the_handlers_of_tables_are_the_union_of_their_metatables_fields_joined_once():
    flow, _ = solved('''
mt={__index=function() return 1 end}
a=setmetatable({}, mt)
b=setmetatable({}, mt)
_ENV["e"..flr(rnd(2))] = a
printh(a.x + b.y)
''')
    sites = frozenset(table.site for name in ("a", "b") for table in flow.global_(name) if isinstance(table, Table))
    names = ("__index", "__add")
    expected = frozenset().union(*(flow.field(meta.site, name.encode()) | flow.string_writes(meta.site)
                                   for site in sites for meta in flow.metatable(site) if isinstance(meta, Table)
                                   for name in names))
    found = flow.handlers(sites, names)
    assert found == expected and any(not isinstance(value, Primitive) for value in found)
    assert flow.handlers(frozenset(sites), names) is found
    first = flow.field(next(iter(flow.metatable(min(sites)))).site, b"__index")
    assert flow.joined([first, first]) is flow.joined([first])


# every escaped table can miss any name, as a write of nil under a computed key into any of them can make it miss it:
# the chains and the writes through every escaped table by one name are then the same for each of them
MISSING = '''
mt={__index=function(t, k) asked = k return 7 end, __newindex=function(t, k, v) stored = v end}
a=setmetatable({}, mt)
b=setmetatable({n=1}, {__index={q="s"}, __newindex={}})
function _init()
    -- sub's string is known not to be a constant from the start, a concatenation's only once the solve comes to rest
    local k = sub("efgh", rnd(4))
    _ENV[k] = a
    _ENV[k.."f"] = b
    local h = _ENV[k]
    got = h.q
    h.z = true
    h[k] = _ENV[k]
    h[k] = nil
end
'''


def per_table(monkeypatch):
    """Has the solve follow the chains and the writes through every escaped table for each of them."""
    def when_escaped_miss(self, key, shared, each):
        if self.once(("escaped miss", key)):
            each()
    monkeypatch.setattr(valueflow._Solver, "when_escaped_miss", when_escaped_miss)
    monkeypatch.setattr(valueflow._Solver, "sites_stored", lambda self, k, mode, sites: self.batch_spread(
        Batched(self.nodes.sites_stored, k, mode), sites, lambda site: self.site_stored(site, k, mode)))


def test_chains_and_writes_through_every_escaped_table_are_followed_once_for_all_of_them(monkeypatch):
    flow, _, solver = solved_with_solver(monkeypatch, MISSING)
    assert solver.bits_held(solver.escaped_misses())
    assert (b"__index", Str(b"q")) in solver.nodes.escaped_keyed_chain
    assert (Str(b"z"), ir.IndexMode.LUA) in solver.nodes.escaped_stored
    # b's __index table gives its q, and mt's __index function is asked it and gives a number
    assert {Str(b"s"), Primitive.NUMBER} <= flow.global_("got")
    assert Str(b"q") in flow.global_("asked")
    assert Primitive.TRUE in flow.global_("stored")
    shared = dump(EVALUATOR, MISSING, "missing", [])
    per_table(monkeypatch)
    each = dump(EVALUATOR, MISSING, "missing", [])
    assert compare(shared, each) == []
    assert to_json(each) == to_json(shared)


def test_chains_through_every_escaped_table_are_the_same_in_any_order_the_solve_takes_its_work_in():
    queued = dump(EVALUATOR, MISSING, "missing", [], Worklist.QUEUED)
    for order in (Worklist.REVERSED, Shuffled(1), Shuffled(2), Shuffled(3)):
        other = dump(EVALUATOR, MISSING, "missing", [], order)
        assert compare(queued, other) == [], order
        assert to_json(other) == to_json(queued), order



def test_chains_of_metatables_take_every_escaped_table_as_one_batch(monkeypatch):
    _, _, solver = solved_with_solver(monkeypatch, MISSING)
    assert not any(getattr(react, "__qualname__", "").startswith("_Solver.follow_chain.")
                   for react, _, _ in solver.top_watchers.values())


def test_what_the_solve_gives_a_large_set_is_found_once_for_the_set():
    flow, _ = solved(MISSING)
    values = frozenset().union(*(flow.global_(name) for name in ("a", "b", "mt", "got", "z")),
                               (Num(i << 16) for i in range(valueflow.DECODE_CACHED)))
    found = flow.contents(values)
    assert found == valueflow._contents(values)
    assert flow.contents(frozenset(list(values))) is found
    called = flow.called(values)
    assert called == valueflow._called(values) and called.other
    assert flow.called(frozenset(list(values))) is called


def test_the_lookups_of_accesses_asking_the_same_tables_the_same_keys_are_matched_once(monkeypatch):
    _, _, solver = solved_with_solver(monkeypatch, MISSING + '''
function _update()
    local k = sub("efgh", rnd(4))
    for i = 1, 3 do got = _ENV[k][k] end
    other = _ENV[k].q
end
''')
    summaries = [(solver.bits_held(tables), solver.bits_held(keys), solver.bits_held(results))
                 for tables, keys, results in solver.index_summaries]
    assert len(summaries) > len({(tables, keys) for tables, keys, _ in summaries})
    names = defaultdict(set)
    for site, name in solver.nodes.field:
        names[site].add(name)
    each: dict[tuple[int, bytes], int] = {}
    for tables, keys, results in summaries:
        if not keys or not results:
            continue
        for table in solver.decode(tables):
            if not isinstance(table, Table):
                continue
            for name in names[table.site]:
                if keys & solver.bits((Str(name),)):
                    each[table.site, name] = each.get((table.site, name), 0) | results
    found = valueflow._index_lookups(solver)
    assert found and found == each
