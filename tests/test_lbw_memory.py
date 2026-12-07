import os
import subprocess
from pathlib import Path

import pytest

from lbw.codegen import CartGen
from lbw.compile import builtins_from
from lbw.parser import parse
from lbw.resolve import resolve
from conftest import Runner, Runtime, Sanitizers
from test_lbw_cases import ROOT
from conftest import EVALUATOR


# a shaped table built the way compiled carts build one
SHAPED = '''
static rt_arena ARENA;
// storage in the frame arena, which the runtime forgets on a reset
static rt_table_storage* frame_storage(uint16_t n) {
    if (frame_arena == NULL) rt_register_arena(&ARENA);
    return (rt_table_storage*)rt_arena_take(&ARENA, RT_STORAGE_BYTES(n));
}
static rt_value shaped(const rt_layout* layout, const rt_value* values, const uint8_t* checked, uint8_t nchecked,
                       rt_table_storage* storage) {
    // the runtime finds a table's layout by its id, among those the cart registered
    static rt_tables_view view;
    static const rt_layout* layouts[2];
    layouts[1] = layout;
    rt_register_tables(&view, layouts, 2, 0);
    rt_value table = RT_NIL_V;
    rt_value* fields = rt_shape_begin(layout, storage, RT_FRAME_COUNTED, &table);
    for (uint16_t i = 0; i < layout->n; i++) fields[i] = values[i];
    if (nchecked) rt_shape_refs(table, checked, nchecked);
    return table;
}
'''


class Probes:
    '''Every probe below in one program with the runtime, whose internals they reach into from the same file, built
    once for each set of defines: building the runtime for each probe took most of this file's time.'''

    def __init__(self, directory: Path):
        self.directory = directory
        self.programs: dict[tuple[str, ...], Path] = {}

    def program(self, defines: tuple[str, ...]) -> Path:
        if defines in self.programs:
            return self.programs[defines]
        directory = self.directory / (''.join(defines).replace('-D', '_') or 'plain')
        directory.mkdir()
        dispatch = ''.join(f'    if (strcmp(argv[1], "{name}") == 0) return probe_{name}(variant);\n' for name in PROBES)
        source = directory / 'probes.c'
        source.write_text('#include <assert.h>\n#include <stdlib.h>\n#include <string.h>\n'
                          '#include "' + str(ROOT / 'rt/rt.c') + '"\n'
                          'uint8_t rt_peek(uint16_t address) { return 0; }\n' + SHAPED + ''.join(PROBES.values()) +
                          'int main(int argc, char** argv) {\n    assert(argc == 3);\n    int variant = atoi(argv[2]);\n'
                          + dispatch + '    return 2;\n}\n')
        exe = directory / 'probes'
        subprocess.run(['gcc', '-std=gnu11', '-O1', '-g', '-fsanitize=address,undefined', '-DRT_CHECK_LOCAL_LIFETIMES',
                        '-fno-sanitize-recover=undefined', *defines, str(source), str(ROOT / 'rt/builtins.c'),
                        str(ROOT / 'fix32.c'), '-lm', '-o', str(exe)], check=True, capture_output=True, text=True)
        self.programs[defines] = exe
        return exe

    def run(self, name: str, defines: tuple[str, ...] = (), variant: int = 0):
        run = subprocess.run([str(self.program(defines)), name, str(variant)], capture_output=True, text=True,
                             env=dict(os.environ, ASAN_OPTIONS='verify_asan_link_order=0:detect_leaks=0'))
        assert run.returncode == 0, run.stdout + run.stderr


@pytest.fixture(scope='module')
def probes(tmp_path_factory, runtime: Runtime) -> Probes:
    # the probes check the runtime's allocators under AddressSanitizer, and those change rarely
    if runtime.sanitizers != Sanitizers.ON:
        pytest.skip('the runtime probes run with LBW_ASAN=1')
    return Probes(tmp_path_factory.mktemp('probes'))


