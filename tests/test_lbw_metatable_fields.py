"""The metatable fields pico-8 0.2.7 reads besides the metamethods: a metatable's __metatable is what getmetatable
gives for its tables, and keeps setmetatable from replacing it, whatever value that is but nil; __gc is never run."""
import pytest

from conftest import EVALUATOR
from lbw.c import KindChecks
from lbw.compile import compile_source
from test_lbw_ownership import function_body

MODES = pytest.mark.parametrize("kind_checks", [KindChecks.CHECKED, KindChecks.TRUSTED], ids=["checked", "trusted"])

# each probe's lines are what pico8 -x printed for the same code
GETMETATABLE = {
    "a string": ('local mt={__metatable="locked"} local t=setmetatable({},mt) '
                 'printh(tostr(getmetatable(t)).." "..tostr(rawequal(getmetatable(t),mt)))', ["locked false"]),
    "false": ('local t=setmetatable({},{__metatable=false}) '
              'printh(tostr(getmetatable(t)).." "..type(getmetatable(t)))', ["false boolean"]),
    "a number": ('local t=setmetatable({},{__metatable=42}) printh(getmetatable(t)+1)', ["43"]),
    "another table": ('local inner={} local mt={__metatable=inner} local t=setmetatable({},mt) '
                      'printh(tostr(rawequal(getmetatable(t),inner)).." "..tostr(rawequal(getmetatable(t),mt)))',
                      ["true false"]),
    # getmetatable reads the field raw: a metatable inheriting one through its own __index isn't protected
    "inherited": ('local mt=setmetatable({},{__index={__metatable="base"}}) local t=setmetatable({},mt) '
                  'printh(tostr(rawequal(getmetatable(t),mt)))', ["true"]),
    "set after setmetatable": ('local mt={} local t=setmetatable({},mt) mt.__metatable="late" '
                               'printh(getmetatable(t))', ["late"]),
    "on the metatable's metatable": ('local mt=setmetatable({},{__metatable="mm"}) local t=setmetatable({},mt) '
                                     'printh(tostr(rawequal(getmetatable(t),mt)).." "..getmetatable(mt))',
                                     ["true mm"]),
    "taken away again": ('local mt={__metatable="locked"} local t=setmetatable({},mt) mt.__metatable=nil '
                         'printh(tostr(rawequal(getmetatable(t),mt)))', ["true"]),
    # value-flow can't fold the comparison as the metatable it set
    "compared with the metatable": ('local mt={__metatable="locked"} local t=setmetatable({},mt) '
                                    'if getmetatable(t)==mt then printh("same") else printh("other") end '
                                    'if getmetatable(t)=="locked" then printh("locked") end', ["other", "locked"]),
}


@MODES
@pytest.mark.parametrize("probe", GETMETATABLE)
def test_getmetatable_gives_a_metatables_metatable_field(tmp_path, run_cart, kind_checks, probe):
    body, expected = GETMETATABLE[probe]
    run = run_cart(f"function main() {body} return 0 end", tmp_path, kind_checks=kind_checks)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == expected


def test_a_branch_on_getmetatable_lets_through_a_table_whose_metatable_shows_its_field(tmp_path, run_cart):
    source = '''
    mt={__metatable="locked"}
    function name(x)
        if getmetatable(x)=="locked" then return x.name end
        return "none"
    end
    function main()
        printh(name(setmetatable({name="t"},mt)))
        printh(name({name="u"}))
        return 0
    end
    '''
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ["t", "none"]


@MODES
@pytest.mark.parametrize("protection", ['"late"', "false", "{}"])
@pytest.mark.parametrize("replacement", ["nil", "{}", "mt"])
def test_setmetatable_refuses_to_replace_a_protected_metatable(tmp_path, run_cart, kind_checks, protection,
                                                                 replacement):
    source = f'''
    function main()
        local mt={{}}
        local t=setmetatable({{}},mt)
        mt.__metatable={protection}
        local ok,message=coresume(cocreate(function() setmetatable(t,{replacement}) end))
        printh(tostr(ok).." "..message)
        printh(tostr(getmetatable(t)==mt.__metatable))
        return 0
    end
    '''
    run = run_cart(source, tmp_path, kind_checks=kind_checks)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ["false cannot change a protected metatable", "true"]


def test_a_metatable_is_protected_only_once_it_holds_the_field(tmp_path, run_cart):
    source = '''
    function main()
        local mt={}
        local t=setmetatable({},mt)
        setmetatable(t,mt)
        local locked={__metatable="locked"}
        setmetatable(t,locked)
        printh(getmetatable(t))
        return 0
    end
    '''
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ["locked"]


@MODES
def test_gc_is_never_run(tmp_path, run_cart, kind_checks):
    # pico8 -x ran none of 300000 tables' __gc over 150 frames, at stop() or when the cart ended, set before
    # setmetatable or after
    source = '''
    n=0
    early={__gc=function(o) n+=1 printh("gc") end}
    late={}
    function main()
        for i=1,2000 do setmetatable({i},early) end
        local kept=setmetatable({1},late)
        late.__gc=function(o) n+=1 printh("late gc") end
        kept=nil
        for i=1,2000 do setmetatable({i},late) end
        printh(n)
        return 0
    end
    '''
    run = run_cart(source, tmp_path, kind_checks=kind_checks)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ["0"]


@pytest.mark.parametrize("protection,shown,symbol,expected", [
    ("", "tvec", "rt_raw_getmetatable", ["dot", "scaled", "class"]),
    ('tvec.__metatable="vec"', '"vec"', "rt_std_getmetatable", ["dot", "scaled", "vec"]),
])
def test_getmetatable_reads_the_metatable_itself_where_no_metatable_can_hold_metatable(
        tmp_path, run_cart, protection, shown, symbol, expected):
    source = f'''
    tvec={{}}
    {protection}
    function is_vec(a) return getmetatable(a)=={shown} end
    function main()
        local v=setmetatable({{}},tvec)
        printh(is_vec(v) and "dot" or "scaled")
        printh(is_vec({{}}) and "dot" or "scaled")
        printh(type(getmetatable(v))=="table" and "class" or getmetatable(v))
        return 0
    end
    '''
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    assert symbol in function_body(generated, "is_vec"), generated
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == expected
