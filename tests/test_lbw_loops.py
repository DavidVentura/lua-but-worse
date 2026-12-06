import re
from functools import partial

import pytest

from conftest import EVALUATOR, NO_FOLDING
from lbw import ir
from lbw.cartfold import Folding
from lbw.compile import compile_source
from lbw.loops import domains
from lbw.parser import parse
from lbw.resolve import resolve

# these look at calls of the cart's own functions, which on constants would be worked out at compile time instead
compile_source = partial(compile_source, folding=Folding.BUILTINS)

LENT_IPAIRS = re.compile(r"rt_ipairs_next_borrowed\(")
COUNTED_IPAIRS = re.compile(r"rt_ipairs_next\(")
PAIRS_STEP = re.compile(r"rt_pairs_next(_borrowed)?\(")


def lines(source, directory, run_cart):
    directory.mkdir(exist_ok=True)
    run = run_cart(source, directory)
    assert run.returncode == 0, run.stdout + run.stderr
    return run.stdout.splitlines()


def lowered_domains(source: str) -> list:
    """The domains of the loops of a main chunk."""
    tree = parse(source)
    resolution = resolve(tree)
    builtins = {"all", "pairs", "ipairs", "next", "inext", "printh"}
    program = ir.lower(resolution, [(resolution.main, tree)], {}, lambda name: name in builtins, NO_FOLDING)
    return list(domains(program[id(resolution.main)]))


def fields_read_as(source: str) -> set[str]:
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    return {kind for kind in ("rt_get_number(", "rt_get_maybe_number(") if kind in generated}


def test_every_kind_of_for_loop_is_a_domain_of_its_table():
    source = '''
    local t={1,2,3}
    for i=1,#t do printh(i) end
    for v in all(t) do printh(v) end
    for i,v in ipairs(t) do printh(v) end
    for k,v in pairs(t) do printh(v) end
    for k,v in next,t do printh(v) end
    for i,v in inext,t do printh(v) end
    '''
    found = lowered_domains(source)
    assert [domain.visit for domain in found] == [ir.Visit.COUNT, ir.Visit.ELEMENTS, ir.Visit.SEQUENCE,
                                                  ir.Visit.ENTRIES, ir.Visit.ENTRIES, ir.Visit.SEQUENCE]
    assert all(domain.body for domain in found)
    assert all((domain.source is None) == (domain.visit == ir.Visit.COUNT) for domain in found)
    assert [domain.key is not None for domain in found] == [True, False, True, True, True, True]


@pytest.mark.parametrize('iterate', ['next,t', 'next,t,nil', 'inext,t', 'inext,t,nil', 'inext,t,0'])
def test_the_raw_steps_from_the_first_key_are_loops_over_their_table(iterate):
    source = 'local t={1,2} for k,v in ' + iterate + ' do printh(v) end'
    assert [domain.visit for domain in lowered_domains(source)] in ([ir.Visit.ENTRIES], [ir.Visit.SEQUENCE])


@pytest.mark.parametrize('iterate', ['next,t,1', 'inext,t,1', 'next,f()', 'n,t'])
def test_a_raw_step_from_elsewhere_stays_a_call(iterate):
    source = 'local n,t=next,{1,2} for k,v in ' + iterate + ' do printh(v) end'
    assert lowered_domains(source) == []


def test_ipairs_reads_its_tables_elements_by_its_key(tmp_path, run_cart):
    source = '''
    function vec(x,y) return {x=x,y=y} end
    function main()
        local p=split("1,2,3,4")
        local out={}
        for i,v in ipairs(p) do add(out,vec(p[i],v)) end
        for i in inext,p do add(out,vec(p[i],i)) end
        for v in all(out) do printh(v.x+v.y) end
        return 0
    end
    '''
    assert fields_read_as(source) == {"rt_get_number("}
    assert lines(source, tmp_path, run_cart) == ['2', '4', '6', '8', '2', '4', '6', '8']


@pytest.mark.parametrize('read', ['p[i+1]', 'q[i]'])
def test_ipairs_key_bounds_only_its_own_table(read):
    source = '''
    function vec(x,y) return {x=x,y=y} end
    function main()
        local p,q=split("1,2,3,4"),split("1,2,3")
        local out={}
        for i,v in ipairs(p) do add(out,vec(''' + read + ''',v)) end
        for v in all(out) do printh(tostr(v.x)) end
        return 0
    end
    '''
    assert "rt_get_maybe_number(" in fields_read_as(source)


def test_ipairs_over_a_table_with_holes_loses_the_proof():
    source = '''
    function vec(x,y) return {x=x,y=y} end
    function main()
        local p=split("1,2,3,4")
        p[2]=nil
        local out={}
        for i,v in ipairs(p) do add(out,vec(p[i],v)) end
        for v in all(out) do printh(tostr(v.x)) end
        return 0
    end
    '''
    assert "rt_get_maybe_number(" in fields_read_as(source)


def test_ipairs_that_only_reads_its_table_lends_each_element(tmp_path, run_cart):
    source = '''
    function main()
        local list={{n=1},{n=2},{n=3}}
        local s=0
        for i,p in ipairs(list) do s+=p.n*i end
        for i in ipairs(list) do s+=i end
        printh(s)
        return 0
    end
    '''
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    assert LENT_IPAIRS.search(generated) and not COUNTED_IPAIRS.search(generated)
    assert lines(source, tmp_path, run_cart) == ['20']


