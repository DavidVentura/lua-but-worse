import os
import subprocess

import pytest

from lbw.codegen import CartGen
from lbw.compile import builtins_from
from lbw.parser import parse
from lbw.resolve import resolve
from test_lbw_cases import ROOT, RUNTIME, RUNNER, run_cart


# a shaped table built the way compiled carts build one
SHAPED = '''
static rt_value shaped(const rt_layout* layout, const rt_value* values, const uint8_t* checked, uint8_t nchecked,
                       rt_table_storage* storage) {
    rt_value table = RT_NIL_V;
    rt_value* fields = rt_shape_begin(layout, storage, &table);
    for (uint16_t i = 0; i < layout->n; i++) fields[i] = values[i];
    if (nchecked) rt_shape_refs(table, checked, nchecked);
    return table;
}
'''


def runtime_probe(code, tmp_path, defines=()):
    source = tmp_path / 'probe.c'
    source.write_text('#include <assert.h>\n#include "' + str(ROOT / 'rt/rt.c') + '"\n'
                      'uint8_t rt_peek(uint16_t address) { return 0; }\n' + SHAPED + code)
    exe = tmp_path / 'probe'
    subprocess.run(['gcc', '-std=gnu11', '-O1', '-g', '-fsanitize=address,undefined',
                    '-fno-sanitize-recover=undefined', *defines, str(source), str(ROOT / 'rt/builtins.c'),
                    str(ROOT / 'fix32.c'), '-lm', '-o', str(exe)], check=True, capture_output=True, text=True)
    run = subprocess.run([str(exe)], capture_output=True, text=True,
                         env=dict(os.environ, ASAN_OPTIONS='verify_asan_link_order=0:detect_leaks=0'))
    assert run.returncode == 0, run.stdout + run.stderr


@pytest.mark.parametrize('defines', [(), ('-DRT_DEBUG_HANDLES',)])
def test_handle_summaries_cross_group_boundaries_and_reuse_freed_slots(tmp_path, defines):
    runtime_probe('''
    int main(void) {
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
    ''', tmp_path, defines)


@pytest.mark.parametrize('defines', [(), ('-DRT_DEBUG_HANDLES',)])
def test_constant_string_ownership_and_handle_reset(tmp_path, defines):
    runtime_probe('''
    static const char text[]="constant";
    static const rt_const_str cart_strings[]={{text,8}};
    int main(void) {
        for (unsigned pass=0;pass<3;pass++) {
            uint16_t ids[1];
            rt_register_cart_strs(cart_strings,1,ids);
            assert(ids[0]==0 && rt_str_data(RT_STR_V(0))==(const uint8_t*)text);
            char transient[]="temporary";
            const rt_const_str strings[]={{transient,9}};
            rt_register_const_strs(strings,1,ids);
            transient[0]='!';
            assert(memcmp(rt_str_data(RT_STR_V(ids[0])),"temporary",9)==0);
            rt_value value=rt_str_new((const uint8_t*)text,8);
            assert(value.idx==0);
            rt_decref(value);
            rt_value dynamic=rt_str_new((const uint8_t*)"dynamic",7);
            rt_decref(dynamic);
            rt_reset();
            assert(rt_debug_strings_used()==0 && string_slots.cap==0 && tables.slots.cap==0);
        }
        return 0;
    }
    ''', tmp_path, defines)


