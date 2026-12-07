from lbw.cartfold import Folding
from lbw.codegen import CartGen
from lbw.compile import builtins_from
from lbw.parser import parse
from lbw.resolve import resolve
from lbw.results import ResultCount, VARYING
from conftest import EVALUATOR


def counts(src: str) -> dict[str, ResultCount | None]:
    tree = parse(src)
    res = resolve(tree)
    # these look at calls of the cart's own functions, which on constants would be worked out at compile time instead
    cart = CartGen(tree, res, builtins_from(EVALUATOR, []), [], 'counts.lua', True, folding=Folding.BUILTINS)
    return {name: cart.type_summaries.functions[info.index].result_count
            for name, info in cart.known_globals.items() if name != 'main'}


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
    function main()
        one(1) two() none() mixed(true) mixed(false) falls(true) falls(false)
        forwards(1) adds() builtin(8) spread({1})
        unknown({m=function() return 1, 2 end})
    end
    """) == {"one": ResultCount(1), "two": ResultCount(2), "none": ResultCount(0), "mixed": VARYING, "falls": VARYING, "forwards": ResultCount(1), "adds": ResultCount(3),
             "unknown": ResultCount(2), "builtin": ResultCount(1), "spread": VARYING}


def test_recursion_takes_its_base_case():
    assert counts("""
    function fact(n) if n < 2 then return 1 end return n * fact(n - 1) end
    function loop(n) return loop(n) end
    function main() fact(5) loop(1) end
    """) == {"fact": ResultCount(1), "loop": None}