HANDLE_SLOTS = '''
static int probe_handle_slots(int variant) {
    handle_slots slots={0};
    for (uint16_t i=0;i<32768;i++) assert(slots_take(&slots,HANDLES_REUSE)==i);
    assert(slots.nonfull==0);
    const uint16_t indices[]={0,31,32,1023,1024,16384,32767};
    for (unsigned i=0;i<7;i++) slots_drop(&slots,indices[i]);
    for (unsigned i=0;i<7;i++) assert(slots_take(&slots,HANDLES_REUSE)==indices[i]);
    assert(slots.live==32768 && slots.nonfull==0);
    slots_reset(&slots);
    return 0;
}
'''


@pytest.mark.xdist_group('runtime_probes')
@pytest.mark.parametrize('defines', [(), ('-DRT_DEBUG_HANDLES',)])
def test_handle_summaries_cross_group_boundaries_and_reuse_freed_slots(probes, defines):
    probes.run('handle_slots', defines)


CONSTANT_STRINGS = '''
static int probe_constant_strings(int variant) {
    static const char text[]="constant";
    static const uint16_t cart_strings_offsets[]={0,8};
    for (unsigned pass=0;pass<3;pass++) {
        uint16_t ids[1];
        rt_register_cart_strs(text,cart_strings_offsets,1,ids);
        assert(ids[0]==RT_CHAR_STRS && rt_str_data(RT_CONST_STR(RT_CHAR_STRS))==(const uint8_t*)text);
        rt_value named=rt_type_name(RT_NIL_V);
        assert(named.tag==RT_STR_PINNED && rt_str_new((const uint8_t*)"nil",3).word==named.word);
        rt_value value=rt_str_new((const uint8_t*)text,8);
        assert(value.idx==RT_CHAR_STRS && value.tag==RT_STR_PINNED);
        rt_decref(value);
        rt_value dynamic=rt_str_new((const uint8_t*)"dynamic",7);
        assert(dynamic.tag==RT_STR_COUNTED);
        rt_decref(dynamic);
        rt_reset();
        assert(rt_debug_strings_used()==0 && string_slots.cap==0 && tables.slots.cap==0);
    }
    return 0;
}
'''


@pytest.mark.xdist_group('runtime_probes')
@pytest.mark.parametrize('defines', [(), ('-DRT_DEBUG_HANDLES',)])
def test_constant_string_ownership_and_handle_reset(probes, defines):
    probes.run('constant_strings', defines)


SHAPED_TABLES = '''
static int probe_shaped_tables(int local) {
    static const uint16_t strings_offsets[]={0,2,4,9};
    static const uint16_t keys[]={RT_CHAR_STRS,RT_CHAR_STRS+1};
    static const uint8_t indices[]={2,1,0,0};
    static const rt_layout layout={.cap=4,.id=1,.n=2,.refs=2,.elements=RT_SLOT_BOXED,.counts={[RT_SLOT_BOXED]=2},.bytes=2*sizeof(rt_value),.handles=2*sizeof(rt_value),.keys=keys,.index=indices};
    uint16_t ids[3];
    rt_register_cart_strs("k0k1extra",strings_offsets,3,ids);
    rt_value initial[]={RT_INT(7),RT_INT(8)};
    rt_table_storage* storage=frame_storage(2);
    rt_value table=shaped(&layout,initial,NULL,0,local ? storage : NULL);
    assert(tab(table)->parts.arr==NULL && tab(table)->parts.hash==NULL);
    rt_rawset(table,RT_CONST_STR(RT_CHAR_STRS+2),RT_NIL_V);
    assert(tab(table)->parts.arr==NULL && tab(table)->parts.hash==NULL);
    rt_rawset(table,RT_INT(1),RT_INT(21));
    rt_rawset(table,RT_CONST_STR(RT_CHAR_STRS+2),RT_INT(9));
    assert(rt_rawlen(table)==1);
    assert(rt_get(table,RT_CONST_STR(RT_CHAR_STRS)).num.i==7 && rt_get(table,RT_CONST_STR(RT_CHAR_STRS+2)).num.i==9);
    rt_setindex(table,RT_CONST_STR(RT_CHAR_STRS),RT_INT(10));
    rt_setindex(table,RT_CONST_STR(RT_CHAR_STRS+2),RT_INT(12));
    assert(rt_checked_values(table,&layout)[0].num.i==10);
    int count=0,total=0;
    rt_value key=RT_NIL_V,value=RT_NIL_V;
    while(rt_next(table,key,&key,&value)) {count++;total+=value.num.i;}
    assert(count==4 && total==51);
    rt_release(&key); rt_release(&value);
    rt_rawset(table,RT_CONST_STR(RT_CHAR_STRS+2),RT_NIL_V);
    assert(rt_get(table,RT_CONST_STR(RT_CHAR_STRS+2)).tag==RT_NIL);
    rt_decref(table);
    assert(storage->refs==0 && rt_debug_tables_used()==0);
    rt_reset();
    return 0;
}
'''


