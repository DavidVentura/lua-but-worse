import re
import pytest

from lbw.compile import compile_source
from conftest import EVALUATOR

# an all() step that lends each element, generic or for an array of one kind
BORROWED_STEP = re.compile(r"rt_all_next_borrowed(_boxed|_number|_handle|_truth)?\(")


def test_loop_that_only_reads_its_table_lends_each_element(tmp_path, run_cart):
    source = '''
    function vec(x,y) return {x=x,y=y} end
    function shift(points,d)
        local moved={}
        for p in all(points) do
            local q=vec(p.x+d,p.y)
            q.c=p.c
            add(moved,q)
        end
        return moved
    end
    function main()
        local points={}
        for i=1,4 do local p=vec(i,i*2) p.c=i add(points,p) end
        points[3]=nil
        for p in all(shift(points,10)) do printh(p.x..","..p.y..","..p.c) end
        return 0
    end
    '''
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    assert len(BORROWED_STEP.findall(generated)) == 2
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['11,2,1', '12,4,2', '14,8,4']


@pytest.mark.parametrize('body,expected', [
    ('del(list,v)', ['1', '2', '3', '4', '5']),
    ('if v==2 then add(list,9) end', ['1', '2', '3', '4', '5', '9']),
    ('grow(list,v)', ['1', '2', '3', '4', '5', '9']),
    ('list[v+1]=nil', ['1', '3', '5']),
    ('local other=list if v==1 then deli(other,1) end', ['1', '2', '3', '4', '5']),
    ('local f=list.f if f then f(list) end', ['1', '2', '3', '4', '5']),
])
def test_loop_that_may_change_its_table_keeps_counting(body, expected, tmp_path, run_cart):
    source = '''
    function grow(t,v) if v==2 then add(t,9) end end
    function main()
        local list={1,2,3,4,5}
        for v in all(list) do
            printh(v)
            ''' + body + '''
        end
        return 0
    end
    '''
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    assert not BORROWED_STEP.search(generated)
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == expected


def test_loop_over_a_table_reached_through_a_field_of_the_written_one(tmp_path, run_cart):
    source = '''
    function main()
        local list={1,2,3}
        local box={items=list}
        for v in all(box.items) do
            printh(v)
            if v==1 then deli(list,2) end
        end
        return 0
    end
    '''
    assert not BORROWED_STEP.search(compile_source(EVALUATOR, source, test_hooks=True))
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['1', '3']


def test_loop_that_writes_only_string_keys_elsewhere_lends_each_element(tmp_path, run_cart):
    source = '''
    names={}
    function main()
        local list={{n=1},{n=2},{n=3}}
        for p in all(list) do
            printh(p.n)
            names["n"..p.n]=p.n
        end
        printh(names.n2)
        return 0
    end
    '''
    assert BORROWED_STEP.search(compile_source(EVALUATOR, source, test_hooks=True))
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['1', '2', '3', '2']


@pytest.mark.parametrize('target,borrowed,expected', [
    ('{}', True, ['3']),
    ('points', False, ['-1', '0', '1', '1', '2', '3', '3', '1', '2', '3', '3', '3']),
])
def test_loop_over_a_parameter_adding_to_a_table_built_in_the_call_lends_each_element(target, borrowed, expected,
                                                                                         tmp_path, run_cart):
    source = '''
    function shift(points)
        local moved=''' + target + '''
        for p in all(points) do if p.v<2 then add(moved,{v=p.v+2}) end end
        return moved
    end
    function main()
        local t=shift(shift({{v=-1},{v=0},{v=1}}))
        for p in all(t) do printh(p.v) end
        return 0
    end
    '''
    # shift's result goes back in as its points, but a table built during a call isn't the one passed to it
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    shift = generated[generated.index("_shift_value(rt_value a0) {"):]
    assert bool(BORROWED_STEP.search(shift[:shift.index("\n}\n")])) == borrowed
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == expected
