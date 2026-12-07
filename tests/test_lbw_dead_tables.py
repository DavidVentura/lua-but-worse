"""A table built in a function that nothing observes is not built: its constructor, the stores into it and its
setmetatable go, and so do the locals only it was in."""
import re

import pytest

from conftest import EVALUATOR
from lbw.compile import compile_source
from test_lbw_ownership import function_body

VECTORS = '''
tvec={__index={len=function(s) return s[1]+s[2] end}}
function sum(x,y)
    local r
    do
        local v={x or 0,y or 0}
        setmetatable(v,tvec)
        r=v
    end
    return r[1]+r[2]
end
function main()
    printh(sum(1,2))
    return 0
end
'''


def test_a_table_whose_reads_all_went_to_its_stores_is_not_built_nor_given_its_metatable(tmp_path, run_cart):
    body = function_body(compile_source(EVALUATOR, VECTORS, test_hooks=True), "sum")
    assert "rt_array" not in body and "rt_meta_put" not in body and "rt_setmetatable" not in body, body
    run = run_cart(VECTORS, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ["3"]


@pytest.mark.parametrize("ending,call,output", [
    # stored where other code can find it
    ("kept=r return r[1]+r[2]", "printh(sum(1,2))", ["3"]),
    # passed to a call, here a method's
    ("return r:len()", "printh(sum(1,2))", ["3"]),
    ("return r", "printh(sum(1,2)[2])", ["2"]),
    # stored in another table that is itself observed
    ("local box={r} return #box", "printh(sum(1,2))", ["1"]),
])
def test_a_table_that_escapes_is_built(ending, call, output, tmp_path, run_cart):
    source = VECTORS.replace("return r[1]+r[2]", ending).replace("printh(sum(1,2))", call)
    body = function_body(compile_source(EVALUATOR, source, test_hooks=True), "sum")
    assert "rt_array" in body and "rt_meta_put" in body, body
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == output


def test_a_store_that_may_run_newindex_keeps_its_table(tmp_path, run_cart):
    source = '''
    logged={__newindex=function(t,k,v) printh("set "..k) rawset(t,k,v) end}
    function f(n)
        local t=setmetatable({},logged)
        t.x=n
        return n
    end
    function main()
        printh(f(4))
        return 0
    end
    '''
    body = function_body(compile_source(EVALUATOR, source, test_hooks=True), "f")
    assert "rt_meta_put" in body or "rt_setmetatable" in body, body
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ["set x", "4"]


GC = '''
logged={__gc=function(o) printh("gc") end,__index={len=function(s) return s[1]+s[2] end}}
function sum(x,y)
    local v=setmetatable({x,y},logged)
    return v[1]+v[2]
end
function main()
    for i=1,3 do printh(sum(i,2)) end
    return 0
end
'''


def test_a_table_whose_metatable_has_gc_is_not_built_as_pico8_never_runs_it(tmp_path, run_cart):
    body = function_body(compile_source(EVALUATOR, GC, test_hooks=True), "sum")
    assert "rt_array" not in body and "rt_meta_put" not in body and "rt_setmetatable" not in body, body
    run = run_cart(GC, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ["3", "4", "5"]


def test_a_table_given_a_protected_metatable_first_is_not_built(tmp_path, run_cart):
    source = GC.replace("__gc=function(o) printh(\"gc\") end", "__metatable=\"locked\"")
    body = function_body(compile_source(EVALUATOR, source, test_hooks=True), "sum")
    assert "rt_array" not in body and "rt_meta_put" not in body and "rt_setmetatable" not in body, body
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ["3", "4", "5"]


def test_a_table_whose_metatable_is_replaced_once_protected_is_built_and_refuses(tmp_path, run_cart):
    source = '''
    locked={__metatable="locked",__index={len=function(s) return s[1]+s[2] end}}
    function sum(x,y)
        local v=setmetatable({x,y},locked)
        setmetatable(v,{})
        return v[1]+v[2]
    end
    function main()
        local ok,message=coresume(cocreate(sum),1,2)
        printh(tostr(ok).." "..message)
        return 0
    end
    '''
    # sum runs in a coroutine, so its frame's release comes first
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    body = re.search(r"\nstatic void f\d+_sum\(rt_closure\*[^;{]*\) \{\n.*?\n\}\n", generated, re.S).group(0)
    assert "rt_setmetatable(" in body, body
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ["false cannot change a protected metatable"]
