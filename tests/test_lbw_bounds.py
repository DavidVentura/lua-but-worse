from functools import partial
import pytest

from conftest import EVALUATOR
from lbw.cartfold import Folding
from lbw.bounds import Bound, Edge
from lbw.compile import compile_source

# these look at calls of the cart's own functions, which on constants would be worked out at compile time instead
compile_source = partial(compile_source, folding=Folding.BUILTINS)


# the ranges loops over a table's length give their keys, the table's length being #t
T = "t"


@pytest.mark.parametrize('bound, length, expected', [
    # for i=1,#t: t[i]
    (Bound(Edge(1), Edge(0, T)), None, True),
    # for i=1,#t,2: t[i+1], which only an even length keeps within
    (Bound(Edge(2), Edge(1, T), 2), None, False),
    (Bound(Edge(2), Edge(1, T), 2), 4, True),
    (Bound(Edge(2), Edge(1, T), 2), 5, False),
    # for i=1,#t-1: t[i+1]
    (Bound(Edge(2), Edge(0, T)), None, True),
    # for i=2,#t: t[i-1]
    (Bound(Edge(1), Edge(-1, T)), None, True),
    # for i=1,#t: t[i-1]
    (Bound(Edge(0), Edge(-1, T)), None, False),
    (Bound(Edge(0), Edge(0, T)), 3, False),
    # t[3]
    (Bound(Edge(3), Edge(3)), 3, True),
    (Bound(Edge(3), Edge(3)), 2, False),
    (Bound(Edge(3), Edge(3)), None, False),
    # for i=#t,1,-2: t[i] and t[i-1], counted from the top
    (Bound(Edge(1), Edge(0, T), 2, from_high=True), 5, True),
    (Bound(Edge(0), Edge(-1, T), 2, from_high=True), 5, False),
    (Bound(Edge(0), Edge(-1, T), 2, from_high=True), 4, True),
    # a loop that doesn't run reads nothing
    (Bound(Edge(1), Edge(-1, T)), 0, True),
    # for i,v in ipairs(t): t[i], whose key at position 32768 is -32768, so only a length known short of it holds
    (Bound(Edge(1), Edge(0, T), positions=True), 100, True),
    (Bound(Edge(1), Edge(0, T), positions=True), 32767, True),
    (Bound(Edge(1), Edge(0, T), positions=True), 32768, False),
    (Bound(Edge(1), Edge(0, T), positions=True), None, False),
])
def test_a_bound_holds_when_every_key_it_reaches_is_in_the_table(bound, length, expected):
    assert bound.within(length) == expected


POLYGON = '''
function vec(x,y) return {x=x,y=y} end
function polygon(s)
    local p=split(s)
    local out={}
    for i=1,#p,2 do add(out,vec(p[i],p[i+1])) end
    return out
end
'''


def fields_read_as(source: str) -> set[str]:
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    return {kind for kind in ("rt_number_at(", "rt_maybe_number_at(") if kind in generated}


def test_pairs_read_from_constant_splits_of_even_length_are_never_nil(tmp_path, run_cart):
    source = POLYGON + '''
    function main()
        local s=0
        for v in all(polygon("1,2,3,4")) do s+=v.x*v.y end
        for v in all(polygon("5,6")) do s+=v.x*v.y end
        printh(s)
        return 0
    end
    '''
    assert fields_read_as(source) == {"rt_number_at("}
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['44']


def test_pairs_read_from_a_split_that_can_have_an_odd_length_can_be_nil():
    # one of the texts leaves its last pair without a second; a text not known when compiling gives pieces that
    # can be strings, so its fields are boxed whatever their length
    source = POLYGON + '''
    function main()
        for v in all(polygon("1,2,3,4")) do printh(tostr(v.x)..tostr(v.y)) end
        for v in all(polygon("1,2,3")) do printh(tostr(v.x)..tostr(v.y)) end
        return 0
    end
    '''
    assert "rt_maybe_number_at(" in fields_read_as(source)


@pytest.mark.parametrize('change', [
    'add(p,5)',
    'del(p,1)',
    'deli(p,1)',
    'p[flr(rnd(1))+5]=5',
    'rawset(p,5,5)',
    'setmetatable(p,{__len=function() return 4 end})',
])
def test_a_split_table_changed_after_it_is_built_loses_the_proof(change):
    source = '''
    function vec(x,y) return {x=x,y=y} end
    function main()
        local p=split("1,2,3,4")
        ''' + change + '''
        local out={}
        for i=1,#p,2 do add(out,vec(p[i],p[i+1])) end
        for v in all(out) do printh(tostr(v.x)..tostr(v.y)) end
        return 0
    end
    '''
    assert "rt_maybe_number_at(" in fields_read_as(source)


