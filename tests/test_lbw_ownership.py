import re

import pytest

from lbw.compile import compile_source
from lbw.lattice import ANY, BOOL, FUN, NIL, NONE, NUM, STR, TAB, THREAD
from lbw.ownership import Lifetime, Ownership, classify
from conftest import EVALUATOR


@pytest.mark.parametrize("types", [NIL, BOOL, NUM, NIL | BOOL | NUM])
def test_scalar_needs_neither_retain_nor_decref(types):
    for lifetime in Lifetime:
        result = classify(types, lifetime)
        assert result == Ownership.SCALAR


@pytest.mark.parametrize("types", [STR, FUN, STR | FUN])
def test_immortal_references_need_neither_retain_nor_decref(types):
    result = classify(types, Lifetime.IMMORTAL)
    assert result == Ownership.IMMORTAL_REFERENCE


@pytest.mark.parametrize("types", [TAB, THREAD, TAB | THREAD])
def test_definite_reference_can_skip_tag_checks(types):
    result = classify(types, Lifetime.MAY_BE_COUNTED)
    assert result == Ownership.COUNTED_REFERENCE


@pytest.mark.parametrize("types", [STR, FUN, STR | TAB, FUN | THREAD])
def test_maybe_pinned_references_test_their_tag(types):
    result = classify(types, Lifetime.MAY_BE_COUNTED)
    assert result == Ownership.MAYBE_COUNTED


@pytest.mark.parametrize("types", [NONE, ANY, NIL | TAB, NUM | STR])
def test_unknown_or_mixed_values_require_checked_counting(types):
    result = classify(types, Lifetime.MAY_BE_COUNTED)
    assert result == Ownership.MAYBE_COUNTED


def test_scalar_and_immortal_are_distinct():
    assert Ownership.SCALAR != Ownership.IMMORTAL_REFERENCE


def test_unseen_type_is_not_proven_immortal():
    assert classify(NONE, Lifetime.IMMORTAL) == Ownership.MAYBE_COUNTED


def test_invalid_inputs_fail():
    with pytest.raises(ValueError):
        classify(-1, Lifetime.MAY_BE_COUNTED)
    with pytest.raises(ValueError):
        classify(ANY << 1, Lifetime.MAY_BE_COUNTED)
    with pytest.raises(TypeError):
        classify(STR, True)


@pytest.mark.parametrize('expression,expected', [
    ('nil', '[nil]'),
    ('"pinned"', 'pinned'),
    ('sub("dynamic!",1,7)', 'dynamic'),
    ('{n=7}', '7'),
])
def test_copied_values_survive_aliases_overwrites_and_joins(expression, expected, tmp_path, run_cart):
    source = '''
    function choose(flag)
        local value=''' + expression + '''
        local alias=value
        if flag then value=alias else value=nil end
        local closure=function() return alias end
        value=nil
        return closure
    end
    function main()
        local f=choose(true)
        local value=f()
        if type(value)=="table" then printh(value.n) else printh(value) end
        return 0
    end
    '''
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == [expected]


def test_static_and_captured_closures_keep_distinct_lifetimes(tmp_path, run_cart):
    source = '''
    function make()
        local t={n=9}
        local static=function() return 4 end
        local dynamic=function() return t.n end
        local pair={static,dynamic}
        return pair
    end
    function main()
        local pair=make()
        printh(pair[1]())
        printh(pair[2]())
        return 0
    end
    '''
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['4', '9']


def test_captured_dynamic_values_survive_suspension_and_loop_reuse(tmp_path, run_cart):
    source = '''
    function worker()
        for i=1,3 do
            local text=sub("dynamic!",1,7)
            local t={n=i,text=text}
            local read=function() return t.n,t.text end
            yield(read)
            local n,s=read()
            local copied={n=n,text=s}
            text=nil
            t=nil
            yield(copied)
        end
    end
    function main()
        local co=cocreate(worker)
        for i=1,3 do
            local ok,read=coresume(co)
            local n,s=read()
            printh(n)
            printh(s)
            local good,copied=coresume(co)
            printh(copied.n)
            printh(copied.text)
        end
        return 0
    end
    '''
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['1', 'dynamic', '1', 'dynamic',
                                       '2', 'dynamic', '2', 'dynamic',
                                       '3', 'dynamic', '3', 'dynamic']


def function_body(generated: str, name: str) -> str:
    match = re.search(rf"\nstatic \w+ f\d+_{name}\w*\([^;{{]*\) {{\n.*?\n}}\n", generated, re.S)
    assert match, name
    return match.group(0)


def test_a_local_built_in_storage_two_callers_up_is_released_by_its_tag(tmp_path, run_cart):
    # minus builds where rotate says through vec, so d may be a frame table, which a trusted build doesn't count:
    # an untested release would call out of line to do nothing
    source = '''
    function vec(x,y) return {x=x,y=y} end
    function minus(a,b) return vec(a.x-b.x,a.y-b.y) end
    function rotate(points,o)
        local out={}
        for p in all(points) do
            local d=minus(p,o)
            add(out,vec(d.y,d.x))
        end
        return out
    end
    function main()
        for p in all(rotate({vec(1,2),vec(3,5)},vec(1,1))) do printh(p.x..","..p.y) end
        return 0
    end
    '''
    rotate = function_body(compile_source(EVALUATOR, source, test_hooks=True), "rotate")
    assert "_table" in rotate
    assert "rt_release_ref" not in rotate
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ["1,0", "4,2"]


