"""Values a cart stores into the global table under a computed string key have escaped: any read of a global can give
them. A node they reach by edges letting all of a kind through holds one bit for the kind's escaped values rather than
each (valueflow.Escaped), which every rule reading it sees as the values themselves."""
from conftest import EVALUATOR
from lbw.solution import compare, dump, main, to_json
from lbw import ir, valueflow
from lbw.valueflow import EscapedTables, Num, Primitive, Shuffled, Str, Table, Worklist
from test_lbw_valueflow import solved_with_solver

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
    shared = solver.ids[("site lookups", Str(b"n"), ir.IndexMode.LUA, EscapedTables.ALL)]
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