def test_a_loop_stopping_one_short_of_the_end_reads_the_next_element(tmp_path, run_cart):
    source = '''
    function vec(x,y) return {x=x,y=y} end
    function main()
        local p=split("1,2,3")
        local out={}
        for i=1,#p-1 do add(out,vec(p[i],p[i+1])) end
        for v in all(out) do printh(v.x + v.y) end
        return 0
    end
    '''
    assert fields_read_as(source) == {"rt_number_at("}
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['3', '5']


def test_constant_keys_within_a_positional_constructor_read_its_elements(tmp_path, run_cart):
    source = '''
    function vec(x,y) return {x=x,y=y} end
    function ends(p) return vec(p[1],p[3]) end
    function main()
        local a,b=ends({1,2,3}),ends({4,5,6})
        printh(a.x+a.y+b.x+b.y)
        return 0
    end
    '''
    assert fields_read_as(source) == {"rt_number_at("}
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['14']


GRID = '''
function vec(x,y) return {x=x,y=y} end
function row() return {0,0,0} end
function main()
    local m={row(),row(),row()}
    for x=1,3 do
        for y=1,3 do m[x][y]=x*y end
    end
    CHANGE
    local out={}
    for x=1,3 do add(out,vec(m[x][1],m[x][3])) end
    for v in all(out) do printh(tostr(v.x)..","..tostr(v.y)) end
    return 0
end
'''


def test_writes_within_a_length_keep_it_and_nested_loops_read_within_it(tmp_path, run_cart):
    # the rows are a trailing call's one result each, and the loops write and read inside both lengths
    source = GRID.replace("CHANGE", "")
    assert fields_read_as(source) == {"rt_number_at("}
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['1,3', '2,6', '3,9']


@pytest.mark.parametrize('change', [
    'm[1][4]=1',
    'm[2][1]=nil',
    'm[1][flr(rnd(1))+1]=5',
    'add(m[1],5)',
    'del(m[1],0)',
])
def test_a_write_that_can_change_a_length_loses_the_proof(change):
    assert "rt_maybe_number_at(" in fields_read_as(GRID.replace("CHANGE", change))


def test_a_call_whose_count_of_results_varies_leaves_its_constructor_without_a_length():
    source = '''
    function vec(x,y) return {x=x,y=y} end
    function more() if rnd(2)<1 then return 2 end return 2,3 end
    function main()
        local p={1,more()}
        local v=vec(p[1],p[2])
        printh(tostr(v.x)..tostr(v.y))
        return 0
    end
    '''
    assert "rt_maybe_number_at(" in fields_read_as(source)


def test_a_call_of_two_results_gives_its_constructor_a_length_one_longer(tmp_path, run_cart):
    source = GRID.replace("function row() return {0,0,0} end", "function row() return {0,0,0},{0,0,0} end")
    source = source.replace("CHANGE", "m[4][2]=1")
    assert fields_read_as(source) == {"rt_number_at("}
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['1,3', '2,6', '3,9']


def test_a_loop_stepping_down_by_two_reads_each_pair_below_its_variable(tmp_path, run_cart):
    source = '''
    function vec(x,y) return {x=x,y=y} end
    function main()
        local p=split("1,2,3,4")
        local out={}
        for i=#p,2,-2 do add(out,vec(p[i-1],p[i])) end
        for v in all(out) do printh(v.x*v.y) end
        return 0
    end
    '''
    assert fields_read_as(source) == {"rt_number_at("}
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['12', '2']


def test_a_class_whose_index_table_has_no_elements_reads_them_from_its_own_array(tmp_path, run_cart):
    # a present element never asks __index, so a methods table there adds no nil to the reads
    source = '''
    vt={__index={len=function(s) return s[1]+s[2] end}}
    function v2(x,y) return setmetatable({x or 0,y or 0},vt) end
    function vec(x,y) return {x=x,y=y} end
    function main()
        local a=v2(1+flr(rnd()),2+flr(rnd()))
        local b=vec(a[1],a[2])
        printh(b.x+b.y+a:len())
        return 0
    end
    '''
    assert fields_read_as(source) == {"rt_number_at("}
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['6']
