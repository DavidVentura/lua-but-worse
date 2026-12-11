import re
import pytest

from lbw.compile import compile_source
from conftest import EVALUATOR

LENT_STEP = re.compile(r"rt_pairs_next_borrowed\(")
COUNTED_STEP = re.compile(r"rt_pairs_next\(")

# a table with every part next() walks: an array of numbers, a shaped table's fields, and a hash part holding
# strings, numbers past the array and fractions
TABLES = '''
function sequence() return {10,20,30,40,50} end
function shaped() local t={x=1,y=2,name="n",flag=true} t.extra=5 t[1]=7 return t end
function mixed()
    local t={1,2,3}
    t.a="a" t.b="b" t[10]=10 t[0.5]="half" t[-3]="neg"
    for i=1,20 do t["k"..i]=i end
    return t
end
'''


def lines(source, directory, run_cart):
    directory.mkdir(exist_ok=True)
    run = run_cart(source, directory)
    assert run.returncode == 0, run.stdout + run.stderr
    return run.stdout.splitlines()


# next through a local, which the compiler doesn't take for the builtin, so the loop calls it each step
GENERIC_NEXT = 'step,t'


def walks(iterate: str, body: str) -> str:
    """A cart walking each table with `iterate` (pairs, next or the generic step), running `body` at each entry."""
    return TABLES + '''
    local step=next
    function walk(t)
        for k,v in ''' + iterate + ''' do
            printh(tostr(k).."="..tostr(v))
            ''' + body + '''
        end
    end
    function main()
        walk(sequence()) printh("-") walk(shaped()) printh("-") walk(mixed())
        return 0
    end
    '''


@pytest.mark.parametrize('body', [
    '',
    't[k]=v',
    't[k]=nil',
    'if k==5 then t[4]=nil t[5]=nil end',
    'if k==1 then t.a=nil t.x=nil t[10]=nil end',
    'if k=="k3" then t.k4=nil t.k5="again" end',
    'if type(v)=="number" then t[k]=v+1 end',
])
def test_pairs_walks_what_next_does(body, tmp_path, run_cart):
    direct = walks('pairs(t)', body)
    generated = compile_source(EVALUATOR, direct, test_hooks=True)
    assert LENT_STEP.search(generated) if body == '' else COUNTED_STEP.search(generated)
    expected = lines(walks(GENERIC_NEXT, body), tmp_path / "generic", run_cart)
    assert lines(direct, tmp_path / "pairs", run_cart) == expected
    assert lines(walks('next,t', body), tmp_path / "next", run_cart) == expected


def test_pairs_that_adds_keys_while_walking_goes_where_next_does(tmp_path, run_cart):
    # Lua leaves adding keys during a traversal undefined; the loop must still find its place as next() would
    body = 'if k==2 then t[#t+1]=99 end if k=="a" then for i=21,40 do t["n"..i]=i end end'
    assert lines(walks('pairs(t)', body), tmp_path / "pairs", run_cart) \
        == lines(walks(GENERIC_NEXT, body), tmp_path / "generic", run_cart)


def test_loop_that_only_reads_its_table_lends_each_entry(tmp_path, run_cart):
    source = TABLES + '''
    function has(t,e)
        local found=false
        for _,v in pairs(t) do if v==e then found=true end end
        return found
    end
    function main()
        local t=mixed()
        printh(tostr(has(t,"half"))..tostr(has(t,20))..tostr(has(t,"k")))
        printh(tostr(has(sequence(),30)))
        return 0
    end
    '''
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    assert LENT_STEP.search(generated) and not COUNTED_STEP.search(generated)
    assert lines(source, tmp_path, run_cart) == ['truetruefalse', 'true']


def test_nested_loops_over_one_table(tmp_path, run_cart):
    source = TABLES + '''
    function main()
        local t=shaped()
        local n=0
        for k,v in pairs(t) do
            for k2,v2 in pairs(t) do
                if k==k2 then n+=1 end
            end
        end
        printh(n)
        local inner={a={1,2},b={3}}
        for k,list in pairs(inner) do
            for i,v in pairs(list) do printh(k..i..v) end
        end
        return 0
    end
    '''
    assert lines(source, tmp_path, run_cart) == ['6', 'a11', 'a22', 'b13'] \
        or lines(source, tmp_path, run_cart) == ['6', 'b13', 'a11', 'a22']


def test_values_the_body_frees_stay_counted(tmp_path, run_cart):
    # clearing the entry drops the table's reference to its value while the loop variable still holds it
    source = '''
    function main()
        local t={}
        for i=1,4 do t["p"..i]={n=i} end
        local sum=0
        for k,v in pairs(t) do
            t[k]=nil
            sum+=v.n
        end
        printh(sum)
        local count=0
        for k in pairs(t) do count+=1 end
        printh(count)
        return 0
    end
    '''
    assert COUNTED_STEP.search(compile_source(EVALUATOR, source, test_hooks=True))
    assert lines(source, tmp_path, run_cart) == ['10', '0']


def test_loop_over_a_table_its_body_drops(tmp_path, run_cart):
    source = '''
    holder={items={a=1,b=2,c=3}}
    function main()
        local sum=0
        for k,v in pairs(holder.items) do
            holder.items=nil
            sum+=v
        end
        printh(sum)
        return 0
    end
    '''
    assert lines(source, tmp_path, run_cart) == ['6']


def test_pairs_of_nil_runs_no_iterations_and_of_a_number_fails_as_pico8s_pairs_does(tmp_path, run_cart):
    source = '''
    function main()
        local t=nil
        for k,v in pairs(t) do printh("never") end
        printh("done")
        local n=tonum("5")
        for k,v in pairs(n) do printh("never") end
        return 0
    end
    '''
    run = run_cart(source, tmp_path)
    assert run.stdout.splitlines()[0] == 'done'
    assert run.returncode != 0
    assert "bad argument #0 to '_pairs' (table expected, got number)" in run.stdout + run.stderr


def test_pairs_honours_a_metatables_pairs(tmp_path, run_cart):
    source = '''
    function main()
        local t=setmetatable({a=1},{__pairs=function(t) return next,{b=2},nil end})
        for k,v in pairs(t) do printh(k..v) end
        return 0
    end
    '''
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    assert not LENT_STEP.search(generated) and not COUNTED_STEP.search(generated)
    assert lines(source, tmp_path, run_cart) == ['b2']


def test_loop_reading_only_keys(tmp_path, run_cart):
    source = TABLES + '''
    function main()
        local t=mixed()
        local n=0
        for k in pairs(t) do n+=1 end
        printh(n)
        return 0
    end
    '''
    assert lines(source, tmp_path, run_cart) == ['28']
