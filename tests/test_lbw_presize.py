import re
from functools import partial

import pytest

from conftest import EVALUATOR
from lbw.cartfold import Folding
from lbw.compile import compile_source

# these look at calls of the cart's own functions, which on constants would be worked out at compile time instead
compile_source = partial(compile_source, folding=Folding.BUILTINS)

RESERVE = re.compile(r"rt_reserve_(appends|elements)\((.*)\);")


def reserves(source: str) -> list[tuple[str, str]]:
    return RESERVE.findall(compile_source(EVALUATOR, source, test_hooks=True))


def lines(source, directory, run_cart):
    directory.mkdir(exist_ok=True)
    run = run_cart(source, directory)
    assert run.returncode == 0, run.stdout + run.stderr
    return run.stdout.splitlines()


def cart(body: str, before: str = '') -> str:
    return before + '''
    function show(t) local s=#t..":" for v in all(t) do s=s..v.."," end printh(s) end
    function main()
        ''' + body + '''
        return 0
    end
    '''


@pytest.mark.parametrize('body,expected', [
    ('local t={} for i=1,5 do add(t,i*2) end show(t)', ['5:2,4,6,8,10,']),
    ('local t={} for i=1,5 do t[#t+1]=i end show(t)', ['5:1,2,3,4,5,']),
    ('local t={} for i=1,3 do add(t,i) add(t,-i) end show(t)', ['6:1,-1,2,-2,3,-3,']),
    ('local t={9} for i=10,1,-3 do add(t,i) end show(t)', ['5:9,10,7,4,1,']),
    ('local t={} for i=0.5,2.5,0.5 do add(t,i) end show(t)', ['5:0.5,1,1.5,2,2.5,']),
    ('local t={} for i=1,4 do t[i]=i*i end show(t)', ['4:1,4,9,16,']),
    ('local t={} local s={5,6,7} for v in all(s) do add(t,v+1) end show(t)', ['3:6,7,8,']),
    ('local t={} local s={5,6,7} for i,v in ipairs(s) do t[i]=v end show(t)', ['3:5,6,7,']),
    ('local t={} local s={5,6,7} for i,v in inext,s do t[#t+1]=v*i end show(t)', ['3:5,12,21,']),
    ('local t={} for c in all(sub("hello",2)) do add(t,c) end show(t)', ['4:e,l,l,o,']),
])
def test_a_loop_adding_on_every_step_reserves_its_count_first(body, expected, tmp_path, run_cart):
    source = cart(body)
    assert len(reserves(source)) == 1
    assert lines(source, tmp_path, run_cart) == expected


def test_the_count_comes_from_a_stop_known_only_as_the_loop_starts(tmp_path, run_cart):
    source = cart('for n in all({0,3,-2,1}) do local t={} for i=1,n do add(t,i) end show(t) end')
    assert [kind for kind, _ in reserves(source)] == ['appends']
    assert lines(source, tmp_path, run_cart) == ['0:', '3:1,2,3,', '0:', '1:1,']


@pytest.mark.parametrize('body', [
    'local t={} for i=1,0 do add(t,i) end show(t)',
    'local t={} for i=5,1 do add(t,i) end show(t)',
    'local t={} for i=1,5,0 do break end show(t)',
    'local t={} for v in all({}) do add(t,v) end show(t)',
    'local t={} for i,v in ipairs(nil) do add(t,v) end show(t)',
])
def test_a_loop_that_doesnt_run_reserves_nothing(body, tmp_path, run_cart):
    assert lines(cart(body), tmp_path, run_cart) == ['0:']


@pytest.mark.parametrize('body', [
    # only some steps add, so the count is only a most
    'local t={} for i=1,6 do if i%2==0 then add(t,i) end end show(t)',
    'local t={} for i=1,6 do add(t,i) if i>3 then add(t,i) end end show(t)',
    # a step can leave the loop before the count is reached
    'local t={} for i=1,6 do if i>3 then break end add(t,i) end show(t)',
    # a value that can be nil adds nothing
    'local t={} local s={1,nil,3} for i=1,3 do add(t,s[i]) end show(t)',
    # keys that don't start at 1 go to the hash part
    'local t={} for i=2,4 do t[i]=i end printh(#t)',
    'local t={} for i=1,4,2 do t[i]=i end printh(#t)',
    # the table changes under the loop
    'local t={} for i=1,4 do add(t,i) if i==2 then t={} end end show(t)',
    'local t={} for i=1,4 do add(t,i) if i==2 then del(t,1) end end show(t)',
    # the walked table changes under the loop, so its length isn't the count
    'local t={} local s={1,2,3} for v in all(s) do add(t,v) if v==1 then del(s,3) end end show(t)',
    # pairs gives no count
    'local t={} for k,v in pairs({a=1,b=2}) do add(t,v) end printh(#t)',
])
def test_a_loop_whose_count_isnt_known_grows_as_it_goes(body, tmp_path, run_cart):
    source = cart(body)
    assert reserves(source) == []
    generic = lines(source, tmp_path, run_cart)
    assert generic


