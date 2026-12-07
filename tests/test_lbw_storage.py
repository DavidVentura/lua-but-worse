import re
import pytest

from lbw import ir
from lbw.codegen import CartGen
from lbw.compile import builtins_from, compile_source
from lbw.parser import parse
from lbw.resolve import resolve
from lbw.storage import EXTERNAL, Allocation, Contents, FunctionStorage, Object, Parameter, Projection, StorageAnalysis
from conftest import EVALUATOR


def emitted_plans(source: str) -> tuple[CartGen, dict[int, list[ir.Function]]]:
    """The allocation plans the cart emits, by function: each reached function's own, and the copy building its
    result into a caller's storage once a call emitted with one passes it storage."""
    tree = parse(source)
    res = resolve(tree)
    cart = CartGen(tree, res, builtins_from(EVALUATOR, []), [], 'storage.lua', True)
    emitted = {fid: [plan.normal] for fid, plan in cart.allocations.items() if fid not in cart.unreached}
    pending = [planned for plans in emitted.values() for planned in plans]
    while pending:
        for block in pending.pop().blocks:
            for op in block.operations:
                if not isinstance(op, ir.Call) or not isinstance(op.target, ir.Direct) \
                        or op.result_storage == ir.HEAP_STORAGE or len(emitted[op.target.function]) > 1:
                    continue
                caller = cart.allocations[op.target.function].caller
                emitted[op.target.function].append(caller)
                pending.append(caller)
    return cart, emitted


def named(cart: CartGen, fid: int, function: str | None) -> bool:
    info = cart.function_infos[fid]
    return function is None or info.node is not None and info.node.name == function


def local_tables(source: str, function: str | None = None) -> list:
    """The storage of each table built somewhere other than the heap, in the named function or in any."""
    cart, emitted = emitted_plans(source)
    return [op.storage for fid, plans in emitted.items() if named(cart, fid, function)
            for planned in plans for block in planned.blocks + planned.unreachable for op in block.operations
            if isinstance(op, ir.Allocate) and op.storage != ir.HEAP_STORAGE]


def stored_calls(source: str, function: str) -> list:
    """The storage each call in the named function passes for its result, where it passes any."""
    cart, emitted = emitted_plans(source)
    return [op.result_storage for fid, plans in emitted.items() if named(cart, fid, function)
            for planned in plans for block in planned.blocks for op in block.operations
            if isinstance(op, ir.Call) and op.result_storage != ir.HEAP_STORAGE]


def builds_into_caller(source: str, function: str) -> bool:
    cart, emitted = emitted_plans(source)
    return any(len(plans) > 1 for fid, plans in emitted.items() if named(cart, fid, function))


def test_used_local_table_aliases_dynamic_keys_and_nonretaining_calls(tmp_path, run_cart):
    source = '''
    function read(t,key) return t[key] end
    function change(t,key,value) t[key]=value end
    function main()
        local p={x=1,y=2}
        local alias=p
        local key=sub("!x",2)
        printh(read(alias,key))
        change(alias,key,7)
        printh(p.x)
        for k,v in pairs(p) do p[k]=nil end
        p[key]=9
        printh(read(p,key))
        return 0
    end
    '''
    assert local_tables(source)
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['1', '7', '9']


def test_local_container_retains_inner_scope_table(tmp_path, run_cart):
    source = '''
    function put(box,value) box.item=value end
    function get(box) return box.item end
    function main()
        local box={item=nil}
        do
            local p={x=5}
            put(box,p)
        end
        printh(get(box).x)
        return 0
    end
    '''
    assert len(local_tables(source)) == 2
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['5']


def test_fresh_result_storage_passes_through_two_returning_helpers(tmp_path, run_cart):
    source = '''
    function make(n)
        if n==1 then return {x=n} end
        return {x=n,y=n+1}
    end
    function middle(n) return make(n) end
    function outer(n) return middle(n) end
    function read(p) return p.x end
    function main()
        for i=1,20 do
            local p=outer(i)
            __internal_debug_assert_eq(read(p),i)
            p.extra={i}
        end
        return 0
    end
    '''
    assert all(builds_into_caller(source, name) for name in ("make", "middle", "outer"))
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr


