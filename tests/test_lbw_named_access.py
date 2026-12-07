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


@MODES
def test_reads_and_writes_through_rows_of_mixed_kinds(tmp_path, run_cart, kind_checks):
    source = '''
    function a(i) return {x=i,name="a",k1=1,k2=2,k3=3,k4=4,k5=5} end
    function b(i) return {x=tostr(i),flag=true,j1=1,j2=2,j3=3,j4=4,j5=5} end
    function main()
        local objs={a(1),b(2),a(3)}
        for o in all(objs) do o.x=o.x..o.x printh(o.x.." "..tostr(o.name).." "..tostr(o.flag)) end
        return 0
    end
    '''
    main = function_body(compile_source(EVALUATOR, source, test_hooks=True), "main")
    assert "ROW" in main and "rt_get(" not in main and "rt_setindex(" not in main
    check(source, tmp_path, run_cart, kind_checks, ['11 a [nil]', '22 [nil] true', '33 a [nil]'])


@MODES
def test_a_key_no_layout_has_reads_nil_unless_a_write_or_metatable_can_give_it(tmp_path, run_cart, kind_checks):
    source = '''
    function a() return {x=1} end
    function b() return {y=2} end
    function main()
        local closed, open = {a(),b()}, {a(),b()}
        local k=sub("zz",1,1)
        open[2][k]=5
        for o in all(closed) do printh(tostr(o.z)) end
        for o in all(open) do printh(tostr(o.z)) end
        return 0
    end
    '''
    main = function_body(compile_source(EVALUATOR, source, test_hooks=True), "main")
    assert "rt_get(" not in main
    check(source, tmp_path, run_cart, kind_checks, ['[nil]', '[nil]', '[nil]', '5'])


@MODES
def test_absent_keys_and_nil_slots_follow_index_tables(tmp_path, run_cart, kind_checks):
    source = '''
    base={speed=3}
    base.__index=base
    function base:go() return self.speed*2 end
    kid={speed=nil,name="k"}
    kid.__index=kid
    setmetatable(kid,base)
    function new(s) return setmetatable({s=s},kid) end
    function main()
        local o=new(1)
        printh(o:go().." "..o.speed.." "..o.name.." "..tostr(o.none))
        kid.speed=5
        printh(o:go().." "..o.speed)
        base.go=function(self) return -self.s end
        printh(o:go())
        local bare={s=7}
        printh(tostr(bare.speed))
        return 0
    end
    '''
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    main = function_body(generated, "main")
    # o:go() reaches base.go or what replaces it, told apart by the closure the method read gives; o has kid as its
    # metatable from the start, and kid base, so its reads go through each to the class that holds the key
    assert re.search(r"CHAIN\d+\(", main) and not re.search(r"rt_(or_)?inherit\(", main)
    assert "rt_call_method(" not in main and "rt_method_call(" not in main
    assert re.search(r"idx == CL_f\d+_(base_go|anon)\)", main)
    check(source, tmp_path, run_cart, kind_checks, ['6 3 k [nil]', '10 5', '-1', '[nil]'])


@MODES
def test_a_method_replacing_itself_while_it_runs_keeps_running(tmp_path, run_cart, kind_checks):
    source = '''
    function make()
        local o={n=0}
        o.step=function(self) self.step=function() return -1 end local s="x" for i=1,3 do s=s..i end return s..self.n end
        return o
    end
    function main()
        local o=make()
        printh(o:step())
        printh(o:step())
        return 0
    end
    '''
    check(source, tmp_path, run_cart, kind_checks, ['x1230', '-1'])


@MODES
def test_environment_tables_read_the_globals_through_their_metatable(tmp_path, run_cart, kind_checks):
    source = '''
    g_count=10
    env_mt={__index=_ENV}
    function make(x) return setmetatable({x=x},env_mt) end
    function main()
        local o=make(2)
        local _ENV=o
        x+=g_count
        printh(x.." "..abs(-3).." "..tostr(missing))
        return 0
    end
    '''
    main = function_body(compile_source(EVALUATOR, source, test_hooks=True), "main")
    # o has env_mt from the start, whose __index is the global table, so what o lacks is the global's slot
    assert re.search(r"G\[\d+\]", main) and not re.search(r"rt_(or_)?inherit\(", main)
    check(source, tmp_path, run_cart, kind_checks, ['12 3 [nil]'])


@MODES
def test_typed_elements_read_and_write_and_grow(tmp_path, run_cart, kind_checks):
    source = '''
    function main()
        local nums, names, flags, vals = {1,2,3}, {"a","b"}, {true,false}, {{1},{2}}
        local n=flr(rnd(1))+1
        nums[n]=9 nums[n+3]=4 nums[n+1]=nums[n]+nums[n+3]
        names[n]="z" names[n+2]="c"
        flags[n+1]=true
        vals[n]=vals[n+1]
        printh(nums[1].." "..nums[2].." "..nums[4].." "..#nums.." "..names[1]..names[3].." "..tostr(flags[2]).." "..vals[1][1].." "..tostr(nums[n+9]))
        return 0
    end
    '''
    check(source, tmp_path, run_cart, kind_checks, ['9 13 4 4 zc true 2 [nil]'])