@pytest.mark.xdist_group('runtime_probes')
@pytest.mark.parametrize('local', [False, True])
def test_shaped_tables_keep_fields_arrays_and_hash_entries_together(probes, local):
    probes.run('shaped_tables', variant=int(local))


SHAPED_RELEASE = '''
static int probe_shaped_release(int local) {
    static const uint16_t strings_offsets[]={0,2,4,10};
    static const uint16_t keys[]={RT_CHAR_STRS,RT_CHAR_STRS+1};
    static const uint8_t indices[]={2,1,0,0};
    static const rt_layout layout={.cap=4,.id=1,.n=2,.refs=2,.elements=RT_SLOT_BOXED,.counts={[RT_SLOT_BOXED]=2},.bytes=2*sizeof(rt_value),.handles=2*sizeof(rt_value),.keys=keys,.index=indices};
    uint16_t ids[3];
    rt_register_cart_strs("k0k1pinned",strings_offsets,3,ids);
    for (unsigned mode=0;mode<3;mode++) {
        rt_value initial[]={RT_INT(7),RT_CONST_STR(RT_CHAR_STRS+2)};
        rt_table_storage* storage=frame_storage(2);
        const uint8_t checked[]={1};
        rt_value table=shaped(&layout,initial,checked,1,local ? storage : NULL);
        assert(tab(table)->release==0 && tab(table)->parts.arr==NULL && tab(table)->parts.hash==NULL);
        rt_value meta=rt_table_new(0,0);
        rt_setmetatable(table,meta);
        rt_decref(meta);
        if (mode) {
            rt_value child=rt_table_new(0,0);
            rt_value text=rt_str_new((const uint8_t*)"dynamic",7);
            rt_rawset(table,RT_CONST_STR(RT_CHAR_STRS),child);
            rt_rawset(table,RT_CONST_STR(RT_CHAR_STRS+1),text);
            rt_decref(child);
            rt_decref(text);
            assert(tab(table)->release==3);
            if (mode==2) {
                rt_rawset(table,RT_CONST_STR(RT_CHAR_STRS),RT_INT(9));
                rt_rawset(table,RT_CONST_STR(RT_CHAR_STRS+1),RT_CONST_STR(RT_CHAR_STRS+2));
            }
        }
        rt_decref(table);
        assert(storage->refs==0 && rt_debug_tables_used()==0);
        assert(rt_debug_strings_used()==3);
    }
    rt_reset();
    return 0;
}
'''


@pytest.mark.xdist_group('runtime_probes')
@pytest.mark.parametrize('local', [False, True])
def test_shaped_table_release_handles_scalar_pinned_and_mutated_fields(probes, local):
    probes.run('shaped_release', variant=int(local))


