import re

import pytest

from lbw.c import KindChecks
from lbw.compile import compile_source
from conftest import EVALUATOR

MODES = pytest.mark.parametrize("kind_checks", [KindChecks.CHECKED, KindChecks.TRUSTED], ids=["checked", "trusted"])


def function_body(generated: str, name: str) -> str:
    match = re.search(rf"\nstatic \w+ f\d+_{name}\w*\([^;{{]*\) {{\n.*?\n}}\n", generated, re.S)
    assert match, name
    return match.group(0)


def check(source, tmp_path, run_cart, kind_checks, expected):
    run = run_cart(source, tmp_path, kind_checks=kind_checks)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == expected


GENERIC_CALLS = ("rt_call(", "rt_call_method(", "rt_method_call(")


@MODES
def test_a_function_in_a_field_is_called_through_its_native_entry(tmp_path, run_cart, kind_checks):
    source = '''
    function make(x)
        local o={x=x}
        o.move=function(dx) o.x+=dx return o.x end
        o.scale=function(self,k) return self.x*k end
        return o
    end
    function main()
        local o=make(1)
        printh(o.move(2))
        printh(o.scale(o,10))
        printh(o:scale(3))
        return 0
    end
    '''
    main = function_body(compile_source(EVALUATOR, source, test_hooks=True), "main")
    assert not any(call in main for call in GENERIC_CALLS)
    assert re.search(r"f\d+_anon_num\(rt_closure_get\(", main)
    check(source, tmp_path, run_cart, kind_checks, ['3', '30', '9'])


@MODES
def test_several_functions_a_field_can_hold_are_told_apart_by_their_closure(tmp_path, run_cart, kind_checks):
    source = '''
    kinds={
        {update=function(o) o.n+=1 end},
        {update=function(o) o.n-=1 end},
        {update=function(o) o.n*=o.k end},
    }
    function make(k, n) local c=0 return {kind=kinds[k],n=n,k=k,bump=function() c+=1 return c end} end
    function main()
        local objs={make(1,1),make(2,1),make(3,2)}
        for o in all(objs) do o.kind.update(o) o.bump() end
        for o in all(objs) do printh(o.n.." "..o.bump()) end
        return 0
    end
    '''
    main = function_body(compile_source(EVALUATOR, source, test_hooks=True), "main")
    assert main.count("idx == CL_") == 2 and not any(call in main for call in GENERIC_CALLS)
    check(source, tmp_path, run_cart, kind_checks, ['2 2', '0 2', '6 2'])


@MODES
def test_a_value_that_can_be_nil_takes_the_dynamic_call_for_it(tmp_path, run_cart, kind_checks):
    source = '''
    handlers={hit=function(o) return o.hp-1 end}
    function main()
        local o={hp=3}
        for name in all({"hit","miss"}) do
            local h=handlers[name]
            if name=="hit" then printh(h(o)) else printh(tostr(h)) end
        end
        return 0
    end
    '''
    main = function_body(compile_source(EVALUATOR, source, test_hooks=True), "main")
    # what isn't the one function is nil, which the dynamic call errors for, given nothing to pass
    assert re.search(r"idx == CL_f\d+_anon\) \{", main) and "else rt_call(NULL, 0, " in main
    check(source, tmp_path, run_cart, kind_checks, ['2', '[nil]'])


@MODES
def test_a_builtin_held_in_a_value_is_called_through_its_entry(tmp_path, run_cart, kind_checks):
    source = '''
    ops={abs,flr}
    function main()
        local f=ops[1]
        printh(f(-3))
        for g in all(ops) do printh(g(-2.5)) end
        return 0
    end
    '''
    main = function_body(compile_source(EVALUATOR, source, test_hooks=True), "main")
    assert "rt_call(" not in main
    check(source, tmp_path, run_cart, kind_checks, ['3', '2.5', '-3'])


@MODES
def test_a_builtin_held_in_a_value_is_passed_varargs_of_any_count(tmp_path, run_cart, kind_checks):
    source = '''
    function show(...)
        local p=printh
        p(...)
    end
    function main()
        show("a")
        show("b", "c")
        return 0
    end
    '''
    show = function_body(compile_source(EVALUATOR, source, test_hooks=True), "show")
    assert "rt_call(" not in show
    check(source, tmp_path, run_cart, kind_checks, ['a', 'b'])


