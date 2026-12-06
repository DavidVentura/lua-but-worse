from functools import partial
import pytest

from conftest import EVALUATOR
from lbw.cartfold import Folding
from lbw.bounds import Bound
from lbw.compile import compile_source

# these look at calls of the cart's own functions, which on constants would be worked out at compile time instead
compile_source = partial(compile_source, folding=Folding.BUILTINS)


@pytest.mark.parametrize('bound, length, expected', [
    (Bound(start=1, step=1, offset=0, trim=0), None, True),
    (Bound(start=1, step=2, offset=1, trim=0), None, False),
    (Bound(start=1, step=2, offset=1, trim=0), 4, True),
    (Bound(start=1, step=2, offset=1, trim=0), 5, False),
    (Bound(start=1, step=1, offset=1, trim=1), None, True),
    (Bound(start=2, step=1, offset=-1, trim=0), None, True),
    (Bound(start=1, step=1, offset=-1, trim=0), None, False),
    (Bound(start=0, step=1, offset=0, trim=0), 3, False),
])
def test_a_bound_holds_when_every_index_its_loop_reads_is_in_the_table(bound, length, expected):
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
    return {kind for kind in ("rt_get_number(", "rt_get_maybe_number(") if kind in generated}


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
    assert fields_read_as(source) == {"rt_get_number("}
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
    assert "rt_get_maybe_number(" in fields_read_as(source)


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
    assert "rt_get_maybe_number(" in fields_read_as(source)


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
    assert fields_read_as(source) == {"rt_get_number("}
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['3', '5']
