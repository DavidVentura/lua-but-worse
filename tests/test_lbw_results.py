import pytest

from lbw.cartfold import Folding
from lbw.parser import parse
from lbw.resolve import resolve
from lbw.results import Position, ResultCount, VARYING, project
from lbw.codegen import CartGen
from lbw.compile import builtins_from
from conftest import EVALUATOR


@pytest.mark.parametrize("tail,prefix,expected", [
    (ResultCount(0), 2, ResultCount(2)), (ResultCount(1), 2, ResultCount(3)),
    (ResultCount(3), 0, ResultCount(3)), (VARYING, 2, VARYING),
])
def test_count_composition(tail, prefix, expected):
    assert tail.with_prefix(prefix) == expected


def test_count_join_and_compatibility():
    unknown = VARYING
    zero, one = ResultCount(0), ResultCount(1)
    assert one.join(one) == one
    assert zero.join(one) == unknown
    assert unknown.join(one) == unknown
    assert one.fits(1, 2)
    assert not zero.fits(1, 2)
    assert unknown.fits(0, None)
    assert not unknown.fits(0, 2)


@pytest.mark.parametrize("tail,expected", [
    (0, [Position.PREFIX, Position.PREFIX, Position.MISSING, Position.MISSING, Position.MISSING]),
    (1, [Position.PREFIX, Position.PREFIX, Position.FIRST_TAIL, Position.MISSING, Position.MISSING]),
    (2, [Position.PREFIX, Position.PREFIX, Position.FIRST_TAIL, Position.LATER_TAIL, Position.MISSING]),
    (None, [Position.PREFIX, Position.PREFIX, Position.FIRST_TAIL_OR_MISSING, Position.LATER_TAIL, Position.LATER_TAIL]),
])
def test_positional_projection(tail, expected):
    count = ResultCount(tail)
    assert [project(2, count, i) for i in range(5)] == expected


def test_reachable_ir_preserves_zero_and_unknown_tails():
    tree = parse('''function empty() end
    function prefix() return 1, empty() end
    function spread() return 1, unpack({}) end
    function main() prefix() spread() end''')
    # these look at calls of the cart's own functions, which on constants would be worked out at compile time instead
    cart = CartGen(tree, resolve(tree), builtins_from(EVALUATOR, []), [], 'counts.lua', True, folding=Folding.BUILTINS)
    counts = {name: cart.type_summaries.functions[info.index].result_count
              for name, info in cart.known_globals.items()}
    assert counts['prefix'] == ResultCount(1)
    assert counts['spread'] == VARYING


def test_zero_nil_and_expanded_tails_remain_distinct(tmp_path, run_cart):
    source = '''
    function empty() end
    function one() return nil end
    function passthrough(...) return ... end
    function length(...) return select("#",...) end
    function pair() return 7,{x=9} end
    function main()
        printh(length(empty()))
        printh(length(one()))
        printh(length(1,empty()))
        printh(length(1,one()))
        printh(length(passthrough()))
        printh(length(passthrough(nil)))
        local first,second,missing=passthrough(pair())
        printh(first)
        printh(second.x)
        printh(missing)
        return 0
    end
    '''
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['0', '1', '1', '2', '0', '1', '7', '9', '[nil]']


def test_expanded_prefixes_survive_nested_result_calls(tmp_path, run_cart):
    source = '''
    function pair(x) return x,{n=x+1} end
    function pass(...) return ... end
    function count(...) return select("#",...) end
    function main()
        local prefix,first,second=pass(3,pass(pair(7)))
        printh(prefix)
        printh(first)
        printh(second.n)
        printh(count(1,pass(pair(9))))
        return 0
    end
    '''
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['3', '7', '8', '3']


def test_a_branch_narrowing_a_variable_to_nothing_is_never_taken(tmp_path, run_cart):
    # t is only ever a table, so the code after the type test never runs, and split there has no count
    source = '''
    function pieces(t)
        if type(t) == "table" then return #t end
        return split(t, ",")
    end
    function main()
        printh(pieces({1, 2}))
        add({}, pieces({3}))
        return 0
    end
    '''
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['2']
