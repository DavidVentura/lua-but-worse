from functools import partial
import re

from lbw.cartfold import Folding
from lbw.compile import compile_source
from conftest import EVALUATOR

# these look at calls of the cart's own functions, which on constants would be worked out at compile time instead
compile_source = partial(compile_source, folding=Folding.BUILTINS)


def function_body(generated: str, name: str) -> str:
    start = generated.index(f"// {name} (line")
    return generated[start:generated.index("\n}\n", start)]


def shaped_reads(body: str) -> int:
    return len(re.findall(r"\b(?:rt_value_at|rt_number_at|rt_maybe_number_at|rt_truth_at|rt_string_at|rt_table_at|rt_function_at|rt_place_get|rt_place_get_as|rt_place_number)\(", body))


def shaped_writes(body: str) -> int:
    return len(re.findall(r"\b(?:rt_put|rt_put_number|rt_put_maybe_bits|rt_put_maybe_number|rt_put_truth|rt_place_set_number)\(", body))


def test_read_of_a_constructed_table_uses_its_slot(tmp_path, run_cart):
    source = '''
    function vec(x,y) return {x=x,y=y} end
    function main()
        local v=vec(1+flr(rnd()),2+flr(rnd()))
        printh(v.x+v.y)
        return 0
    end
    '''
    main = function_body(compile_source(EVALUATOR, source, test_hooks=True), "main")
    assert shaped_reads(main) and "rt_get(" not in main
    assert "rt_tonumber_arith" not in main
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['3']


def test_arithmetic_on_a_field_set_after_an_and_or_in_its_constructor_has_no_nil_check(tmp_path, run_cart):
    source = '''
    function make(e) return {pal=e==1 and 5, x=e, y=2} end
    function main()
        local v=make(1)
        printh(v.x*v.y)
        return 0
    end
    '''
    main = function_body(compile_source(EVALUATOR, source, test_hooks=True), "main")
    assert "rt_arith_num" not in main and "rt_tonumber_arith" not in main
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['2']


def test_nil_slot_still_asks_index(tmp_path, run_cart):
    source = '''
    function make()
        return setmetatable({x=nil,y=2},{__index=function(t,k) return 7 end})
    end
    function main()
        local t=make()
        printh(t.x)
        printh(t.y)
        return 0
    end
    '''
    assert shaped_reads(function_body(compile_source(EVALUATOR, source, test_hooks=True), "main"))
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['7', '2']


def test_distinct_callers_use_each_known_shape_slot(tmp_path, run_cart):
    source = '''
    function pick(c)
        if c then return {x=1+flr(rnd())} end
        return {y=3,x=2+flr(rnd())}
    end
    function main()
        printh(pick(true).x)
        printh(pick(false).x)
        return 0
    end
    '''
    assert shaped_reads(function_body(compile_source(EVALUATOR, source, test_hooks=True), "main")) == 2
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['1', '2']


def test_later_writes_by_name_widen_a_shaped_field(tmp_path, run_cart):
    source = '''
    function vec(x,y) return {x=x,y=y} end
    function spoil(t) t.x="5" end
    spoiler=spoil
    function main()
        local v=vec(1,2)
        spoiler(v)
        printh(v.x+1)
        return 0
    end
    '''
    main = function_body(compile_source(EVALUATOR, source, test_hooks=True), "main")
    assert shaped_reads(main) and "rt_tonumber_arith" in main
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['6']


def test_a_function_also_called_through_a_value_has_one_body_for_every_caller(tmp_path, run_cart):
    source = '''
    function vec(x,y) return {x=x,y=y,plus=add_vec} end
    function add_vec(a,b) return vec(a.x+b.x,a.y+b.y) end
    function main()
        local s=add_vec(vec(1,2),vec(3,4))
        printh(s.x..","..s.y)
        local other={x=10,y=20,plus=add_vec}
        local t=other:plus({x=1,y=1})
        printh(t.x..","..t.y)
        return 0
    end
    '''
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    bodies = re.findall(r"// add_vec \(line \d+\)\n(static .*?)\n}\n", generated, re.S)
    # the call through other.plus is followed like the named one, so the closure entry only converts for it
    assert len([b for b in bodies if re.match(r"static \w+ f\d+_add_vec_value\(", b)]) == 1
    wrapper = re.search(r"static void f\d+_add_vec\(rt_closure\* self.*?\n}\n", generated, re.S).group(0)
    assert "_add_vec_value(" in wrapper and "rt_get(" not in wrapper
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['4,6', '11,21']


def test_elements_of_tables_held_by_globals_keep_their_shape(tmp_path, run_cart):
    source = '''
    function vec(x,y) return {x=x,y=y} end
    function fill()
        pts={}
        for i=1,3 do add(pts,vec(i,i*2)) end
        pts[4]=vec(4,8)
    end
    function main()
        fill()
        local s=0
        for p in all(pts) do s+=p.x+p.y end
        for i,p in ipairs(pts) do s+=p.x end
        s+=pts[2].y
        printh(s)
        return 0
    end
    '''
    main = function_body(compile_source(EVALUATOR, source, test_hooks=True), "main")
    # pts[2] may be nil, which a shaped read raises on like any index of nil
    assert main.count("rt_get(") == 0 and main.count("rt_number_at(") == 4
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['44']