LOCAL_VALUES = '''
static rt_value local_values_read_x(rt_value table) {
    assert(rt_is_table(table));
    return rt_get(table,RT_CONST_STR(RT_CHAR_STRS));
}
static int probe_local_values(int variant) {
    static const uint16_t strings_offsets[]={0,2,4};
    static const uint16_t keys[]={RT_CHAR_STRS,RT_CHAR_STRS+1};
    static const uint8_t indices[]={2,1,0,0};
    static const rt_layout layout={.cap=4,.id=1,.n=2,.refs=2,.elements=RT_SLOT_BOXED,.counts={[RT_SLOT_BOXED]=2},.bytes=2*sizeof(rt_value),.handles=2*sizeof(rt_value),.keys=keys,.index=indices};
    uint16_t ids[2];
    rt_register_cart_strs("k0k1",strings_offsets,2,ids);
    rt_value initial[]={RT_INT(7),RT_INT(8)};
    rt_table_storage* storage=frame_storage(2);
    for (unsigned i=0;i<40000;i++) {
        rt_value table=shaped(&layout,initial,NULL,0,storage);
        assert(table.tag==RT_LOCAL_TAB && table.local==storage);
        assert(tables.slots.cap==0 && table_hot_cap==0 && table_chunk_count==0);
        assert(local_values_read_x(table).num.i==7 && strcmp(rt_typename(table),"table")==0);
        rt_value alias=RT_NIL_V;
        rt_store(&alias,table);
        assert(storage->refs==2 && rt_eq_fast(table,alias));
        rt_setindex(alias,RT_CONST_STR(RT_CHAR_STRS),RT_INT(9));
        rt_decref(table);
        assert(storage->refs==1 && local_values_read_x(alias).num.i==9);
        rt_release(&alias);
        assert(storage->refs==0);
    }
    rt_reset();
    return 0;
}
'''


@pytest.mark.xdist_group('runtime_probes')
@pytest.mark.parametrize('defines', [(), ('-DRT_DEBUG_HANDLES',)])
def test_local_table_values_pass_through_generic_calls_without_handles(probes, defines):
    probes.run('local_values', defines)


ABANDONED_SIDECARS = '''
static void abandoned_sidecars_frame(const rt_layout* layout) {
    rt_value initial[]={RT_INT(7),RT_INT(8)};
    rt_table_storage* storage=frame_storage(2);
    rt_value table=shaped(layout,initial,NULL,0,storage);
    rt_value child=rt_table_new(0,0);
    rt_rawset(table,RT_INT(1),child);
    rt_rawset(table,RT_CONST_STR(RT_CHAR_STRS+2),child);
    rt_decref(child);
    assert(tab(table)->parts.hash!=NULL);
}
static int probe_abandoned_sidecars(int variant) {
    static const uint16_t strings_offsets[]={0,2,4,9};
    static const uint16_t keys[]={RT_CHAR_STRS,RT_CHAR_STRS+1};
    static const uint8_t indices[]={2,1,0,0};
    static const rt_layout layout={.cap=4,.id=1,.n=2,.refs=2,.elements=RT_SLOT_BOXED,.counts={[RT_SLOT_BOXED]=2},.bytes=2*sizeof(rt_value),.handles=2*sizeof(rt_value),.keys=keys,.index=indices};
    for(unsigned pass=0;pass<3;pass++) {
        uint16_t ids[3];
        rt_register_cart_strs("k0k1extra",strings_offsets,3,ids);
        abandoned_sidecars_frame(&layout);
        rt_reset();
        assert(tables.slots.cap==0);
    }
    return 0;
}
'''


@pytest.mark.xdist_group('runtime_probes')
def test_reset_reclaims_local_sidecars_after_their_frame_is_abandoned(probes):
    probes.run('abandoned_sidecars')


