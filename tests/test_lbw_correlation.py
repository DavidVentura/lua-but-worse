"""Branches on the same value of a local agree, so an arm of one knows what the others decided of the other locals
(correlation.py): what the solve gives a local entering the arm is only what those origins can give."""
from conftest import EVALUATOR
from lbw import correlation, ir
from lbw.lattice import ANY, NIL, NUM, TAB
from lbw.solution import dump
from lbw.parser import parse
from lbw.resolve import resolve
from test_lbw_narrowing import reads
from test_lbw_valueflow import solving

DECLARE = '''
function pars(n) if n=="{}" then return {} end return n end
function dclr(n)
  local n,t,e=unpack(split(n,"|"))
  n,t=split(n),split(t)
  local d=e and {} or _ENV
  for e=1,#n do d[n[e]]=pars(t[e]) end
  if e then
    if e=="out" then return d end
    _ENV[e]=d
  end
end
local tail = rnd(1) > 0.5 and "|pt" or rnd(1) > 0.5 and "|out" or ""
local q = dclr("x,y|3,4"..tail)
print(q and q.x)
print(pt and pt.y)
print(x)
'''


def test_the_table_a_declaring_helper_stores_under_a_name_is_never_the_global_table():
    found = dump(EVALUATOR, DECLARE, "declare", [])
    # d is _ENV only where e is nil, and e is a name or "out" in the arms storing or returning d
    # the concatenation's texts are known, so no table need escape at all
    assert "t:G" not in found.sets["escaped values"].get("table", [])
    assert "t:G" not in found.sets["strings"].get("G", [])
    assert not any("t:G" in values for key, values in found.sets["result"].items() if key.startswith("f2 "))


def test_a_guard_tested_again_leaves_what_its_first_test_stored():
    assert reads("""
    function probe(p)
        local v
        if p then v = {} end
        printh(v)
        if p then printh(v) else printh(v) end
    end
    """, "v") == [TAB | NIL, TAB, NIL]


def test_a_value_tested_again_in_a_loop_keeps_what_earlier_turns_stored():
    # e is 1 from an earlier turn whatever z is now: only z's own turn is decided by its test
    assert reads("""
    function probe(list)
        local e = {}
        for z in all(list) do
            if z == "b" then e = 1 end
            if z == "a" then printh(e) end
        end
    end
    """, "e") == [NUM | TAB]


def test_a_dispatch_chain_takes_an_arm_of_the_value_it_tested():
    assert reads("""
    function probe(op)
        local r
        if op == 1 then r = {} elseif op == 2 then r = 2 else r = nil end
        printh(r)
        if op == 1 then printh(r) elseif op == 2 then printh(r) end
    end
    probe(flr(rnd(3)))
    """, "r") == [TAB | NUM | NIL, TAB, NUM]


def lowered(source: str) -> list[ir.Function]:
    tree = parse(source)
    return list(solving(tree, resolve(tree))[1].values())


def test_each_arm_of_a_guard_tested_again_knows_which_store_the_local_holds():
    functions = [f for f in lowered("""
    function probe(p)
        local v
        if p then v = {} end
        printh(v)
        if p then printh(v) else printh(v) end
    end
    """) if f.index == 1]
    made = {result: op for f in functions for block in f.blocks for op in block.operations
            for result in ir.results(op)}
    arms = correlation.arm_narrowings(functions[0])
    held = sorted((type(made[origin.source]).__name__, origin.kinds == ANY)
                  for narrowed in arms.values() for binding, origins in narrowed
                  for origin in origins if isinstance(origin.source, ir.Value))
    assert len(arms) == 2
    assert held == [("Allocate", True), ("Constant", True)]


def test_each_assumption_runs_over_the_blocks_between_the_version_and_its_branches(monkeypatch):
    # an interpreter's dispatch on an opcode read each turn: every arm's run starts at the read, and goes no further
    # than the chain, rather than over the whole function once for each arm
    arms = 120
    chain = "\n".join(f"{'if' if k == 0 else 'elseif'} op == {k} then r = {k}" for k in range(arms)) + " end"
    again = "\n".join(f"{'if' if k == 0 else 'elseif'} op == {k} then printh(r)" for k in range(arms)) + " end"
    padding = "\n".join(f"local p{k} = rnd({k}) if p{k} > 1 then printh(p{k}) end" for k in range(200))
    source = f"""
    function probe(code)
        {padding}
        local r
        for pc = 1, #code do
            local op = code[pc]
            {chain}
            {again}
        end
    end
    probe({{1, 2}})
    """
    visited = []
    run = correlation._Analysis.run

    def counted(self, start, assumption, base, within):
        found = run(self, start, assumption, base, within)
        if assumption is not None:
            visited.append(len(found.entries))
        return found
    monkeypatch.setattr(correlation._Analysis, "run", counted)
    functions = [f for f in lowered(source) if correlation.arm_narrowings(f)]
    assert functions
    blocks = max(len(f.blocks) for f in functions)
    assert visited and max(visited) < blocks // 3