def test_a_table_a_call_in_the_loop_can_replace_grows_as_it_goes(tmp_path, run_cart):
    source = cart('list={} for i=1,4 do add(list,i) swap(i) end show(list) show(old)',
                  'function swap(i) if i==2 then old=list list={} end end')
    assert reserves(source) == []
    assert lines(source, tmp_path, run_cart) == ['2:3,4,', '2:1,2,']


def test_a_global_table_the_loop_leaves_alone_is_reserved(tmp_path, run_cart):
    source = cart('stars={} for i=1,4 do add(stars,vec(i)) end show(stars)', 'function vec(i) return i*10 end')
    assert [kind for kind, table in reserves(source) if table.startswith("G[")] == ['appends']
    assert lines(source, tmp_path, run_cart) == ['4:10,20,30,40,']


def test_a_table_that_escaped_before_the_loop_is_reserved_where_the_loop_still_grows_it(tmp_path, run_cart):
    source = cart('local t={1} keep(t) for i=1,3 do add(t,i) end show(t) show(kept)', 'function keep(t) kept=t end')
    assert len(reserves(source)) == 1
    assert lines(source, tmp_path, run_cart) == ['4:1,1,2,3,', '4:1,1,2,3,']


def test_nested_loops_reserve_at_each_run_of_the_inner_one(tmp_path, run_cart):
    source = cart('''
        local grid,flat={},{}
        for y=1,3 do
            local row={}
            for x=1,y do add(row,x*y) add(flat,x) end
            add(grid,row)
        end
        for row in all(grid) do show(row) end
        show(flat)
    ''')
    # the inner loop grows a new row at each run, and the outer one adds to grid on every step; flat keeps growing
    # across the inner loop's runs, which doubling serves
    assert sorted(kind for kind, _ in reserves(source)) == ['appends', 'appends']
    assert lines(source, tmp_path, run_cart) == ['1:1,', '2:2,4,', '3:3,6,9,', '6:1,1,2,1,2,3,']


def test_reserving_again_and_again_keeps_doubling(tmp_path, run_cart):
    # each call asks for a little more room than the last; the array must not be copied each time
    source = cart('''
        for j=1,200 do spawn() end
        local s=0 for v in all(parts) do s+=v end
        printh(#parts..":"..s)
    ''', 'parts={} function spawn() for i=1,3 do add(parts,i) end end')
    assert len(reserves(source)) == 1
    assert lines(source, tmp_path, run_cart) == ['600:1200']


def test_a_reserved_table_keeps_what_it_held_and_takes_more_than_it_reserved(tmp_path, run_cart):
    source = cart('''
        local t={1,2,3,4,5}
        for i=1,3 do t[i]=-i end
        for i=1,2 do add(t,i) end
        add(t,99) t[#t+1]=100
        show(t)
    ''')
    assert len(reserves(source)) == 2
    assert lines(source, tmp_path, run_cart) == ['9:-1,-2,-3,4,5,1,2,99,100,']


def test_a_table_an_outer_loop_lends_is_reserved_through_its_variable(tmp_path, run_cart):
    source = cart('''
        local rows={{},{},{}}
        for row in all(rows) do for i=1,3 do add(row,i) end end
        for row in all(rows) do show(row) end
    ''')
    assert len(reserves(source)) == 1
    assert lines(source, tmp_path, run_cart) == ['3:1,2,3,', '3:1,2,3,', '3:1,2,3,']


def test_a_table_captured_by_a_closure_the_loop_calls_grows_as_it_goes(tmp_path, run_cart):
    source = cart('''
        local t={}
        local function swap(i) if i==2 then t={} end end
        for i=1,4 do add(t,i) swap(i) end
        show(t)
    ''')
    assert reserves(source) == []
    assert lines(source, tmp_path, run_cart) == ['2:3,4,']


def test_a_list_rebuilt_from_the_last_one_it_built_is_reserved(tmp_path, run_cart):
    # the walked table and the one built come from the same constructor; adding to the one built never shortens
    # the walk, whichever it is
    source = cart('''
        pts={} for i=1,3 do add(pts,{x=i}) end
        for j=1,2 do pts=moved(pts) end
        local s="" for p in all(pts) do s=s..p.x.."," end printh(s)
    ''', 'function moved(ps) local out={} for p in all(ps) do local q={x=p.x+10} q.y=p.x add(out,q) end return out end')
    assert len(reserves(source)) == 2
    assert lines(source, tmp_path, run_cart) == ['21,22,23,']


def test_a_loop_adding_to_the_table_it_walks_stops_where_it_would(tmp_path, run_cart):
    source = cart('local t={1,2} for i,v in ipairs(t) do if i<5 then t[#t+1]=v*10 end end show(t)')
    assert lines(source, tmp_path, run_cart) == ['6:1,2,10,20,100,200,']


def test_all_over_a_string_or_a_table_reserves_what_either_has(tmp_path, run_cart):
    source = cart('for s in all({sub("abc",2),{1,2,3}}) do local t={} for v in all(s) do add(t,v) end show(t) end')
    [(kind, steps)] = reserves(source)
    assert kind == 'appends' and 'rt_all_length(' in steps
    assert lines(source, tmp_path, run_cart) == ['2:b,c,', '3:1,2,3,']