def test_unknown_element_writes_keep_reads_by_name(tmp_path, run_cart):
    source = '''
    function vec(x,y) return {x=x,y=y} end
    function put(t,v) t[#t+1]=v end
    function main()
        local pts={vec(1,2)}
        local other=split("1,2")
        local f=add
        -- more keys than vec would take in, so no layout is shared with vec's
        f(pts,{y=5,x=7,a=1,b=2,c=3,d=4,e=5})
        put(other,{x=3})
        for p in all(pts) do printh(p.x) end
        return 0
    end
    keep=put
    '''
    main = function_body(compile_source(EVALUATOR, source, test_hooks=True), "main")
    assert shaped_reads(main) == 1 and "ROW" in main and "rt_get(" not in main
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['1', '7']


def test_index_metamethods_keep_element_reads_by_name(tmp_path, run_cart):
    source = '''
    function vec(x,y) return {x=x,y=y} end
    function main()
        local pts=setmetatable({vec(1+flr(rnd()),2)},{__index={9,{x=9}}})
        printh(pts[1].x)
        printh(pts[2].x)
        for p in all(pts) do printh(p.x) end
        return 0
    end
    '''
    main = function_body(compile_source(EVALUATOR, source, test_hooks=True), "main")
    # pts[1] lies within the constructor's length, so the read finds its element and its x is typed
    assert re.search(r"(\w+) = RT_ELEMENT\([^;]*\);\n *int32_t \w+ = rt_number_at\(rt_values_of\(&TV, \1\), \d+\);", main)
    # pts[2] may miss and take what __index gives, so x is typed only on a table and read by name otherwise
    assert re.search(r"(\w+) = rt_\w+_element_or_get\([^;]*\);\n *rt_value \w+ = \(rt_is_table\(\1\) \? "
                     r"RT_NUM_BITS\(rt_number_at\(rt_values_of\(&TV, \1\), \d+\)\) : rt_get\(\1, RT_CONST_STR\(\d+\)\)\);", main)
    assert main.count("rt_get(") == 1
    # all() gives only elements, each a vec
    assert re.search(r"(\w+) = rt_all_next_\w+\([^;]*\);[\s\S]*int32_t \w+ = rt_number_at\(rt_values_of\(&TV, \1\), \d+\);", main)
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['1', '9', '1']


def test_keys_written_after_construction_get_a_slot(tmp_path, run_cart):
    source = '''
    function vec(x,y) return {x=x,y=y} end
    function c(v) return v.c end
    function main()
        local v=vec(1,2)
        local n=0
        for k in pairs(v) do n+=1 end
        v.c=7
        for k in pairs(v) do n+=1 end
        printh(n.." "..c(v))
        return 0
    end
    '''
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    main = function_body(generated, "main")
    assert shaped_writes(main) and "rt_setindex(" not in main
    # read where nothing is known of the table, so the read goes to its slot
    read = function_body(generated, "c")
    assert shaped_reads(read) and "rt_get(" not in read
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    # the slot holds nil until written, which pairs doesn't see
    assert run.stdout.splitlines() == ['5 7']


def test_absent_grown_keys_still_ask_newindex(tmp_path, run_cart):
    source = '''
    function make() return setmetatable({x=1},{__newindex=function(t,k,v) rawset(t,k,v*10) end}) end
    function main()
        local t=make()
        t.c=2
        printh(t.c)
        t.c=3
        printh(t.c)
        return 0
    end
    '''
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['20', '3']


