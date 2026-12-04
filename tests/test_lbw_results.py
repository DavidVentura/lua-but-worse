import pytest

from lbw import ast
from lbw.builtin_facts import BUILTINS, UNKNOWN
from lbw.parser import parse
from lbw.resolve import resolve
from lbw.results import CountState, Position, ResultCount, project
from lbw.summaries import argument_count, result_counts


@pytest.mark.parametrize("tail,prefix,expected", [
    (0, 2, 2), (1, 2, 3), (3, 0, 3), (UNKNOWN, 2, UNKNOWN), (None, 2, None),
])
def test_count_composition(tail, prefix, expected):
    assert ResultCount.from_legacy(tail).with_prefix(prefix).to_legacy() == expected


def test_count_join_and_compatibility():
    unresolved = ResultCount(CountState.UNRESOLVED)
    unknown = ResultCount(CountState.UNKNOWN)
    zero, one = ResultCount(0), ResultCount(1)
    assert unresolved.join(one) == one
    assert one.join(unresolved) == one
    assert one.join(one) == one
    assert zero.join(one) == unknown
    assert unknown.join(one) == unknown
    assert one.fits(1, 2)
    assert not zero.fits(1, 2)
    assert unknown.fits(0, None)
    assert not unknown.fits(0, 2)
    with pytest.raises(ValueError):
        unresolved.fits(0, None)


@pytest.mark.parametrize("tail,expected", [
    (0, [Position.PREFIX, Position.PREFIX, Position.MISSING, Position.MISSING, Position.MISSING]),
    (1, [Position.PREFIX, Position.PREFIX, Position.FIRST_TAIL, Position.MISSING, Position.MISSING]),
    (2, [Position.PREFIX, Position.PREFIX, Position.FIRST_TAIL, Position.LATER_TAIL, Position.MISSING]),
    (UNKNOWN, [Position.PREFIX, Position.PREFIX, Position.FIRST_TAIL_OR_MISSING, Position.LATER_TAIL, Position.LATER_TAIL]),
])
def test_positional_projection(tail, expected):
    count = ResultCount.from_legacy(tail)
    assert [project(2, count, i) for i in range(5)] == expected


def test_argument_count_preserves_zero_and_unknown_tails():
    tree = parse('return 1, f()')
    values = tree.stmts[0].values
    assert argument_count(values, lambda _: 0) == 1
    assert argument_count(values, lambda _: UNKNOWN) == UNKNOWN


def test_summary_preserves_unknown_builtin_count_with_prefix():
    tree = parse('function f() return 1, unpack({}) end')
    res = resolve(tree)
    function = tree.stmts[0].values[0]
    assert isinstance(function, ast.Function)
    call = function.body.stmts[0].values[-1]
    info = res.function(function)
    counts = result_counts(res, [(info, function.body)], {'f': info}, lambda _: True, BUILTINS,
                           {id(call): UNKNOWN})
    assert counts[id(info)] == UNKNOWN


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