@pytest.mark.parametrize('local', [False, True])
def test_shaped_tables_keep_fields_arrays_and_hash_entries_together(tmp_path, local):
    runtime_probe('''
    static const rt_const_str strings[]={{"x",1},{"y",1},{"extra",5}};
    static const uint16_t keys[]={0,1};
    static const uint8_t indices[]={1,2,0,0};
    static const rt_layout layout={4,0x8001,2,keys,indices};
    int main(void) {
        uint16_t ids[3];
        rt_register_cart_strs(strings,3,ids);
        rt_value initial[]={RT_INT(7),RT_INT(8)},fields[2];
        rt_table_storage storage={.fields=fields,.capacity=2};
        rt_value table=''' + ('shaped(&layout,initial,NULL,0,&storage)' if local
                             else 'shaped(&layout,initial,NULL,0,NULL)') + ''';
        assert(tab(table)->shaped.extra==NULL);
        rt_rawset(table,RT_STR_V(2),RT_NIL_V);
        assert(tab(table)->shaped.extra==NULL);
        rt_rawset(table,RT_INT(1),RT_INT(21));
        rt_rawset(table,RT_STR_V(2),RT_INT(9));
        assert(rt_rawlen(table)==1);
        rt_icache sites[]={{.key=0},{.key=2}};
        rt_register_sites(sites);
        assert(rt_get_site(table,0).num.i==7 && rt_get_site(table,1).num.i==9);
        rt_setindex_site(table,0,RT_INT(10));
        rt_setindex_site(table,1,RT_INT(12));
        assert(rt_get_field(table,&layout,0).num.i==10);
        int count=0,total=0;
        rt_value key=RT_NIL_V,value=RT_NIL_V;
        while(rt_next(table,key,&key,&value)) {count++;total+=value.num.i;}
        assert(count==4 && total==51);
        rt_release(&key); rt_release(&value);
        rt_rawset(table,RT_STR_V(2),RT_NIL_V);
        assert(rt_get_site(table,1).tag==RT_NIL);
        rt_decref(table);
        assert(storage.table.tag==RT_NIL && rt_debug_tables_used()==0);
        rt_reset();
        return 0;
    }
    ''', tmp_path)


@pytest.mark.parametrize('local', [False, True])
def test_shaped_table_release_handles_scalar_pinned_and_mutated_fields(tmp_path, local):
    runtime_probe('''
    static const rt_const_str strings[]={{"x",1},{"y",1},{"pinned",6}};
    static const uint16_t keys[]={0,1};
    static const uint8_t indices[]={1,2,0,0};
    static const rt_layout layout={4,0x8001,2,keys,indices};
    int main(void) {
        uint16_t ids[3];
        rt_register_cart_strs(strings,3,ids);
        for (unsigned mode=0;mode<3;mode++) {
            rt_value initial[]={RT_INT(7),RT_STR_V(2)},fields[2];
            rt_table_storage storage={.fields=fields,.capacity=2};
            const uint8_t checked[]={1};
            rt_value table=''' + ('shaped(&layout,initial,checked,1,&storage)' if local
                                 else 'shaped(&layout,initial,checked,1,NULL)') + ''';
            assert(tab(table)->shaped.release_slots==0 && tab(table)->shaped.extra==NULL);
            rt_value meta=rt_table_new(0,0);
            rt_setmetatable(table,meta);
            rt_decref(meta);
            if (mode) {
                rt_value child=rt_table_new(0,0);
                rt_value text=rt_str_new((const uint8_t*)"dynamic",7);
                rt_rawset(table,RT_STR_V(0),child);
                rt_rawset(table,RT_STR_V(1),text);
                rt_decref(child);
                rt_decref(text);
                assert(tab(table)->shaped.release_slots==3);
                if (mode==2) {
                    rt_rawset(table,RT_STR_V(0),RT_INT(9));
                    rt_rawset(table,RT_STR_V(1),RT_STR_V(2));
                }
            }
            rt_decref(table);
            assert(storage.table.tag==RT_NIL && rt_debug_tables_used()==0);
            assert(rt_debug_strings_used()==3);
        }
        rt_reset();
        return 0;
    }
    ''', tmp_path)