@pytest.mark.parametrize('escape', [
    'saved=p',
    'saved={p} saved=saved[1]',
    'keep(p)',
    'keep_box(p)',
    'indirect(p)',
    'local function capture() return p end saved=capture()',
    'p.self=p saved=p',
    'local a,b=pair(p) saved=b',
    'take_pair(pair(p))',
    'local box={pair(p)} saved=box[2]',
    'saved=identity(p)',
    'rawset(savedbox,pair(p)) saved=savedbox[0]',
])
def test_retained_tables_keep_persistent_storage(escape, tmp_path, run_cart):
    source = '''
    function keep(p) saved=p end
    function keep_box(p) saved={item=p} saved=saved.item end
    indirect=keep
    function pair(p) return 0,p end
    function take_pair(a,b) saved=b end
    function identity(...) return ... end
    savedbox={}
    function f()
        local p={x=7}
    ''' + escape + '''
    end
    function main() f() printh(saved.x) return 0 end
    '''
    assert not local_tables(source)
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['7']


# The tables these look at have their lengths read, which keeps them: one whose reads all go to what was stored into
# it is never built.
def test_loop_carried_and_iteration_local_lifetimes(tmp_path, run_cart):
    source = '''
    function make(n) return {x=n} end
    function main()
        local box={}
        for i=1,30 do
            local retained=make(i)
            add(box,retained)
            local temporary={x=i}
            __internal_debug_assert_eq(temporary.x+#temporary,i)
        end
        local total=0
        for p in all(box) do total+=p.x end
        printh(total)
        return 0
    end
    '''
    # the temporary reuses one storage in the frame, and each of make's results, kept in the box past its
    # iteration, takes its own from the arena
    assert local_tables(source, "main") == [ir.FrameStorage(0, 1)]
    assert stored_calls(source, "main") == [ir.ArenaStorage(1)] and builds_into_caller(source, "make")
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['465']


def test_only_a_table_its_frame_keeps_holds_tables_the_frame_built_as_values(tmp_path, run_cart):
    source = '''
    function vec(x,y) return {x=x,y=y} end
    function len2(v) local d=vec(v.x*2,v.y*2) return d.x+d.y end
    stars={}
    function main()
        for i=1,5 do add(stars,vec(i,i)) end
        local total=0
        for s in all(stars) do total+=len2(s) end
        local box={}
        for i=1,3 do add(box,vec(i,0)) end
        for b in all(box) do total+=b.x end
        printh(total)
        return 0
    end
    '''
    # len2 builds its vec in its frame and main its box's in the arena, but a table in stars outlives any frame,
    # so stars keeps table handles while box, on the heap only as nothing tells its size, keeps values
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    assert generated.count("rt_table_new_typed(0, 0, RT_SLOT_COUNTED_TABLE, RT_COUNTING_MAYBE)") == 1
    assert "rt_all_next_borrowed_handle(" in generated and "rt_all_next_borrowed_boxed(" in generated
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['66']


@pytest.mark.parametrize('callee,call', [
    # make builds s where its caller says, which can be the caller's frame
    ('function make(n) local s={x=n} local tmp={s} tmp[1].x+=#tmp return s end', 'make(flr(rnd(1))).x'),
    # what first is passed can be in its caller's frame
    ('function first(a) local t={a} return t[1].x+#t end', 'first({x=flr(rnd(1))})'),
])
def test_a_table_its_frame_keeps_holds_what_the_caller_can_keep_in_its_own_as_values(callee, call, tmp_path, run_cart):
    source = callee + '''
    function main()
        printh(''' + call + ''')
        return 0
    end
    '''
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    assert "rt_array_begin(1, RT_SLOT_BOXED" in generated and "RT_SLOT_COUNTED_TABLE" not in generated
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['1']


def test_coroutine_retains_table_across_suspension(tmp_path, run_cart):
    source = '''
    function worker()
        local p={x=7}
        yield(p.x)
        yield(p.x+1)
    end
    function main()
        local co=cocreate(worker)
        local ok,value=coresume(co)
        printh(value)
        ok,value=coresume(co)
        printh(value)
        return 0
    end
    '''
    assert not local_tables(source)
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['7', '8']


@pytest.mark.parametrize('store,read', [('box.item={x=7}', 'box.item.x'), ('add(box.items,{x=7})', 'box.items[1].x')])
def test_callee_stores_fresh_table_in_parameter(store, read, tmp_path, run_cart):
    source = '''
    function put(box) ''' + store + ''' end
    function main()
        local box={}
        box.items={}
        put(box)
        printh(''' + read + ''')
        return 0
    end
    '''
    # the table put stores outlives its frame; the caller's own box may live in the caller's
    assert not local_tables(source, "put")
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['7']