@pytest.mark.parametrize('body', [
    'list[i]=nil',
    'if i==1 then deli(list,1) end',
    'if i==2 then add(list,{n=9}) end',
    'list[i+1]=nil',
])
def test_ipairs_that_may_change_its_table_keeps_counting(body, tmp_path, run_cart):
    source = '''
    function main()
        local list={{n=1},{n=2},{n=3}}
        for i,p in ipairs(list) do
            ''' + body + '''
            printh(i..":"..p.n)
        end
        for i=1,4 do printh(tostr(list[i] and list[i].n)) end
        return 0
    end
    '''
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    assert COUNTED_IPAIRS.search(generated)
    generic = source.replace("ipairs(list)", "ip(list)").replace("function main()", "local ip=ipairs function main()")
    assert lines(source, tmp_path / "direct", run_cart) == lines(generic, tmp_path / "generic", run_cart)


def test_ipairs_reads_raw_and_stops_at_the_first_nil(tmp_path, run_cart):
    source = '''
    function main()
        local t=setmetatable({1,2,nil,4},{__index=function(t,k) return k*10 end})
        for i,v in ipairs(t) do printh(i..":"..v) end
        for i,v in inext,t do printh(i.."="..v) end
        for i,v in ipairs({}) do printh("never") end
        return 0
    end
    '''
    assert lines(source, tmp_path, run_cart) == ['1:1', '2:2', '1=1', '2=2']


def test_ipairs_honours_a_metatables_ipairs(tmp_path, run_cart):
    source = '''
    function main()
        local t=setmetatable({1},{__ipairs=function(t) return inext,{7,8},0 end})
        for i,v in ipairs(t) do printh(i..v) end
        return 0
    end
    '''
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    assert not LENT_IPAIRS.search(generated) and not COUNTED_IPAIRS.search(generated)
    assert lines(source, tmp_path, run_cart) == ['17', '28']


def test_next_walks_its_table_even_where_a_metatable_has_pairs(tmp_path, run_cart):
    source = '''
    function main()
        local t=setmetatable({a=1},{__pairs=function(t) return next,{b=2},nil end})
        for k,v in next,t do printh(k..v) end
        for k,v in pairs(t) do printh(k..v) end
        return 0
    end
    '''
    assert PAIRS_STEP.search(compile_source(EVALUATOR, source, test_hooks=True))
    assert lines(source, tmp_path, run_cart) == ['a1', 'b2']


@pytest.mark.parametrize('iterate,error', [
    ('ipairs(n)', "bad argument #1 to 'inext' (table expected, got number)"),
    ('next,n', "bad argument #1 to 'next' (table expected, got number)"),
    ('next,nil', "bad argument #1 to 'next' (table expected, got nil)"),
    ('inext,nil', "bad argument #1 to 'inext' (table expected, got nil)"),
])
def test_raw_steps_refuse_what_their_builtin_does(iterate, error, tmp_path, run_cart):
    source = '''
    function main()
        for i,v in ipairs(nil) do printh("never") end
        printh("done")
        local n=tonum("5")
        for k,v in ''' + iterate + ''' do printh("never") end
        return 0
    end
    '''
    run = run_cart(source, tmp_path)
    assert run.stdout.splitlines()[0] == 'done'
    assert run.returncode != 0
    assert error in run.stdout + run.stderr


STRING_STEP = re.compile(r"rt_all_next_string\(")


def test_all_walks_a_string_by_its_characters(tmp_path, run_cart):
    source = '''
    function main()
        local s=sub("hello",1,rnd()<2 and 5 or 2)
        local out=""
        for c in all(s) do out=out..c.."|"..type(c).."," end
        printh(out)
        for c in all(sub("x",2)) do printh("never") end
        for c in all(sub("1a2",1)) do printh(tonum(c) or c) end
        return 0
    end
    '''
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    assert len(STRING_STEP.findall(generated)) == 3
    assert "rt_all_next(" not in generated
    assert lines(source, tmp_path, run_cart) == ['h|string,e|string,l|string,l|string,o|string,', '1', 'a', '2']


def test_all_over_a_string_or_a_table_steps_through_either(tmp_path, run_cart):
    source = '''
    function main()
        for v in all({sub("ab",1),{1,{},"t"},nil}) do
            for e in all(v) do printh(type(e)) end
        end
        for v in all(rnd()<2 and nil or "zz") do printh(v) end
        return 0
    end
    '''
    assert lines(source, tmp_path, run_cart) == ['string', 'string', 'number', 'table', 'string', 'z', 'z']


def test_the_iterator_all_gives_and_foreach_walk_a_string_too(tmp_path, run_cart):
    source = '''
    function main()
        local f=all(sub("ij",1))
        printh(f()) printh(f()) printh(tostr(f()))
        foreach(sub("fe",1), function(c) printh(c..type(c)) end)
        return 0
    end
    '''
    assert lines(source, tmp_path, run_cart) == ['i', 'j', '[nil]', 'fstring', 'estring']


@pytest.mark.parametrize('walked', ['5', 'true', 'function() end'])
def test_all_refuses_what_is_neither_a_table_nor_a_string(walked, tmp_path, run_cart):
    source = 'function main() for v in all(' + walked + ') do printh(v) end return 0 end'
    run = run_cart(source, tmp_path)
    assert run.returncode != 0
    assert "bad argument #1 to 'all'" in run.stdout + run.stderr
