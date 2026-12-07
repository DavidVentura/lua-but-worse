"""A constructor's tables are a site of their own in each context of its function, so the element kinds and fields
one caller's tables get don't reach what another caller reads, while the one body serving them all builds a table
every one of them can read."""
import re

import pytest

from conftest import EVALUATOR
from lbw import valueflow
from lbw.c import KindChecks
from lbw.compile import compile_source
from lbw.valueflow import Primitive, Table
from test_lbw_ownership import function_body
from test_lbw_valueflow import function, solved, variable

MAPPED = '''
function mp(array, fn)
    local r={}
    for e in all(array) do
        add(r, fn(e))
    end
    return r
end
function double(v) return {v[1]*2, v[2]*2} end
function shout(s) return s.."!" end
-- rnd(1) is below 1, so k is 0, which the compiler can't fold
function points(k)
    local pts=mp({{1,k+2},{3,4}}, double)
    local s=0
    for i=1,#pts do
        s+=pts[i][1]+pts[i][2]
    end
    return s
end
function words(k)
    local w=mp(split("a,b,"..(3+k)), shout)
    return w[1]..w[2]..w[3]
end
function main()
    local k=flr(rnd(1))
    printh(points(k))
    printh(words(k))
    return 0
end
'''


def output(source: str, tmp_path, run_cart, checks: KindChecks) -> list[str]:
    run = run_cart(source, tmp_path, kind_checks=checks)
    assert run.returncode == 0, run.stdout + run.stderr
    return run.stdout.splitlines()


def test_a_helper_called_with_different_elements_gives_each_caller_typed_reads():
    generated = compile_source(EVALUATOR, MAPPED, test_hooks=True)
    # mp's table in points holds only double's arrays of numbers, whatever it holds in words: what it gives there is
    # a table, read as one, with no test of what it is
    points = function_body(generated, "points")
    assert len(re.findall(r"int32_t \w+ = RT_ELEMENT\(rt_heap_indexed_table\(&TV, \w+\), int32_t, [01]\);", points)) == 2, points
    assert "rt_get(" not in points and "rt_get_num(" not in points, points


@pytest.mark.parametrize("checks", [KindChecks.TRUSTED, KindChecks.CHECKED])
def test_one_body_builds_tables_every_context_reads(tmp_path, run_cart, checks):
    assert output(MAPPED, tmp_path, run_cart, checks) == ["20", "a!b!3!"]


KEYED = '''
function box(v) return {x=v} end
function numbers(k)
    local b=box(2+k)
    b.y=3
    return b.x*b.y
end
function texts(k)
    local b=box("t"..k)
    return b.x..b.x
end
function main()
    local k=flr(rnd(1))
    printh(numbers(k))
    printh(texts(k))
    return 0
end
'''


@pytest.mark.parametrize("checks", [KindChecks.TRUSTED, KindChecks.CHECKED])
def test_a_constructor_builds_the_layout_of_all_its_contexts(tmp_path, run_cart, checks):
    # only numbers' table gains y, and only texts' holds a string at x: box builds one layout for both
    assert output(KEYED, tmp_path, run_cart, checks) == ["6", "t0t0"]


def test_what_one_context_adds_to_a_helpers_table_isnt_read_in_another():
    flow, infos = solved(MAPPED.replace("s+=pts[i][1]+pts[i][2]", "local row=pts[i] s+=row[1]+row[2]"))
    rows = flow.variable(variable(infos, "points", "row"))
    # an element read can miss, but what words' table holds, strings, never reaches here
    assert rows - {Primitive.NIL} and all(isinstance(value, Table) for value in rows - {Primitive.NIL}), rows


def test_a_call_reaching_the_tables_of_many_contexts_of_one_constructor_isnt_megamorphic():
    made = ",".join(["new()"] * (valueflow.MEGAMORPHIC + 6))
    flow, infos = solved(f'''
    function new() return {{}} end
    objs={{{made}}}
    function f(x) return x end
    function main()
        local g=objs[flr(rnd(70))+1]
        if (rnd(1)<0.5) g=f
        g(1)
    end
    ''')
    assert not any(context.site == valueflow.MERGED for context in flow.contexts), flow.contexts


def test_a_call_that_goes_megamorphic_leaves_no_context_of_its_own_for_what_it_reached_first():
    count = valueflow.MEGAMORPHIC + 6
    functions = "\n".join(f"function f{i}(x) return x end" for i in range(count))
    listed = ",".join(f"f{i}" for i in range(count))
    flow, infos = solved(f'''
    {functions}
    function many() return {{{listed}}} end
    function main()
        local g=f0
        if (rnd(1)<0.5) g=many()[flr(rnd({count}))+1]
        g(1)
    end
    ''')
    # f0 reaches the call before many's functions do: had it been called on its own then, its context would stay
    # beside the merged one the call joins once it can reach them all
    first = function(infos, "f0").index
    reached = [context for context in flow.contexts if context.function == first]
    assert reached and all(context.site == valueflow.MERGED for context in reached), reached


def test_a_merged_call_calls_what_it_reaches_after_merging():
    count = valueflow.MEGAMORPHIC + 6
    functions = "\n".join(f"function f{i}(x) return x end" for i in range(count))
    listed = ",".join(f"f{i}" for i in range(count))
    flow, infos = solved(f'''
    {functions}
    function late(x) return x end
    fs={{{listed}}}
    function main()
        local g=fs[flr(rnd({count}))+1]
        g(1)
    end
    function _update()
        add(fs,late)
    end
    ''')
    late = function(infos, "late").index
    reached = [context for context in flow.contexts if context.function == late]
    assert reached and all(context.site == valueflow.MERGED for context in reached), reached