def test_local_reference_cycle_keeps_persistent_storage(tmp_path, run_cart):
    source = '''
    function main()
        local a={x=1}
        local b={x=2}
        a.other=b
        b.other=a
        printh(a.other.x)
        return 0
    end
    '''
    assert not local_tables(source)
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['2']


def test_local_iterator_shadow_can_retain_argument(tmp_path, run_cart):
    source = '''
    function f()
        local function all(t)
            saved=t
            return function() return nil end
        end
        local p={x=7}
        for value in all(p) do end
    end
    function main() f() printh(saved.x) return 0 end
    '''
    assert not local_tables(source)
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['7']


def test_coexisting_return_candidates_do_not_share_one_storage(tmp_path, run_cart):
    source = '''
    function make(n)
        local child={x=1}
        local parent={x=2,child=child}
        if n==1 then return child end
        return parent
    end
    function main()
        for i=1,2 do
            local p=make(i)
            printh(p.x)
        end
        return 0
    end
    '''
    assert not builds_into_caller(source, "make")
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['1', '2']


def test_deep_returned_field_alias_remains_alive(tmp_path, run_cart):
    source = '''
    function get(t) return t.a.b.c.d end
    function f()
        local p={x=7}
        local box={a={b={c={d=p}}}}
        saved=get(box)
    end
    function main() f() printh(saved.x) return 0 end
    '''
    assert not local_tables(source)
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['7']