@MODES
def test_a_captured_method_replacing_itself_while_it_runs_keeps_its_captures(tmp_path, run_cart, kind_checks):
    source = '''
    function make(tag)
        local o={n=0}
        o.step=function(self)
            self.step=function() return "gone" end
            local s=tag
            for i=1,3 do s=s..i end
            return s..self.n
        end
        return o
    end
    function main()
        local o=make("t")
        printh(o:step())
        printh(o:step())
        return 0
    end
    '''
    main = function_body(compile_source(EVALUATOR, source, test_hooks=True), "main")
    assert "rt_incref(" in main and not any(call in main for call in GENERIC_CALLS)
    check(source, tmp_path, run_cart, kind_checks, ['t1230', 'gone'])


@MODES
def test_a_method_found_along_index_tables_is_called_directly(tmp_path, run_cart, kind_checks):
    source = '''
    vec={}
    vec.__index=vec
    function vec.len2(v) return v[1]*v[1]+v[2]*v[2] end
    function new(x,y) return setmetatable({x,y},vec) end
    function main()
        local v=new(3,4)
        printh(v:len2())
        return 0
    end
    '''
    main = function_body(compile_source(EVALUATOR, source, test_hooks=True), "main")
    assert not any(call in main for call in GENERIC_CALLS) and re.search(r"f\d+_vec_len2_num\(", main)
    check(source, tmp_path, run_cart, kind_checks, ['25'])


@MODES
def test_a_table_a_dispatched_call_builds_takes_the_callers_storage(tmp_path, run_cart, kind_checks):
    source = '''
    vec={}
    vec.__index=vec
    function vec.plus(a,b) return {a[1]+b[1],a[2]+b[2]} end
    function new(x,y) return setmetatable({x,y},vec) end
    function main()
        local v=new(1,2)
        local s=0
        for i=1,3 do local w=v:plus(v) s+=w[1]+w[2] end
        printh(s)
        return 0
    end
    '''
    main = function_body(compile_source(EVALUATOR, source, test_hooks=True), "main")
    assert re.search(r"f\d+_vec_plus_value\(\(rt_table_storage\*\)\(L\d+_frame \+ [^,]+\), ", main)
    check(source, tmp_path, run_cart, kind_checks, ['18'])


@MODES
def test_a_value_that_can_be_a_callable_table_takes_the_dynamic_call_for_it(tmp_path, run_cart, kind_checks):
    source = '''
    doubler=setmetatable({}, {__call=function(self, x) return x*2 end})
    function inc(x) return x+1 end
    function main()
        for f in all({inc, doubler}) do printh(f(5)) end
        return 0
    end
    '''
    main = function_body(compile_source(EVALUATOR, source, test_hooks=True), "main")
    assert re.search(r"idx == CL_f\d+_inc\) \{", main) and re.search(r"rt_call\(&r\[\d+\], 1, ", main)
    check(source, tmp_path, run_cart, kind_checks, ['6', '10'])


@MODES
def test_a_result_nothing_wants_is_released_in_whichever_branch_made_it(tmp_path, run_cart, kind_checks):
    source = '''
    made=0
    kinds={{new=function(self, o) made+=1 return {o} end}, {new=function(self, o) made+=2 return {o, o} end}}
    function main()
        for k in all(kinds) do k:new({}) end
        printh(made)
        return 0
    end
    '''
    main = function_body(compile_source(EVALUATOR, source, test_hooks=True), "main")
    assert main.count("idx == CL_") == 1 and "rt_release(&r[" in main
    check(source, tmp_path, run_cart, kind_checks, ['3'])


# a call the flow finds only ever errors ends its block, and a checked build stops there should a wrong fact let the
# call return, where a trusted build would run on into whatever code follows
def test_the_code_after_a_call_that_can_only_error_stops_a_checked_build():
    source = '''
    function main()
        local f=nil
        f()
        printh(1)
    end
    '''
    checked = function_body(compile_source(EVALUATOR, source, test_hooks=True, kind_checks=KindChecks.CHECKED), "main")
    trusted = function_body(compile_source(EVALUATOR, source, test_hooks=True, kind_checks=KindChecks.TRUSTED), "main")
    assert re.search(r"rt_error\(\"%s: reached code the compiler proved can't be reached\", \"cart\.lua:4 in f\d+_main\"\);"
                     r"\n\s*__builtin_unreachable\(\);", checked)
    assert "rt_error(" not in trusted and "__builtin_unreachable();" in trusted