def test_a_release_build_reads_slots_inline_without_rechecking_the_layout():
    source = '''
    function make(i) return {x=i,y=i*2} end
    function main()
        local p=make(flr(rnd(2)))
        printh(p.x+p.y)
        return 0
    end
    '''
    trusted = function_body(compile_source(EVALUATOR, source, test_hooks=True), "main")
    checked = function_body(compile_source(EVALUATOR, source, test_hooks=True, kind_checks=KindChecks.CHECKED), "main")
    assert trusted.count("rt_number_at(") == 2 and "rt_checked_values(" not in trusted
    assert checked.count("rt_checked_values(") == 2


@MODES
def test_arrays_read_their_methods_from_their_class(tmp_path, run_cart, kind_checks):
    source = '''
    tvec={__index={len2=function(s) return s[1]*s[1]+s[2]*s[2] end}}
    function vec(x,y) return setmetatable({x,y},tvec) end
    function main()
        local v=vec(3,4)
        printh(v:len2().." "..tostr(v.none))
        return 0
    end
    '''
    main = function_body(compile_source(EVALUATOR, source, test_hooks=True), "main")
    assert "rt_method_call(" not in main and "rt_get(" not in main
    check(source, tmp_path, run_cart, kind_checks, ['25 [nil]'])


@MODES
def test_a_read_of_one_layout_finds_tables_built_in_the_frame_and_on_the_heap(tmp_path, run_cart, kind_checks):
    source = '''
    function pick(i)
        local t
        if i>1 then t=far(i) else t={a=-i,b=0} end
        return t.a+t.b
    end
    function far(i) last={a=i,b=i*2} return last end
    function pack(i)
        local t
        if i>1 then t={a=-i,b=0} else t=farther(i) end
        return t.a+t.b
    end
    function farther(i) last={a=i,b=i*2} return last end
    function main()
        local n=flr(rnd(1))
        printh(pick(n+1).." "..pick(n+3).." "..pack(n+1).." "..pack(n+3))
        return 0
    end
    '''
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    for name in ("pick", "pack"):
        assert "rt_heap_values(" not in function_body(generated, name)
    check(source, tmp_path, run_cart, kind_checks, ['-1 9 3 -3'])


@MODES
def test_a_row_reads_tables_of_no_layout_as_lacking_the_key(tmp_path, run_cart, kind_checks):
    source = '''
    function node(i) return {n=i,f={}} end
    function leaf(i) local t={} add(t,i) return t end
    function main()
        local k=flr(rnd(1))
        local all_={node(1),leaf(2),{m=3,n=4}}
        for o in all(all_) do
            o.n=(o.n or 0)+k
            printh(tostr(o.n).." "..tostr(o.f).." "..tostr(o.m))
        end
        local local_={}
        local here=k==0 and {} or {n=1}
        printh(tostr(here.n))
        return 0
    end
    '''
    main = function_body(compile_source(EVALUATOR, source, test_hooks=True), "main")
    assert re.search(r"ROW\d+\[rt_", main) and "rt_get(" not in main and "rt_setindex(" not in main
    run = run_cart(source, tmp_path, kind_checks=kind_checks)
    assert run.returncode == 0, run.stdout + run.stderr
    lines = run.stdout.splitlines()
    assert lines[0].startswith("1 [table") and lines[1:] == ['0 [nil] [nil]', '4 [nil] 3', '[nil]']


@MODES
def test_reads_walk_index_tables_past_any_depth(tmp_path, run_cart, kind_checks):
    source = '''
    function class(parent)
        local c={}
        -- classes are listed before they answer __index, which the runtime's walk then finds wherever it is
        add(classes,c)
        c.__index=c
        if parent then setmetatable(c,parent) end
        return c
    end
    classes={}
    function main()
        local c1=class()
        function c1:name() return "c1 "..self.v end
        c1.deep=1
        local c2=class(c1) local c3=class(c2) local c4=class(c3) local c5=class(c4) local c6=class(c5)
        c3.mid=3
        local o=setmetatable({v=7},c6)
        printh(o:name().." "..o.deep.." "..o.mid.." "..tostr(o.none))
        c5.deep=5
        printh(o.deep)
        return 0
    end
    '''
    main = function_body(compile_source(EVALUATOR, source, test_hooks=True), "main")
    assert re.search(r"rt_(or_)?inherit\(.*, &INHERIT\d+\)", main)
    check(source, tmp_path, run_cart, kind_checks, ['c1 7 1 3 [nil]', '5'])
