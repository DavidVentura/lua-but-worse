from functools import partial
import re

import pytest

from lbw.cartfold import Folding
from lbw.codegen import CartGen
from lbw.compile import builtins_from, compile_source
from lbw.parser import parse
from lbw.resolve import resolve
from conftest import EVALUATOR

# these look at calls of the cart's own functions, which on constants would be worked out at compile time instead
compile_source = partial(compile_source, folding=Folding.BUILTINS)


@pytest.mark.parametrize('initial,expected', [
    ('1,2', ['2', '1']),
    ('true,false', ['false', 'true']),
    ('nil,false', ['false', '[nil]']),
    ('1,false', ['false', '1']),
])
def test_parallel_scalar_assignment_preserves_rhs_values(tmp_path, initial, expected, run_cart):
    run = run_cart('''
    function main()
        local a,b=''' + initial + '''
        a,b=b,a
        printh(a)
        printh(b)
        return 0
    end
    ''', tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == expected


def test_parallel_assignment_preserves_index_before_overwriting_its_binding(tmp_path, run_cart):
    run = run_cart('''
    function main()
        local i=1
        local t={}
        i,t[i]=2,3
        printh(i)
        printh(t[1])
        printh(t[2])
        return 0
    end
    ''', tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['2', '3', '[nil]']


def test_parallel_assignment_preserves_scalar_forwarded_by_add(tmp_path, run_cart):
    run = run_cart('''
    function main()
        local a,b=1,2
        local values={}
        a,b=b,add(values,a)
        printh(a)
        printh(b)
        printh(values[1])
        return 0
    end
    ''', tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['2', '1', '1']


def test_parallel_numeric_parameter_assignment_preserves_three_way_cycle(tmp_path, run_cart):
    run = run_cart('''
    function rotate(a,b,c)
        a,b,c=b,c,a
        return a,b,c
    end
    function main()
        local a,b,c=rotate(1,2,3)
        printh(a)
        printh(b)
        printh(c)
        return 0
    end
    ''', tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['2', '3', '1']


def test_parallel_assignment_survives_coroutine_suspensions(tmp_path, run_cart):
    run = run_cart('''
    function worker()
        local a,b=1,2
        a,b=b,a
        yield(a)
        yield(b)
    end
    function main()
        local co=cocreate(worker)
        local ok,value=coresume(co)
        printh(value)
        ok,value=coresume(co)
        printh(value)
        return 0
    end
    ''', tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['2', '1']


def test_field_expression_is_evaluated_once_before_repeated_uses(tmp_path, run_cart):
    run = run_cart('''
    function main()
        local reads=0
        local t=setmetatable({}, {__index=function()
            reads+=1
            return reads
        end})
        local value=t.x
        printh(value+value)
        printh(reads)
        return 0
    end
    ''', tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['2', '1']


def test_forwarded_scalar_keeps_coroutine_storage_until_constructor_finishes(tmp_path, run_cart):
    run = run_cart('''
    function worker(flag)
        local values={}
        local t={x=add(values,flr(7)+1),y=flag and yield(2) or 0}
        yield(t.x)
    end
    function main()
        local co=cocreate(worker)
        local ok,value=coresume(co,true)
        printh(value)
        ok,value=coresume(co,9)
        printh(value)
        return 0
    end
    ''', tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['2', '8']


def test_scalar_call_and_operator_results_do_not_use_owned_slots():
    generated = compile_source(EVALUATOR, """
    function scalar(x) local y = abs(x) return y end
    kept = scalar
    function main()
        local a = scalar(rnd(3))
        local b = band(a, 3)
        local c = #{}
        return a, b, c
    end
    """, test_hooks=True)
    assert re.search(r"int32_t \w+ = fix32_abs\(", generated)
    assert re.search(r"int32_t \w+ = f\d+_scalar_num\(", generated)
    assert "fix32_band(" in generated
    # a scalar result is a plain C local, not an owned slot
    assert re.search(r"rt_len\(&L\d+_v,", generated)


def test_reference_and_multiple_results_still_use_owned_slots():
    generated = compile_source(EVALUATOR, """
    function object() return {} end
    function pair() return 1, {} end
    function main()
        local a = object()
        local b, c = pair()
        return a, b, c
    end
    """, test_hooks=True)
    assert re.search(r"r\[\d+\] = f\d+_object_value\(", generated)
    assert re.search(r"f\d+_pair\(NULL, &r\[\d+\], 2,", generated)


def test_scalar_result_storage_is_reused_between_statements():
    generated = compile_source(EVALUATOR, """
    function sample(x)
        local a = #x
        local b = #x
        local c = #x
        return a + b + c
    end
    kept = sample
    function main(t) return sample(t) end
    """, test_hooks=True)
    # each scalar result is a plain C local the C compiler can keep in a register, never an owned slot
    assert len(re.findall(r"rt_len\(&L\d+_v,", generated)) == 3
    assert not re.search(r"rt_len\(&r\[", generated)
    assert "rt_release(&L" not in generated


def test_a_string_built_from_chr_codes_appends_bytes_and_makes_one_string_when_read():
    c = compile_source(EVALUATOR, '''
    local at=0
    function read() at+=1 return at end
    function readstr(n)
        local s=""
        for i=1,n do s..=chr(read()) .. "-" .. i end
        return s
    end
    function _init() printh(readstr(3)) end
    ''')
    body = c[c.index('// readstr'):]
    body = body[:body.index('\n}\n')]
    assert 'rt_builder_byte(' in body
    assert body.count('rt_builder_append(') == 2
    assert 'rt_bi_chr' not in body and 'rt_concat' not in body
    assert body.count('rt_builder_string(') == 1


def test_truthiness_tests_only_what_the_value_can_be(tmp_path, run_cart):
    source = '''
    function pick(i)
        local b = i > 1
        local maybe_b = nil if i > 2 then maybe_b = i > 3 end
        local maybe_t = nil if i > 2 then maybe_t = {} end
        local false_or_t = false if i > 2 then false_or_t = {} end
        local bool_or_t = i > 4 if i > 2 then bool_or_t = {} end
        local any = nil if i == 1 then any = false elseif i == 2 then any = {} end
        local s = ""
        if maybe_b then s ..= "a" end
        if maybe_t then s ..= "b" end
        if false_or_t then s ..= "c" end
        if bool_or_t then s ..= "d" end
        if any then s ..= "e" end
        if b then s ..= "f" end
        return s
    end
    function main()
        for i = 1, 5 do printh(i..":"..pick(i)) end
        return 0
    end
    '''
    c = compile_source(EVALUATOR, source, test_hooks=True)
    body = c[c.index('// pick'):]
    body = body[:body.index('\n}\n')]
    assert '.b != 0)' in body
    assert '.tag != RT_NIL)' in body
    assert '.tag != RT_BOOL)' in body
    assert '.tag != RT_BOOL || ' in body
    assert body.count('rt_truthy(') == 1
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['1:', '2:ef', '3:bcdf', '4:abcdf', '5:abcdf']


def test_arithmetic_on_a_value_that_cant_be_a_string_fails_without_coercing(tmp_path, run_cart):
    source = '''
    function add(i)
        local n = nil
        if i > 1 then n = i end
        return n + 1
    end
    function main()
        printh(add(2))
        printh(add(1))
        return 0
    end
    '''
    c = compile_source(EVALUATOR, source, test_hooks=True)
    body = c[c.index('// add'):]
    body = body[:body.index('\n}\n')]
    assert 'rt_arith_num(' in body and 'rt_tonumber_arith(' not in body
    run = run_cart(source, tmp_path)
    assert run.returncode != 0
    assert run.stdout.splitlines() == ['3', 'runtime error: attempt to perform arithmetic on a nil value']