# pico-8's ipairs reads raw, so an __index table doesn't extend the sequence
def test_ipairs_ignores_a_table_index_metamethod(tmp_path, run_cart):
    run = run_cart('''
    function main()
        local t={1}
        setmetatable(t,{__index={nil,"hello"}})
        for i,value in ipairs(t) do printh(value) end
        return 0
    end
    ''', tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['1']


def test_table_index_metamethod_preserves_raw_shapes_and_widens_lua_reads(tmp_path, run_cart):
    source = '''
    function vec(x,y) return {x=x,y=y} end
    function main()
        local points={vec(1+flr(rnd()),2)}
        setmetatable(points,{__index={nil,{y=8,x=9,a=1,b=2,c=3}}})
        for p in all(points) do printh(p.x) end
        local first=rawget(points,1)
        if first then printh(first.x) end
        for i,p in ipairs(points) do printh(p.x) end
        local second=points[2]
        if second then printh(second.x) end
        return 0
    end
    '''
    main = function_body(compile_source(EVALUATOR, source, test_hooks=True), "main")
    # all(), rawget and ipairs read raw and keep the shape; points[2], through __index, can also be the table of
    # three more keys, which vec's take in to share its layout
    assert shaped_reads(main) == 4
    assert main.count("rt_get(") == 0 and "ROW" not in main
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['1', '1', '1', '9']


def test_a_table_that_may_be_nil_still_reads_its_slot(tmp_path, run_cart):
    source = '''
    function find(c)
        if c then return {x=1+flr(rnd()),y=2+flr(rnd())} end
    end
    function main()
        local v=find(true)
        printh(v.x+v.y)
        return 0
    end
    '''
    assert shaped_reads(function_body(compile_source(EVALUATOR, source, test_hooks=True), "main"))
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['3']


def test_a_closure_reads_the_slots_of_a_captured_table(tmp_path, run_cart):
    source = '''
    function main()
        local v={x=1+flr(rnd()),y=2+flr(rnd())}
        local sum=function() return v.x+v.y end
        printh(sum())
        return 0
    end
    '''
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    closure = generated[re.search(r"_anon_\w+\(rt_closure\* self\) \{", generated).start():]
    closure = closure[:closure.index("\n}\n")]
    assert closure.count("rt_number_at(") == 2 and "rt_get(" not in closure
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['3']


def test_an_empty_constructor_filled_by_name_reads_its_slots(tmp_path, run_cart):
    source = '''
    function make()
        local p={}
        p.x=1+flr(rnd())
        p.y=2+flr(rnd())
        return p
    end
    function main()
        local p=make()
        printh(p.x+p.y)
        return 0
    end
    '''
    main = function_body(compile_source(EVALUATOR, source, test_hooks=True), "main")
    assert shaped_reads(main) == 2 and "rt_get(" not in main
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['3']


def test_a_foreach_callback_reads_the_slots_of_the_elements(tmp_path, run_cart):
    source = '''
    function main()
        local ps={}
        for i=1,2 do add(ps,{x=i,y=i*2}) end
        local s=0
        foreach(ps,function(p) s+=p.x+p.y end)
        printh(s)
        return 0
    end
    '''
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    callback = generated[generated.index("_anon_direct(rt_closure* self, rt_value a0) {"):]
    callback = callback[:callback.index("\n}\n")]
    assert callback.count("rt_number_at(") == 2 and "rt_get(" not in callback
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['9']


def test_constructors_naming_the_same_keys_in_any_order_are_read_by_slot(tmp_path, run_cart):
    source = '''
    function main()
        local list={}
        add(list,{x=1,y=2})
        add(list,{y=4,x=3})
        for p in all(list) do printh(p.x..","..p.y) end
        return 0
    end
    '''
    main = function_body(compile_source(EVALUATOR, source, test_hooks=True), "main")
    assert shaped_reads(main) == 2 and "rt_get(" not in main
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['1,2', '3,4']


def test_constructors_one_read_finds_together_share_a_layout_of_all_their_keys(tmp_path, run_cart):
    source = '''
    function ship(x) return {x=x,y=0,hp=3+flr(rnd())} end
    function rock(x) return {x=x,y=1,r=2+flr(rnd())} end
    function main()
        for o in all({ship(1),rock(2)}) do printh(o.x+o.y) end
        local s,r=ship(5),rock(6)
        printh(s.hp.." "..r.r.." "..tostr(s.r).." "..tostr(r.hp))
        local n=0
        for k in pairs(s) do n+=1 end
        printh(n)
        return 0
    end
    '''
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    main = function_body(generated, "main")
    # each grows the key it lacks, which starts nil and is no key pairs() finds; a read of the key a table lacks is
    # nil, which the flow knows
    assert shaped_reads(main) == 4 and "rt_get(" not in main
    assert len(re.findall(r"static const rt_layout LAYOUT\d+ = \{\d+, \d+, 4,", generated)) == 1
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['1', '3', '3 2 [nil] [nil]', '3']


def test_constructors_one_access_reaches_share_a_layout_when_it_adds_few_keys(tmp_path, run_cart):
    source = '''
    function point(x) return {x=x,y=flr(rnd())} end
    function body(x) return {x=x,y=1,vx=0,vy=0,m=1} end
    function main()
        for o in all({point(1),body(2)}) do printh(o.x) end
        printh(point(3).y)
        return 0
    end
    '''
    main = function_body(compile_source(EVALUATOR, source, test_hooks=True), "main")
    assert shaped_reads(main) == 2 and "rt_get(" not in main and "ROW" not in main
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['1', '2', '0']


def test_constructors_a_shared_layout_would_grow_by_many_keys_keep_their_own(tmp_path, run_cart):
    source = '''
    function point(x) return {x=x,y=flr(rnd())} end
    function body(x) return {x=x,y=1,vx=0,vy=0,m=1,ax=0,ay=0} end
    function main()
        for o in all({point(1),body(2)}) do printh(o.x) end
        printh(point(3).y)
        return 0
    end
    '''
    c = compile_source(EVALUATOR, source, test_hooks=True)
    main = function_body(c, "main")
    # the loop reads x through a row of where each of the two layouts keeps it
    assert shaped_reads(main) == 2 and "rt_get(" not in main and len(re.findall(r"\bROW\d+\[", main)) == 1
    # the first entry is the tables' of no layout, which neither constructor builds
    assert re.search(r"static const uint32_t ROW\d+\[3\] = \{0, ", c)
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['1', '2', '0']
