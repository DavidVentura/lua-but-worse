"""Branches on the same value of a local agree, so an arm of one knows what the others decided of the other locals
(correlation.py)."""
from lbw import correlation, ir
from lbw.lattice import ANY
from lbw.parser import parse
from lbw.resolve import resolve
from test_lbw_valueflow import solving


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