LOCAL_ARRAYS = '''
static void local_arrays_frame(rt_value child, unsigned grow) {
    rt_table_storage* storage=frame_storage(2);
    rt_value table=RT_NIL_V;
    rt_value* slots=rt_array_begin(2,RT_SLOT_BOXED,RT_COUNTING_MAYBE,storage,RT_FRAME_COUNTED,&table);
    slots[0]=RT_INT(7);
    slots[1]=child;
    rt_incref(child);
    assert(table.tag==RT_LOCAL_TAB && (tab(table)->flags & RT_TABLE_STORAGE_ARRAY) && rt_rawlen(table)==2);
    assert(rt_get_num(table,2<<16).idx==child.idx && rt_get_num(table,3<<16).tag==RT_NIL);
    if (grow) {
        // past the storage's two elements, then into a hash part
        rt_rawset(table,RT_INT(3),child);
        assert(!(tab(table)->flags & RT_TABLE_STORAGE_ARRAY) && rt_rawlen(table)==3);
        assert(rt_get_num(table,1<<16).num.i==7 && rt_get_num(table,3<<16).idx==child.idx);
        rt_rawset(table,RT_CONST_STR(RT_CHAR_STRS),child);
    }
    if (grow==2) return;
    rt_decref(table);
    assert(storage->refs==0);
}
static int probe_local_arrays(int grow) {
    static const uint16_t strings_offsets[]={0,5};
    uint16_t ids[1];
    rt_register_cart_strs("extra",strings_offsets,1,ids);
    rt_value child=rt_table_new(0,0);
    local_arrays_frame(child,grow);
    if (grow==2) {
        // the frame was abandoned the way an error unwinds one
        rt_reset();
        assert(tables.slots.cap==0);
        return 0;
    }
    assert(table_refs[child.idx]==1);
    rt_decref(child);
    assert(rt_debug_tables_used()==0);
    rt_reset();
    return 0;
}
'''


@pytest.mark.xdist_group('runtime_probes')
@pytest.mark.parametrize('grow', [0, 1, 2])
def test_local_arrays_keep_their_elements_in_storage_until_they_outgrow_it(probes, grow):
    probes.run('local_arrays', variant=grow)


PROBES = {'handle_slots': HANDLE_SLOTS, 'constant_strings': CONSTANT_STRINGS, 'shaped_tables': SHAPED_TABLES,
          'shaped_release': SHAPED_RELEASE, 'local_values': LOCAL_VALUES, 'abandoned_sidecars': ABANDONED_SIDECARS,
          'local_arrays': LOCAL_ARRAYS}