def run_lines(source: str, tmp_path, run_cart) -> list[str]:
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    return run.stdout.splitlines()


def test_a_reference_moves_into_a_local_and_out_as_the_result_at_its_last_use(tmp_path, run_cart):
    source = '''
    tvec={}
    function vec(x,y,z)
        local v={x or 0,y or 0,z or 0}
        setmetatable(v,tvec)
        return v
    end
    function obj(x) return setmetatable({x=x},tvec) end
    function main()
        local before=__internal_debug_tables_used()
        for i=1,3 do
            local a=vec(i,2)
            local o=obj(a[1])
            printh(a[1]+a[3]+o.x)
        end
        printh(__internal_debug_tables_used()-before)
        return 0
    end
    '''
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    for name in ("vec", "obj"):
        body = function_body(generated, name)
        assert "rt_init" not in body and "rt_store" not in body and "rt_std_setmetatable" not in body, body
        assert "rt_release" not in body, body
    assert run_lines(source, tmp_path, run_cart) == ["2", "4", "6", "0"]


def test_a_reference_moves_into_an_array_a_field_and_a_closure_only_at_its_last_use(tmp_path, run_cart):
    source = '''
    function vec(x,y) return {x=x,y=y} end
    function build(n)
        local out,holder={},{p=vec(0,0)}
        for i=1,n do
            local v=vec(i,-i)
            add(out,v)
            local w=vec(i,i)
            add(out,w)
            printh(w.x+w.y)
            holder.p=vec(i*2,0)
        end
        local last=vec(n,n)
        local read=function() return last.x end
        return out,holder,read
    end
    function main()
        local before=__internal_debug_tables_used()
        local out,holder,read=build(3)
        printh(#out..","..out[1].y..","..out[6].x..","..holder.p.x..","..read())
        out,holder,read=nil,nil,nil
        printh(__internal_debug_tables_used()-before)
        return 0
    end
    '''
    build = function_body(compile_source(EVALUATOR, source, test_hooks=True), "build")
    assert build.count("rt_append_handle_owned(") == 1 and build.count("rt_append_handle(") == 1, build
    assert "rt_put_owned(" in build and "rt_shape_given(" in build and "rt_incref" not in build, build
    assert run_lines(source, tmp_path, run_cart) == ["2", "4", "6", "6,-1,3,6,3", "0"]


def test_a_reference_moves_on_the_path_where_it_dies_and_is_released_on_the_other(tmp_path, run_cart):
    source = '''
    function pick(flag,n)
        local t={n=n}
        local kept
        if flag then
            kept=t
        else
            printh(t.n)
        end
        return kept
    end
    function main()
        local before=__internal_debug_tables_used()
        local kept=pick(true,1)
        local none=pick(false,2)
        printh(kept.n)
        printh(none==nil)
        kept=nil
        printh(__internal_debug_tables_used()-before)
        return 0
    end
    '''
    assert run_lines(source, tmp_path, run_cart) == ["2", "1", "true", "0"]


def test_an_element_lent_by_the_step_outlives_its_removal_and_a_store_elsewhere_keeps_its_own(tmp_path, run_cart):
    # the bodies remove what they were given, and call code the compiler can't see into, so no element is lent from
    # the table: the step's own reference keeps each alive until the next step
    source = '''
    function make(n)
        local t={}
        for i=1,n do add(t,{n=i,tag="e"..i}) end
        return t
    end
    function main()
        local before=__internal_debug_tables_used()
        local hook=function(t,e) if e.n%2==0 then del(t,e) end end
        local t=make(6)
        local kept,last={}
        for e in all(t) do
            hook(t,e)
            del(t,e)
            if e.n%3==0 then add(kept,e) end
            last=e
            printh(e.tag)
        end
        printh(#t..","..#kept..","..last.n)
        local u=make(4)
        foreach(u,function(e) del(u,e) printh(e.n) end)
        local w={a={n=1},b={n=2},c={n=3}}
        local seen=0
        for k,v in pairs(w) do
            w[k]=nil
            seen+=v.n
        end
        printh(seen..","..tostr(next(w)==nil))
        t,kept,last,u,w=nil,nil,nil,nil,nil
        printh(__internal_debug_tables_used()-before)
        return 0
    end
    '''
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    main = function_body(generated, "main")
    assert re.search(r"\bL\d+_e = rt_all_next_handle\(", main), main
    assert re.search(r"\bL\d+_k = rt_pairs_next\(", main), main
    assert run_lines(source, tmp_path, run_cart) == ["e1", "e2", "e3", "e4", "e5", "e6", "0,2,6",
                                                     "1", "2", "3", "4", "6,true", "0"]


def test_an_element_lent_by_the_step_survives_a_yield_inside_the_loop(tmp_path, run_cart):
    source = '''
    function worker(t)
        for e in all(t) do
            del(t,e)
            yield(e)
            printh(e.n)
        end
    end
    function main()
        local before=__internal_debug_tables_used()
        local t={}
        for i=1,3 do add(t,{n=i}) end
        local co=cocreate(worker)
        local ok,e=coresume(co,t)
        while e do
            t=nil
            printh("got "..e.n)
            ok,e=coresume(co)
        end
        co=nil
        printh(__internal_debug_tables_used()-before)
        return 0
    end
    '''
    assert run_lines(source, tmp_path, run_cart) == ["got 1", "1", "got 2", "2", "got 3", "3", "0"]
