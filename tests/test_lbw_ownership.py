import pytest

from lbw.lattice import ANY, BOOL, FUN, NIL, NONE, NUM, STR, TAB, THREAD
from lbw.ownership import Lifetime, Ownership, Release, Retain, classify


@pytest.mark.parametrize("types", [NIL, BOOL, NUM, NIL | BOOL | NUM])
def test_scalar_needs_neither_retain_nor_decref(types):
    for lifetime in Lifetime:
        result = classify(types, lifetime)
        assert result == Ownership.SCALAR
        assert result.retain == Retain.NONE
        assert result.release == Release.CLEAR


@pytest.mark.parametrize("types", [STR, FUN, STR | FUN])
def test_immortal_references_need_neither_retain_nor_decref(types):
    result = classify(types, Lifetime.IMMORTAL)
    assert result == Ownership.IMMORTAL_REFERENCE
    assert result.retain == Retain.NONE
    assert result.release == Release.CLEAR


@pytest.mark.parametrize("types", [STR, FUN, TAB, THREAD, STR | TAB | FUN | THREAD])
def test_definite_reference_can_skip_tag_checks(types):
    result = classify(types, Lifetime.MAY_BE_COUNTED)
    assert result == Ownership.COUNTED_REFERENCE
    assert result.retain == Retain.REFERENCE
    assert result.release == Release.REFERENCE


@pytest.mark.parametrize("types", [NONE, ANY, NIL | TAB, NUM | STR])
def test_unknown_or_mixed_values_require_checked_counting(types):
    result = classify(types, Lifetime.MAY_BE_COUNTED)
    assert result == Ownership.MAYBE_COUNTED
    assert result.retain == Retain.CHECKED
    assert result.release == Release.CHECKED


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