def test_coroutine_scratch_preserves_parent_state_across_nested_suspensions(tmp_path, run_cart):
    run = run_cart('''
    function part(n) local added=yield(n) return n+added end
    function worker()
        local a=part(1)+part(2)
        for i=1,2 do a=a+part(i+2) end
        return a
    end
    function main()
        local co=cocreate(worker)
        local ok,value=coresume(co)
        printh(value)
        for i=1,4 do ok,value=coresume(co,10) printh(value) end
        return 0
    end
    ''', tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['1', '2', '3', '4', '50']


def test_a_coroutine_suspends_through_functions_it_calls_by_value(tmp_path, run_cart):
    run = run_cart('''
    steps={wait=function(n) local added=yield(n) return n+added end}
    function method_wait(self, n) return steps.wait(n) end
    function worker()
        local w=steps.wait
        local o={wait=method_wait}
        return w(1)+o:wait(2)
    end
    function main()
        local co=cocreate(worker)
        local ok,value=coresume(co)
        printh(value)
        for i=1,2 do ok,value=coresume(co,10) printh(value) end
        return 0
    end
    ''', tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['1', '2', '23']


def test_sequential_coroutine_scratch_does_not_grow_with_statement_count(tmp_path, runtime):
    source = 'function worker() local n=0\n' + '\n'.join('n=n+flr(n)' for _ in range(100)) + '''
        yield(n)
    end
    function main() local co=cocreate(worker) coresume(co) return 0 end
    '''
    tree = parse(source)
    resolution = resolve(tree)
    cart = CartGen(tree, resolution, builtins_from(EVALUATOR, []), [], 'memory.lua', True)
    generated = cart.generate('cart_exports')
    worker = next(info for info in resolution.functions.values() if info.node.name == 'worker')
    frame = cart.function_name(worker) + '_frame'
    c = tmp_path / 'cart.c'
    c.write_text(generated + '\n_Static_assert(sizeof(' + frame + ') < 256, "coroutine scratch grew with statements");\n')
    run = runtime.run(runtime.build([c, runtime.runners[Runner.MAIN]], tmp_path / 'cart'))
    assert run.returncode == 0, run.stdout + run.stderr


def test_positional_tables_built_in_place_read_write_grow_and_trim(tmp_path, run_cart):
    run = run_cart('''
    function maybe(n) if n>1 then return n end end
    function main()
        local a={1,maybe(1),3}
        local b={1,2,maybe(1)}
        local c={10,20}
        add(c,30) c.name="c" c[5]=50
        local proxy=setmetatable({7},{__index=function(t,k) return k*100 end})
        printh(#a.." "..#b.." "..#c.." "..c[3].." "..c[5].." "..c.name)
        printh(proxy[1].." "..proxy[2])
        local sum=0
        for v in all(c) do sum+=v end
        printh(sum)
        return 0
    end
    ''', tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['3 2 3 30 50 c', '7 200', '60']


def test_number_keys_write_present_elements_and_leave_the_rest_to_the_full_write(tmp_path, run_cart):
    run = run_cart('''
    function main()
        local log={}
        local t=setmetatable({1,2,3},{__newindex=function(t,k,v) add(log,k) rawset(t,k,v) end})
        for i=1,3 do t[i]=t[i]*10 end
        t[4]=40 t[0.5]=5
        t[3]=nil
        local s={1,2,3,4}
        for i=4,3,-1 do s[i]=nil end
        printh(t[1].." "..t[2].." "..t[4].." "..t[0.5].." "..#log.." "..log[1].." "..log[2].." "..#s)
        return 0
    end
    ''', tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['10 20 40 5 2 4 0.5 2']


def test_string_locals_built_by_appending_read_like_strings_at_every_point(tmp_path, run_cart):
    run = run_cart('''
    function title(e)
        local n,up="",true
        for i=1,#e do
            local c=sub(e,i,i)
            local o=ord(c)
            if o>=97 and o<=122 and up then c=chr(o-32) end
            n=n..c
            up=c==" "
        end
        return n
    end
    function codes(t)
        local s=""
        for i=1,#t do s..=chr(t[i]) end
        return s
    end
    local at=0
    function read() at+=1 return 64+at end
    function readstr(n)
        local s=""
        for i=1,n do s..=chr(read()) end
        return s
    end
    function seen()
        local s,log="x",{}
        for i=1,3 do
            add(log,s)
            s,s2=s..i,s
            add(log,s2)
        end
        return s.."|"..log[1]..log[2]..log[3]..log[4]..log[5]..log[6]
    end
    function doubled()
        local s="ab"
        for i=1,6 do s=s..s end
        return #s.." "..sub(s,1,5)
    end
    function restarts()
        local s,out="",{}
        for i=1,40 do
            s..="."..i
            if i%10==0 then add(out,s) s="" end
        end
        return #out[1].." "..#out[4].." "..out[1]
    end
    local co=cocreate(function()
        local s=""
        for i=1,30 do s..=chr(97+i%26) yield() end
        return s
    end)
    function main()
        printh(title("the old library of babel"))
        printh(codes({104,105,256+33}))
        printh(readstr(20))
        printh(seen())
        printh(doubled())
        printh(restarts())
        local ok,s
        repeat ok,s=coresume(co) until costatus(co)=="dead"
        printh(s)
        return 0
    end
    ''', tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == [
        'The Old Library Of Babel',
        'hi!',
        'ABCDEFGHIJKLMNOPQRST',
        'x123|xxx1x1x12x12',
        '128 ababa',
        '21 30 .1.2.3.4.5.6.7.8.9.10',
        'bcdefghijklmnopqrstuvwxyzabcde',
    ]