@pytest.mark.parametrize('defines', [(), ('-DRT_DEBUG_HANDLES',)])
def test_local_table_values_pass_through_generic_calls_without_handles(tmp_path, defines):
    runtime_probe('''
    static const rt_const_str strings[]={{"x",1},{"y",1}};
    static const uint16_t keys[]={0,1};
    static const uint8_t indices[]={1,2,0,0};
    static const rt_layout layout={4,0x8001,2,keys,indices};
    static rt_value read_x(rt_value table) {
        assert(rt_is_table(table));
        return rt_get_site(table,0);
    }
    int main(void) {
        uint16_t ids[2];
        rt_register_cart_strs(strings,2,ids);
        rt_icache sites[]={{.key=0}};
        rt_register_sites(sites);
        rt_value fields[2],initial[]={RT_INT(7),RT_INT(8)};
        rt_table_storage storage={.fields=fields,.capacity=2};
        for (unsigned i=0;i<40000;i++) {
            rt_value table=shaped(&layout,initial,NULL,0,&storage);
            assert(table.tag==RT_LOCAL_TAB && table.local==&storage);
            assert(tables.slots.cap==0 && table_hot_cap==0 && table_chunk_count==0);
            assert(read_x(table).num.i==7 && strcmp(rt_typename(table),"table")==0);
            rt_value alias=RT_NIL_V;
            rt_store(&alias,table);
            assert(storage.refs==2 && rt_eq_fast(table,alias));
            rt_setindex_site(alias,0,RT_INT(9));
            rt_decref(table);
            assert(storage.refs==1 && read_x(alias).num.i==9);
            rt_release(&alias);
            assert(storage.refs==0 && storage.table.tag==RT_NIL);
        }
        rt_reset();
        return 0;
    }
    ''', tmp_path, defines)


def test_reset_reclaims_local_sidecars_after_their_frame_is_abandoned(tmp_path):
    runtime_probe('''
    static const rt_const_str strings[]={{"x",1},{"y",1},{"extra",5}};
    static const uint16_t keys[]={0,1};
    static const uint8_t indices[]={1,2,0,0};
    static const rt_layout layout={4,0x8001,2,keys,indices};
    static void abandon(void) {
        rt_value fields[2],initial[]={RT_INT(7),RT_INT(8)};
        rt_table_storage storage={.fields=fields,.capacity=2};
        rt_value table=shaped(&layout,initial,NULL,0,&storage);
        rt_value child=rt_table_new(0,0);
        rt_rawset(table,RT_INT(1),child);
        rt_rawset(table,RT_STR_V(2),child);
        rt_decref(child);
        assert(local_parts!=NULL);
    }
    int main(void) {
        for(unsigned pass=0;pass<3;pass++) {
            uint16_t ids[3];
            rt_register_cart_strs(strings,3,ids);
            abandon();
            rt_reset();
            assert(local_parts==NULL && tables.slots.cap==0);
        }
        return 0;
    }
    ''', tmp_path)


def test_coroutine_scratch_preserves_parent_state_across_nested_suspensions(tmp_path):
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


def test_sequential_coroutine_scratch_does_not_grow_with_statement_count(tmp_path):
    source = 'function worker() local n=0\n' + '\n'.join('n=n+flr(n)' for _ in range(100)) + '''
        yield(n)
    end
    function main() local co=cocreate(worker) coresume(co) return 0 end
    '''
    tree = parse(source)
    resolution = resolve(tree)
    cart = CartGen(tree, resolution, builtins_from([]), [], 'memory.lua', True)
    generated = cart.generate('cart_exports')
    worker = next(info for info in resolution.functions.values() if info.node.name == 'worker')
    frame = cart.function_name(worker) + '_frame'
    c = tmp_path / 'cart.c'
    c.write_text(generated + '\n_Static_assert(sizeof(' + frame + ') < 256, "coroutine scratch grew with statements");\n')
    exe = tmp_path / 'cart'
    subprocess.run(['gcc', '-std=gnu11', '-O0', '-g', '-fsanitize=address,undefined', f'-I{ROOT / "rt"}',
                    str(c), str(RUNNER), *map(str, RUNTIME), '-lm', '-o', str(exe)],
                   check=True, capture_output=True, text=True)
    run = subprocess.run([str(exe)], capture_output=True, text=True,
                         env=dict(os.environ, ASAN_OPTIONS='verify_asan_link_order=0:detect_leaks=0'))
    assert run.returncode == 0, run.stdout + run.stderr
