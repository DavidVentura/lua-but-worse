import re

import pytest

from lbw.compile import compile_source
from test_lbw_cases import ROOT
from conftest import EVALUATOR

CONSOLE = (ROOT.parent / 'src' / 'console_api.h', 'CONSOLE_API', 'p8_', 'CONSOLE_DIRECT_API')


def test_console_calls_use_raw_defaults_and_boolean_results():
    generated = compile_source(EVALUATOR, '''
    function main()
        sfx(3)
        spr(1, 2, 3)
        pal(1, 2)
        pal()
        if btn(0) then sfx(-1) end
        if btnp(1) then pal() end
        return btn(), btnp()
    end
    ''', [CONSOLE], test_hooks=True)
    for symbol in ('p8_sfx_raw', 'p8_spr_raw', 'p8_pal_raw', 'p8_pal_reset',
                   'p8_btn_raw', 'p8_btnp_raw', 'p8_btn_mask', 'p8_btnp_mask'):
        assert symbol + '(' in generated
    assert re.search(r'bool \w+ = p8_btn_raw\(', generated)
    assert 'RT_INT(-1)' in generated
    # spr tells the width it takes by default from one the call passes by how many it passes
    assert re.search(r'p8_spr_raw\((\w+, ){5}3\);', generated)
    assert 'rt_value q[' not in generated


def test_mixed_arguments_keep_ordinary_entries_and_expansion():
    generated = compile_source(EVALUATOR, '''
    function unknown(...) if rnd(2)>1 then return ... end end
    function mixed(x)
        sfx(x)
        spr(1,2,3,1,1,false,true)
        pal(x)
        local b = btn(x)
        local p = btnp(unknown(1))
        return b,p
    end
    kept = mixed
    function main() kept(1) kept("a") end
    ''', [CONSOLE], test_hooks=True)
    for symbol in ('p8_sfx_args','p8_spr_values','p8_pal','p8_btn_value','p8_btnp_args'):
        assert symbol + '(' in generated
    assert 'p8_spr_raw(' not in generated


def test_void_console_result_counts_propagate():
    generated = compile_source(EVALUATOR, '''
    function sound(n) return music(n) end
    function sprite(n) return spr(n) end
    function clear(n) return cls(n) end
    function main() sound(1) sprite(1) clear(1) end
    ''', [CONSOLE], test_hooks=True)
    for name in ('sound','sprite','clear'):
        assert re.search(r'static void f\d+_' + name + r'_direct\(', generated)


def test_all_loop_has_no_iterator_closure_or_dynamic_step():
    generated = compile_source(EVALUATOR, '''
    function main()
        local n = 0
        for a,b in all({1,2,3}) do n += a end
        return n
    end
    ''', test_hooks=True)
    assert 'rt_all_check(' in generated
    assert 'rt_all_next' in generated
    assert 'rt_std_all(' not in generated
    assert 'rt_call(' not in generated.split('static void run_main',1)[0]