def test_tables_a_callee_retains_are_one_foreign_value_at_every_depth_of_calls(tmp_path, run_cart):
    # each level calls the one below twice: a copy of the retained table for each call would double at every level
    levels = 12
    chain = "\n".join(f"function f{i}(t) f{i - 1}(t) f{i - 1}(t) end" for i in range(1, levels))
    source = f'''
    kept={{}}
    function f0(t) local made={{n=#kept}} add(kept,made) t.last=made end
    {chain}
    function main()
        local holder={{}}
        f{levels - 1}(holder)
        local p={{x=1}}
        printh(p.x+#p+holder.last.n)
        return 0
    end
    '''
    tree = parse(source)
    cart = CartGen(tree, resolve(tree), builtins_from(EVALUATOR, []), [], 'storage.lua', True)
    assert max(len(summary.objects) for summary in cart.storage.summaries.values()) <= 2
    assert len(local_tables(source, "main")) == 2
    run = run_cart(source.replace(f"f{levels - 1}(holder)", "f3(holder)"), tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['8']


def test_runtime_reset_after_local_storage_frame_unwinds(tmp_path, runtime):
    source = tmp_path / 'reset.c'
    source.write_text('''
    #include <assert.h>
    #include <setjmp.h>
    #include "rt.h"
    static jmp_buf jump;
    static rt_value shaped(const rt_layout* layout, const rt_value* values, const uint8_t* checked, uint8_t nchecked,
                           rt_table_storage* storage) {
        rt_value table = RT_NIL_V;
        rt_value* fields = rt_shape_begin(layout, storage, RT_FRAME_COUNTED, &table);
        for (uint16_t i = 0; i < layout->n; i++) fields[i] = values[i];
        if (nchecked) rt_shape_refs(table, checked, nchecked);
        return table;
    }
    static const uint16_t keys[]={0};
    static const uint8_t index_slots[]={1,0,0,0};
    static const uint8_t checked[]={0};
    static const rt_layout shape={.cap=4,.id=1,.n=1,.refs=1,.elements=RT_SLOT_BOXED,.counts={[RT_SLOT_BOXED]=1},.bytes=sizeof(rt_value),.handles=sizeof(rt_value),.keys=keys,.index=index_slots};
    static const rt_layout* const layouts[]={NULL,&shape};
    static rt_tables_view view;
    static rt_arena arena;
    uint8_t rt_peek(uint16_t addr) { return 0; }
    static void create_and_unwind(void) {
        rt_table_storage* storage=(rt_table_storage*)rt_arena_take(&arena,RT_STORAGE_BYTES(1));
        rt_value child=rt_table_new(0,0);
        rt_value table=shaped(&shape,&child,checked,1,storage);
        // its key 3 leaves a hole
        rt_keep_sizes(table,0,1);
        rt_decref(child);
        rt_rawset(table,RT_INT(1),RT_INT(7));
        rt_rawset(table,RT_INT(3),RT_INT(9));
        longjmp(jump,1);
    }
    int main(void) {
        static const uint16_t strings_offsets[]={0,2};
        uint16_t ids[1];
        rt_register_cart_strs("xx",strings_offsets,1,ids);
        rt_register_tables(&view,layouts,2,0);
        rt_register_arena(&arena);
        if (!setjmp(jump)) create_and_unwind();
        rt_reset();
        assert(rt_debug_tables_used()==0);
        rt_register_cart_strs("xx",strings_offsets,1,ids);
        rt_register_tables(&view,layouts,2,0);
        rt_register_arena(&arena);
        rt_arena mark=arena;
        rt_value child=rt_table_new(0,0);
        rt_value table=shaped(&shape,&child,checked,1,(rt_table_storage*)rt_arena_take(&arena,RT_STORAGE_BYTES(1)));
        rt_decref(child);
        rt_decref(table);
        rt_frame_rewind(&arena,mark);
        assert(rt_debug_tables_used()==0);
        rt_reset();
        return 0;
    }
    ''')
    run = runtime.run(runtime.build([source], tmp_path / 'reset'),
                      'verify_asan_link_order=0:detect_leaks=0:detect_stack_use_after_return=1')
    assert run.returncode == 0, run.stdout + run.stderr


@pytest.mark.parametrize('setup,escape', [
    ('counts=setmetatable({},{__index=function() return 0 end})',
     'counts[p]+=1 for k in pairs(counts) do end'),
    ('store={}', 'rawset(store,p,true)'),
    ('seen=setmetatable({},{__index=function(t,k) saved=k end})', 'local v=seen[p]'),
    ('function iter(s,c) saved=s end', 'for v in iter,p do end'),
    ('function keep(p) saved=p end obj={m=function() end}', 'obj:m(keep(p))'),
    ('function keep(p) saved=p return 1 end', 'local n=1 n+=keep(p)'),
])
def test_tables_reaching_other_code_keep_persistent_storage(setup, escape, tmp_path, run_cart):
    source = setup + '''
    function f()
        local p={x=7}
    ''' + escape + '''
    end
    function main()
        f()
        if not saved then for k in pairs(counts or store) do saved=k end end
        printh(saved.x)
        return 0
    end
    '''
    assert not local_tables(source)
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['7']


def test_call_storage_holds_result_beside_table_stored_in_argument(tmp_path, run_cart):
    source = '''
    function make(box) box.item={x=1} return {y=2} end
    function main()
        local box={}
        local p=make(box)
        printh(p.y+box.item.x)
        return 0
    end
    '''
    assert builds_into_caller(source, "make")
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['3']


def test_call_storage_refuses_escaping_result_beside_local_argument_table(tmp_path, run_cart):
    source = '''
    function make(box) box.item={x=1} return {y=2} end
    function f() local box={} saved=make(box) end
    function main() f() printh(saved.y) return 0 end
    '''
    assert not builds_into_caller(source, "make")
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['2']


def test_table_stored_through_closure_assigned_local_keeps_persistent_storage(tmp_path, run_cart):
    source = '''
    store={}
    function f()
        local p
        local function set() p=store end
        set()
        local q={x=7}
        p.item=q
    end
    function main() f() printh(store.item.x) return 0 end
    '''
    assert not local_tables(source)
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['7']


@pytest.mark.parametrize('read', ['unpack(t)', 'rawget(t,1)', 'select(2,next(t))', 'select(2,inext(t,0))'])
def test_what_a_builtin_hands_back_from_a_table_escapes_with_its_holder(tmp_path, run_cart, read):
    run = run_cart(f'''
    function grab(t) return {read} end
    function main()
        local inner={{5}}
        kept=grab({{inner}})
        return 0
    end
    function after() printh(kept[1]) end
    ''' + '''
    _main=main
    function main() _main() after() return 0 end
    ''', tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['5']


def test_a_recursive_function_builds_the_tables_it_keeps_to_itself_in_its_frame(tmp_path, run_cart):
    # each level's vector is its own, however deep the recursion goes
    source = '''
    function scaled(t,k) return {t[1]*k,t[2]*k} end
    function walk(node,k)
        local v=scaled(node.v,k)
        local s=v[1]+v[2]
        if node.c then s+=walk(node.c,k+1) end
        return s
    end
    function main()
        local tree={v={1,2}}
        local at=tree
        for i=1,40 do at.c={v={i,1}} at=at.c end
        printh(walk(tree,1))
        return 0
    end
    '''
    assert stored_calls(source, 'walk')
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == [str(3 + sum((i + 1) * (k + 1) for k, i in enumerate(range(1, 41), 1)))]


# walk keeps only its second table itself, and passes its first as the second of the call it makes, so it keeps
# its first only through that call
@pytest.mark.parametrize('walk', [
    '''
    function walk(n,t,kept)
        if n==0 then add(keep,kept) return end
        walk(n-1,kept,t)
    end
    ''',
    # the same through two functions calling each other
    '''
    function walk(n,t,kept)
        if n==0 then add(keep,kept) return end
        other(n-1,kept,t)
    end
    function other(n,t,kept) walk(n,t,kept) end
    ''',
])
def test_a_table_a_recursion_keeps_at_its_deepest_call_is_the_heaps(tmp_path, run_cart, walk):
    source = 'keep={}\n' + walk + '''
    function main()
        for i=1,3 do
            local t={x=i}
            walk(3,t,{x=0})
        end
        for t in all(keep) do printh(t.x) end
        return 0
    end
    '''
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['1', '2', '3']


def test_a_recursive_function_builds_its_result_from_the_one_its_call_gave(tmp_path, run_cart):
    source = '''
    function build(n)
        if n==0 then return {v=0} end
        local r=build(n-1)
        return {v=r.v+1}
    end
    function fill(n,out)
        if n==0 then return end
        out[n]={n*10}
        fill(n-1,out)
    end
    function main()
        for i=1,3 do
            local b=build(i*5)
            printh(b.v)
        end
        local o={}
        fill(3,o)
        for i=1,3 do printh(o[i][1]) end
        return 0
    end
    '''
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['5', '10', '15', '10', '20', '30']


RENDER = '''
function transform(m,v) return {v[1]*m+1,v[2]*m+2} end
function project(pt) return {pt=pt,cf=pt[1]>40 and 1 or 0} end
function render(model,m)
    local projected={}
    for v in all(model) do
        local pt=transform(m,v)
        add(projected,project(pt))
    end
    local s=0
    for p in all(projected) do s+=p.pt[1]+p.pt[2]+p.cf end
    return s
end
'''


def test_tables_kept_past_their_iteration_until_the_frame_returns_take_the_arena(tmp_path, run_cart):
    # enough of them to fill more than one of the arena's chunks, and the frame rewound and refilled each call
    source = RENDER + '''
    function main()
        local model={}
        for i=1,300 do add(model,{i%10,i%7}) end
        for m=1,3 do printh(render(model,m)) end
        return 0
    end
    '''
    assert stored_calls(source, "render") == [ir.ArenaStorage(2), ir.ArenaStorage(2)]
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    expected = [sum((i % 10) * m + 1 + (i % 7) * m + 2 + (1 if (i % 10) * m + 1 > 40 else 0) for i in range(1, 301))
                for m in (1, 2, 3)]
    assert run.stdout.splitlines() == [str(e) for e in expected]


@pytest.mark.parametrize('keep', [
    # the list leaves the frame, and what it holds with it
    'return projected',
    'kept=projected return 0',
])
def test_tables_kept_past_their_iteration_and_the_frame_are_the_heaps(tmp_path, run_cart, keep):
    source = '''
    function transform(m,v) return {v[1]*m,v[2]*m} end
    function render(model,m)
        local projected={}
        for v in all(model) do add(projected,transform(m,v)) end
        ''' + keep + '''
    end
    function main()
        local model={{1,2},{3,4}}
        local a=render(model,1)
        local b=render(model,10)
        local got=kept or a
        for p in all(got) do printh(p[1]+p[2]) end
        return 0
    end
    '''
    assert not stored_calls(source, "render") and not local_tables(source, "render")
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == (['30', '70'] if 'kept' in keep else ['3', '7'])


def test_a_table_kept_from_the_last_iteration_takes_the_arena(tmp_path, run_cart):
    source = '''
    function main()
        local last
        for i=1,5 do last={x=i} end
        printh(last.x)
        local n=0
        while #{n} < 2 and n < 3 do n+=1 end
        printh(n)
        return 0
    end
    '''
    assert ir.ArenaStorage(1) in local_tables(source, "main")
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['5', '3']


def test_a_table_stored_into_what_an_index_table_gives_is_kept_off_the_frame(tmp_path, run_cart):
    run = run_cart("""
    keep = {}
    mt = {__index = {box = keep}}
    function stash(n)
        local p = setmetatable({x = n}, mt)
        local b = p.box
        b.item = {y = n}
    end
    function main()
        stash(1)
        stash(2)
        local junk = {y = 9}
        printh(keep.item.y)
        return 0
    end
    """, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ["2"]


def test_a_shaped_table_growing_elements_where_an_array_was_built_in_the_arena_keeps_its_shape(tmp_path, run_cart):
    source = '''
    src={}
    function count(a) return #a end
    function first()
        local a=split"1,2"
        return count(a)
    end
    function total(br)
        return br.cr+#br
    end
    function second()
        local s=0
        for p=1,2 do
            local ep={}
            ep.cr,ep.cs=src[p].cr,src[p].cs
            for q=1,#src[p] do
                add(ep,{})
                ep[q].bj=q
            end
            s+=total(ep)
        end
        return s
    end
    function main()
        for p=1,2 do src[p]={1,2,3,cr=p,cs=p} end
        printh(first())
        printh(second())
        return 0
    end
    '''
    assert local_tables(source, "first") and local_tables(source, "second")
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['2', '9']


def test_a_coroutine_keeps_the_arguments_its_first_resume_lent_it(tmp_path, run_cart):
    run = run_cart('''
    function mover(kspd)
        yield()
        printh(kspd.dx)
    end
    function launch(fn, ...)
        local co=cocreate(fn)
        coresume(co, ...)
        return co
    end
    function start()
        return launch(mover, {dx=1,dy=2})
    end
    function main()
        local co=start()
        local junk={}
        for i=1,10 do junk[i]={x=i,y=i,m=i} end
        coresume(co)
        return 0
    end
    ''', tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['1']


def test_cyclic_objects_are_those_what_they_hold_leads_back_to():
    a, b, c, d, e = (Allocation(site) for site in range(5))
    p = Parameter(0)
    storage = FunctionStorage(contents=Contents(owned={
        a: {b"next": frozenset({b})},
        b: {None: frozenset({p})},
        p: {b"back": frozenset({a, c})},
        # c holds itself, d only reaches the cycle, and e holds nothing
        c: {b"self": frozenset({c})},
        d: {1: frozenset({a, Projection(p, b"x")})},
    }))
    assert storage.cyclic((a, b, c, d, e)) == {a, b, c}
    # the parameter is on the cycle too, but only the candidates asked about are given
    assert storage.cyclic((d, e)) == set()


def test_functions_that_all_call_each_other_are_analysed_together(tmp_path, run_cart):
    # each of them calls every other one: analysing one with the calls that reach it on the stack would go through
    # every order of those calls
    names = [f"f{i}" for i in range(8)]
    functions = "\n".join(f'''
    function {name}(n,t)
        local own={{v=n}}
        if n<=0 then return t end
        {" ".join(f"if n%8=={j} then {other}(n-1,t) end" for j, other in enumerate(names) if other != name)}
        add(t,own.v)
        return t
    end''' for name in names)
    source = f'''{functions}
    function main()
        local t=f0(20,{{}})
        printh(#t)
        printh(t[1])
        printh(t[#t])
        return 0
    end
    '''
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['20', '1', '20']


def test_whether_owners_grew_since_looks_at_the_fewer_of_them_and_what_grew_since():
    # a cart whose every value reaches every table asks this of most of its objects at every read and call of each
    # round, while few of them grow between
    from lbw.storage import _Function

    class Counted(dict):
        asked = 0

        def get(self, *arguments):
            Counted.asked += 1
            return super().get(*arguments)
    function = _Function.__new__(_Function)
    function.grown, function.growths, function.clock = Counted(), [], 0
    owners = [Parameter(i) for i in range(1000)]
    for owner in owners[:10]:
        function.grow(frozenset({owner}))
    every = frozenset(owners)
    assert function.grown_since(every, 0)
    assert not function.grown_since(every, 10)
    function.grow(frozenset({owners[500]}))
    assert function.grown_since(every, 10)
    assert not function.grown_since(frozenset(owners[600:]), 10)
    assert function.grown_since(frozenset(owners[:2]), 1)
    assert not function.grown_since(frozenset(owners[:2]), 2)
    assert Counted.asked <= 4


def test_a_frame_table_counts_references_only_where_it_can_hold_something_to_release(tmp_path, run_cart):
    source = '''
    function main()
        local total=0
        local word=sub("abcd",1,2+flr(rnd(1)))
        for i=1,3 do
            local point={x=i,y=i*2}
            total+=point.x+point.y+#point
            local named={x=i,name=word..i}
            total+=#named.name+#named
        end
        printh(total)
        return 0
    end
    '''
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    begins = [line for line in generated.splitlines() if "rt_shape_begin(" in line]
    assert len(begins) == 2 and "RT_FRAME_PLAIN" in begins[0] and "RT_FRAME_COUNTED" in begins[1], begins
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['27']


def function_body(generated: str, name: str) -> str:
    start = re.search(r"\nstatic \w+ f\d+_" + name + r"_\w+\([^;]*\{\n", generated)
    assert start, name
    return generated[start.start():generated.index("\n}\n", start.end())]


def test_frame_tables_sit_at_fixed_places_off_one_block_the_frame_takes_and_gives_back(tmp_path, run_cart):
    source = '''
    function twice(n)
        local p={x=n,y=n}
        return p.x+p.y+#p
    end
    function sum(n)
        local total=0
        for i=1,n do
            local a={x=i,y=i*2}
            local b={x=i*3,y=twice(a.x)}
            total+=a.x+a.y+b.x+b.y+#a+#b
        end
        local c={x=total,y=1}
        printh(c.x+#c)
        return c.y
    end
    function main()
        printh(sum(2+flr(rnd(1))))
        return 0
    end
    '''
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    body = function_body(generated, "sum")
    taken = re.findall(r"uint8_t\* (L\d+_frame) = rt_frame_take\(&ARENA, &(L\d+_arena), ([^;]+)\);", body)
    assert len(taken) == 1, body
    frame, arena, size = taken[0]
    offsets = re.findall(r"rt_shape_begin\(&LAYOUT\d+, \(rt_table_storage\*\)\(" + frame + r" \+ ([^)]*\)?)\)", body)
    assert len(offsets) == 3 and offsets[0] != offsets[1], offsets
    assert size.count("RT_STORAGE_BYTES") == len(set(offsets))
    assert "rt_arena_take" not in body
    assert body.count(f"rt_frame_rewind(&ARENA, {arena});") == 1
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['24', '1']


def test_a_frame_whose_tables_die_before_it_calls_into_the_arena_uses_the_room_at_its_top(tmp_path, run_cart):
    source = '''
    function leaf(n)
        local p={x=n,y=n+1}
        return p.x*p.y+#p
    end
    function caller(n)
        local q={x=n,y=2}
        local r=leaf(q.x)+q.y+#q
        return r
    end
    function main()
        printh(caller(3+flr(rnd(1))))
        return 0
    end
    '''
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    leaf, caller = function_body(generated, "leaf"), function_body(generated, "caller")
    assert "rt_arena_room(&ARENA, RT_STORAGE_BYTES(2))" in leaf and "rt_frame" not in leaf, leaf
    assert "rt_frame_take(&ARENA" in caller and "rt_frame_rewind(&ARENA" in caller, caller
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['14']


@pytest.mark.parametrize('body,lent', [
    # the caller keeps name alive for the whole call, and nothing writes p.name after the constructor
    ('local p={x=i,name=name} total+=#p.name+p.x+#p', True),
    ('local p={x=i,name=name} if i==2 then p.name="zz" end total+=#p.name+p.x+#p', False),
    ('local s=name..i local p={x=i,name=s} total+=#p.name+p.x+#p-1', False),
])
def test_a_frame_table_holds_what_something_else_keeps_alive_for_the_call_without_a_reference(body, lent, tmp_path,
                                                                                            run_cart):
    source = '''
    function f(name, n)
        local total=0
        for i=1,n do
            ''' + body + '''
        end
        return total
    end
    function main()
        printh(f(sub("abcd",1,2+flr(rnd(1))), 3+flr(rnd(1))))
        return 0
    end
    '''
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    body_c = function_body(generated, "f")
    assert "rt_shape_begin(" in body_c and "(L" in body_c.split("rt_shape_begin(")[1].split(",")[1], body_c
    assert ("rt_shape_refs(" not in body_c and "RT_FRAME_PLAIN" in body_c) == lent, body_c
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['12']


def test_a_frame_table_holding_only_frame_tables_that_hold_nothing_to_release_counts_no_references(tmp_path, run_cart):
    source = '''
    function main()
        local total=0
        for i=1,3+flr(rnd(1)) do
            local pair={{i,i*2},{i*3,i}}
            total+=pair[1][1]+pair[1][2]+pair[2][1]+pair[2][2]+#pair+#pair[1]+#pair[2]-6
        end
        printh(total)
        return 0
    end
    '''
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    begins = [line for line in generated.splitlines() if "rt_array_begin(" in line]
    assert len(begins) == 3 and all("_frame" in line and "RT_FRAME_PLAIN" in line for line in begins), begins
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['42']


def test_a_frame_table_reads_back_its_fields_on_a_32_bit_target(tmp_path):
    # the ESP's rt_value is aligned to 4 bytes, so a gap between the storage's header and its values that a 64-bit
    # host never has puts the fields the runtime writes where the cart doesn't read them
    import subprocess
    from conftest import ROOT
    source = '''
    function sum(t) return t.x+t.y end
    function main()
        local p={x=1+flr(rnd(1)),y=2}
        printh(sum(p))
        return 0
    end
    '''
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    assert "_frame + 0)" in generated or "rt_arena_take(" in generated
    cart = tmp_path / "cart.c"
    cart.write_text(generated)
    sources = [cart, ROOT / "rt" / "rt.c", ROOT / "rt" / "builtins.c", ROOT / "fix32.c",
               ROOT / "tests" / "lbw_support" / "exit_on_crash.c", ROOT / "tests" / "lbw_support" / "runner.c"]
    build = subprocess.run(["gcc", "-m32", "-std=gnu11", "-O0", f"-I{ROOT / 'rt'}", f"-I{ROOT}", *map(str, sources),
                            "-lm", "-o", str(tmp_path / "cart")], capture_output=True, text=True)
    assert build.returncode == 0, build.stderr
    run = subprocess.run([str(tmp_path / "cart")], capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['3']


def test_a_write_to_many_owners_is_kept_once_for_the_set_and_read_from_each_of_them():
    # in a cart whose every value can be most of its tables, a write goes to hundreds of owners, with every value
    # each call writes, at every round: written to each owner, it costs their number each time
    from lbw.storage import _Function
    function = _Function.__new__(_Function)
    function.analysis = StorageAnalysis.__new__(StorageAnalysis)
    function.analysis.origins, function.analysis.sets = {}, {}
    function.result = FunctionStorage(contents=Contents(function.analysis.interned))
    function.written, function.reads, function.grown, function.growths, function.clock = {}, {}, {}, [], 0
    function.owner_regions = {}
    owners = frozenset(Allocation(site) for site in range(300))
    for site in range(300):
        function.result.objects[Allocation(site)] = Object(site, (), 2)
    function.result.objects[Allocation(1000)] = Object(1000, (), 2)
    first, second = frozenset({Parameter(0)}), frozenset({Allocation(1000)})
    function.write(owners, (b"x",), first)
    function.write(owners, (b"x", b"y"), second)
    function.write(frozenset({Allocation(7)}), (b"x",), frozenset({EXTERNAL}))
    assert list(function.result.contents.groups) == [owners, frozenset({Allocation(7)})]
    assert function.read(frozenset({Allocation(7)}), b"x") == first | second | {EXTERNAL}
    assert function.read(frozenset({Allocation(8)}), b"y") == second
    assert function.read(frozenset({Allocation(1000)}), b"x") == frozenset()
    contents = function.result.contents
    assert contents.owned(Allocation(7)) == {b"x": first | second | {EXTERNAL}, b"y": second}
    assert contents.owned(Allocation(8)) == {b"x": first | second, b"y": second}
    # the same held, written to each owner on its own
    apart = Contents(owned={owner: contents.owned(owner) for owner in owners})
    assert apart.holds_same(contents) and contents.holds_same(apart)
    apart.add(frozenset({Allocation(8)}), b"z", first)
    assert not apart.holds_same(contents)
    assert function.result.cyclic(owners) == set()
    assert function.result.reach(frozenset({Allocation(9)})) == {Allocation(9), Parameter(0), Allocation(1000)}
