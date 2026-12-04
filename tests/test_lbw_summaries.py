from lbw.parser import parse
from lbw.resolve import GlobalRef, resolve
from lbw.builtin_facts import BUILTINS
from lbw.summaries import result_counts
from lbw.results import ResultCount, VARYING
from lbw import ast


def counts(src: str) -> dict[str, ResultCount]:
    tree = parse(src)
    res = resolve(tree)
    functions, known = [], {}
    for stmt in tree.stmts:
        if isinstance(stmt, ast.Assign) and isinstance(stmt.values[0], ast.Function):
            info = res.function(stmt.values[0])
            functions.append((info, stmt.values[0].body))
            known[stmt.targets[0].name] = info
    found = result_counts(res, functions, known, is_builtin=lambda name: True, facts=BUILTINS)
    return {name: found[id(info)] for name, info in known.items()}


def test_returns_counted():
    assert counts("""
    function one(x) return {x=x} end
    function two() return 1, 2 end
    function none() local a = 1 end
    function mixed(a) if a then return 1 end return 1, 2 end
    function falls(a) if a then return 1 end end
    function forwards(x) return one(x) end
    function adds() return 0, two() end
    function unknown(t) return t:m() end
    function builtin(v) return flr(v / 8) end
    function spread(t) return unpack(t) end
    """) == {"one": ResultCount(1), "two": ResultCount(2), "none": ResultCount(0), "mixed": VARYING, "falls": VARYING, "forwards": ResultCount(1), "adds": ResultCount(3),
             "unknown": VARYING, "builtin": ResultCount(1), "spread": VARYING}


def test_recursion_takes_its_base_case():
    assert counts("""
    function fact(n) if n < 2 then return 1 end return n * fact(n - 1) end
    function loop(n) return loop(n) end
    """) == {"fact": ResultCount(1), "loop": VARYING}