def test_all_iteration_mutation_nil_and_extra_variables(tmp_path, run_cart):
    run = run_cart('''
    via = all
    function main()
        local t = {1,2,3,4}
        local n = 0
        for a,b,c in all(t) do
            __internal_debug_assert_eq(b,nil)
            __internal_debug_assert_eq(c,nil)
            n += a
            del(t,a)
            b = 99
        end
        __internal_debug_assert_eq(n,10)
        __internal_debug_assert_eq(#t,0)
        for repeat_n=1,3 do
            n = 0
            for a in all({false,2,3}) do
                if a then n += a else n += 1 end
                a = "changed"
            end
            __internal_debug_assert_eq(n,6)
        end
        for a in all(nil) do __internal_debug_assert_eq(true,false) end
        n = 0
        for a in via({2,3}) do n += a end
        __internal_debug_assert_eq(n,5)
        printh("ok")
        return 0
    end
    ''', tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['ok']


def test_all_ownership_break_return_closures_and_expanded_arguments(tmp_path, run_cart):
    run = run_cart('''
    g = {{value=7},{value=8}}
    function unknown(...) return ... end
    function stop(t) for a in all(t) do return a end return nil end
    function main()
        local held
        for a in all(unknown(g,99)) do
            g = nil
            held = a
            break
        end
        __internal_debug_assert_eq(held.value,7)
        __internal_debug_assert_eq(stop({held}),held)
        local callbacks = {}
        for a in all({1,2,3}) do
            local v = a
            add(callbacks,function() return v end)
        end
        __internal_debug_assert_eq(callbacks[1](),1)
        __internal_debug_assert_eq(callbacks[2](),2)
        __internal_debug_assert_eq(callbacks[3](),3)
        callbacks = {}
        for a in all({1,2,3}) do
            a += 10
            add(callbacks,function() return a end)
        end
        __internal_debug_assert_eq(callbacks[1](),11)
        __internal_debug_assert_eq(callbacks[2](),12)
        __internal_debug_assert_eq(callbacks[3](),13)
        local total = 0
        for a in all({1,2}) do
            for b in all({3,4}) do total += a*b end
        end
        __internal_debug_assert_eq(total,21)
        printh("ok")
        return 0
    end
    ''', tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['ok']


def test_all_equality_callbacks_keep_collection_alive(tmp_path, run_cart):
    run = run_cart('''
    list = nil
    other = nil
    calls = 0
    meta = {__eq=function(a,b) calls += 1 list = nil return false end}
    function main()
        local first = setmetatable({value=1},meta)
        local second = setmetatable({value=2},meta)
        list = {first,second}
        other = list
        local total = 0
        for v in all(list) do
            total += v.value
            if v.value == 1 then other[1] = second other = nil end
            if total > 4 then break end
        end
        __internal_debug_assert_eq(total,5)
        __internal_debug_assert_eq(calls,1)
        printh("ok")
        return 0
    end
    ''', tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['ok']


def test_an_all_loop_over_a_table_that_stays_empty_compiles_without_its_body(tmp_path, run_cart):
    run = run_cart('''
    pending={}
    function main()
        for p in all(pending) do printh(p.name) end
        printh("done")
        return 0
    end
    ''', tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['done']


def test_all_loop_survives_coroutine_suspension(tmp_path, run_cart):
    run = run_cart('''
    function worker()
        for a in all({2,3,4}) do yield(a) end
    end
    function main()
        local co = cocreate(worker)
        local ok,v = coresume(co)
        __internal_debug_assert_eq(ok,true)
        __internal_debug_assert_eq(v,2)
        ok,v = coresume(co)
        __internal_debug_assert_eq(v,3)
        ok,v = coresume(co)
        __internal_debug_assert_eq(v,4)
        ok,v = coresume(co)
        __internal_debug_assert_eq(costatus(co),"dead")
        printh("ok")
        return 0
    end
    ''', tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['ok']


def test_all_equality_callback_can_reallocate_array(tmp_path, run_cart):
    run = run_cart('''
    function main()
        local list
        local replacement={value=9}
        local calls=0
        local meta={__eq=function(a,b)
            calls+=1
            list[1]=replacement
            for i=2,80 do list[i]=i end
            return false
        end}
        local first=setmetatable({value=1},meta)
        local second=setmetatable({value=2},meta)
        list={first,second}
        local n=0
        for value in all(list) do
            n+=1
            if n==1 then list[1]=second else
                __internal_debug_assert_eq(value,replacement)
                break
            end
        end
        __internal_debug_assert_eq(calls,1)
        list={first,second}
        local step=all(list)
        __internal_debug_assert_eq(step(),first)
        list[1]=second
        __internal_debug_assert_eq(step(),replacement)
        __internal_debug_assert_eq(step(),2)
        __internal_debug_assert_eq(calls,2)
        return 0
    end
    ''', tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr


@pytest.mark.parametrize('prefix,call', [('', 'all(false)'), ('each=all','each(false)')])
def test_all_invalid_arguments_fail(tmp_path,prefix,call, run_cart):
    run = run_cart(prefix + ' function main() for v in ' + call + ' do end end',tmp_path)
    assert run.returncode != 0
    assert "to 'all' (table expected, got boolean)" in run.stdout


def test_shadowed_all_keeps_generic_iteration(tmp_path, run_cart):
    run = run_cart('''
    function all(t) local n=0 return function() n+=1 if n < 3 then return n*2 end end end
    function main()
        local total=0
        for a in all({}) do total += a end
        __internal_debug_assert_eq(total,6)
        printh("ok")
        return 0
    end
    ''',tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['ok']
