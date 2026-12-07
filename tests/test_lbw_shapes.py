import re
from pathlib import Path

import pytest


from lbw.compile import compile_source
from conftest import EVALUATOR


@pytest.mark.parametrize("source", [
    '''
    function make(n) return {x=n,y=n+1,empty=nil} end
    function read(t) return t.x,t.y end
    function write(t,n) t.x=n t.y=n+1 end
    function main()
        local objects={make(1),make(3),{y=6,x=5}}
        local key=sub("!x",2)
        for i=1,3 do
            local t=objects[i]
            local x,y=read(t)
            __internal_debug_assert_eq(t[key],x)
            __internal_debug_assert_eq(y,x+1)
            t[key]=i*10
            __internal_debug_assert_eq(t.x,i*10)
            write(t,i*20)
            __internal_debug_assert_eq(t[key],i*20)
            t[1]=7
            t[3]=9
            t[2]=8
            for j=1,80 do t["extra"..j]=j end
            t.empty=11
            local count=0
            for k,v in pairs(t) do
                count+=1
                if type(k)=="string" and sub(k,1,5)=="extra" then
                    __internal_debug_assert_eq(v,tonum(sub(k,6)))
                end
                t[k]=nil
            end
            __internal_debug_assert_eq(count,86)
            __internal_debug_assert_eq(next(t),nil)
            t[key]=41
            __internal_debug_assert_eq(t.x,41)
            __internal_debug_assert_eq(t.y,nil)
        end
        return 0
    end
    ''',
    '''
    function make() return {x=1,y=nil} end
    function getx(t) return t.x end
    function setx(t,v) t.x=v end
    function sety(t,v) t.y=v end
    function main()
        local writes={}
        local t=setmetatable(make(),{
            __index=function(t,k) return "missing:"..k end,
            __newindex=function(t,k,v) writes[k]=v end
        })
        __internal_debug_assert_eq(getx(t),1)
        setx(t,2)
        __internal_debug_assert_eq(t.x,2)
        setx(t,nil)
        __internal_debug_assert_eq(getx(t),"missing:x")
        setx(t,3)
        sety(t,4)
        __internal_debug_assert_eq(writes.x,3)
        __internal_debug_assert_eq(writes.y,4)
        rawset(t,"x",5)
        rawset(t,"y",6)
        __internal_debug_assert_eq(getx(t),5)
        __internal_debug_assert_eq(rawget(t,"y"),6)
        local ordinary={}
        ordinary.x=8
        __internal_debug_assert_eq(getx(ordinary),8)
        __internal_debug_assert_eq(getx(t),5)
        setmetatable(t,nil)
        sety(t,nil)
        sety(t,7)
        __internal_debug_assert_eq(t.y,7)
        return 0
    end
    ''',
    '''
    function make(n)
        return {x={n},y="value"..n,f=function() return n end}
    end
    function replace(t,v) t.x=v t.y=v t.f=v end
    function main()
        for n=1,100 do
            local t=make(n)
            __internal_debug_assert_eq(t.x[1],n)
            __internal_debug_assert_eq(t.f(),n)
            replace(t,n)
            local v={n+1}
            replace(t,v)
            __internal_debug_assert_eq(t.y[1],n+1)
            for j=1,20 do t["extra"..j]={j} end
            for k,v in pairs(t) do t[k]=nil end
        end
        return 0
    end
    ''',
])
def test_shared_shapes_preserve_table_semantics(source: str, tmp_path: Path, run_cart):
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr


def test_large_shape_releases_all_value_slots(tmp_path: Path, run_cart):
    fields = ",".join(f"field{i}={{{i}}}" for i in range(1, 65))
    run = run_cart(f'''
    function make() return {{{fields}}} end
    function main()
        for repeat_n=1,20 do
            local t=make()
            local count=0
            for k,v in pairs(t) do
                __internal_debug_assert_eq(v[1],tonum(sub(k,6)))
                count+=1
                t[k]={{count+100}}
            end
            __internal_debug_assert_eq(count,64)
            t.field64=nil
            t.field64={{65}}
            __internal_debug_assert_eq(t["field"..64][1],65)
        end
        return 0
    end
    ''', tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr


def test_constructor_ownership_checks_only_unproven_values(tmp_path: Path, run_cart):
    source = '''
    function method() return 7 end
    function make(n)
        return {x=n,method=method,literal="literal",yes=true,
                callback=function() return n end,child={n}}
    end
    exposed=make
    function main()
        for i=1,30 do
            local t=exposed({i})
            __internal_debug_assert_eq(t.callback()[1],i)
            __internal_debug_assert_eq(t.child[1][1],i)
            __internal_debug_assert_eq(t.method(),7)
            t.literal={i}
            t.yes=function() return i end
            t.method={i+1}
            __internal_debug_assert_eq(t.literal[1],i)
            __internal_debug_assert_eq(t.yes(),i)
            __internal_debug_assert_eq(t.method[1],i+1)
        end
        return 0
    end
    '''
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    # x, callback and child, the values not proven to need no reference, are handles kept unboxed (lbw/slots.py),
    # stored directly as the compiler proved their kinds, which take their references in one call: the parameter's
    # lent, the closure and the child given over, as nothing reads them after
    make = generated[generated.index("_make_value(rt_table_storage* table_storage, rt_value a0) {"):]
    make = make[make.index("rt_shape_begin("):make.index("\n}\n")]
    assert len(re.findall(r"RT_SLOT\(\w+, uint16_t, [^;]*\) = \(uint16_t\)\(", make)) == 3 and "rt_incref(" not in make
    assert re.search(r"rt_shape_refs\(\w+\[\d+\], LR\d+, 1\);", make)
    assert re.search(r"rt_shape_given\(\w+\[\d+\], LR\d+, 2\);", make)
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr


@pytest.mark.parametrize("source", [
    '''
    function w(t) t[#t+1]=99 t.zz=1 end
    function main() w({10,20}) w({x=1}) printh("ok") return 0 end
    ''',
    '''
    function w(t) t[#t+1]=99 t.zz=1 end
    function main() w({x=1}) w({10,20}) printh("ok") return 0 end
    ''',
    '''
    function w(t,n)
        t[#t+1]=n
        t.zz=n
        t.yy=n+1
        t.ww=n+2
        __internal_debug_assert_eq(t.zz,n)
        __internal_debug_assert_eq(t.yy,n+1)
        __internal_debug_assert_eq(t.ww,n+2)
        __internal_debug_assert_eq(t[#t],n)
        t.zz=n+3
        __internal_debug_assert_eq(t.zz,n+3)
    end
    function main()
        for i=1,3 do
            w({10,20},i)
            w({x=1},i)
            w({},i)
            local p={1,2,3}
            w(p,i)
            __internal_debug_assert_eq(#p,4)
            __internal_debug_assert_eq(p[2],2)
        end
        printh("ok")
        return 0
    end
    ''',
])
def test_positional_local_table_moved_to_heap_takes_keyed_writes(source: str, tmp_path: Path, run_cart):
    # a local positional table that grows past its storage moves to a shaped table of no keys, whose index the
    # sites' caches then search for each key written to it
    run = run_cart(source, tmp_path)
    assert run.returncode == 0 and run.stdout == "ok\n", run.stdout + run.stderr
