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
