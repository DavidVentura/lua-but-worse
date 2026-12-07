"""Every table keeps its layout's slots and, in the same struct, the parts holding its integer keys and every key its
layout lacks: driven from C with the runtime's own source included, so the test can see the parts and counts."""
import subprocess

import pytest

PRELUDE = r'''
#include <assert.h>
#include <stdio.h>
#include "rt.c"
uint8_t rt_peek(uint16_t addr) { (void)addr; return 0; }
static rt_tables_view view;
static rt_arena ARENA;
// storage in the frame arena, which the runtime forgets on a reset
static rt_table_storage* frame_storage(uint16_t n) {
    if (frame_arena == NULL) rt_register_arena(&ARENA);
    return (rt_table_storage*)rt_arena_take(&ARENA, RT_STORAGE_BYTES(n));
}
// a layout of n boxed slots keyed by the cart's strings 0..n-1
static rt_layout boxed_layout(uint8_t n, uint16_t* keys, uint8_t* index, uint16_t cap) {
    for (uint8_t i = 0; i < n; i++) keys[i] = RT_CHAR_STRS + i;
    memset(index, 0, cap);
    for (uint8_t i = 0; i < n; i++) {
        uint16_t slot = hash_home(RT_CONST_STR(keys[i]), cap);
        while (index[slot]) slot = (slot + 1) & (cap - 1);
        index[slot] = i + 1;
    }
    return (rt_layout){.cap = cap, .id = 1, .n = n, .refs = n, .elements = RT_SLOT_BOXED, .counts = {[RT_SLOT_BOXED] = n},
                       .bytes = n * sizeof(rt_value), .handles = n * sizeof(rt_value), .keys = keys, .index = index};
}
static void strings(uint16_t n) {
    static char bytes[64 * 3 + 1];
    static uint16_t offsets[65], ids[64];
    for (uint16_t i = 0; i < n; i++) {
        offsets[i] = (uint16_t)(i * 3);
        snprintf(bytes + i * 3, 4, "k%02u", i);
    }
    offsets[n] = (uint16_t)(n * 3);
    rt_register_cart_strs(bytes, offsets, n, ids);
}
static rt_value shaped(const rt_layout* layout, rt_table_storage* storage, rt_value value) {
    rt_value table = RT_NIL_V;
    rt_value* fields = rt_shape_begin(layout, storage, RT_FRAME_COUNTED, &table);
    for (uint16_t i = 0; i < layout->n; i++) fields[i] = value;
    uint8_t checked[64];
    for (uint8_t i = 0; i < layout->n; i++) checked[i] = i;
    rt_shape_refs(table, checked, layout->n);
    return table;
}
'''


def run_probe(tmp_path, runtime, body: str) -> str:
    source = tmp_path / "main.c"
    source.write_text(PRELUDE + "int main(void) {\n" + body + "\n    return 0;\n}\n")
    exe = tmp_path / "main"
    objects = [str(o) for o in runtime.objects if o.stem != "rt"]
    subprocess.run([*runtime.compile, str(source), *objects, "-lm", "-o", str(exe)], check=True, capture_output=True,
                   text=True)
    run = runtime.run(exe)
    assert run.returncode == 0, run.stdout + run.stderr
    return run.stdout


def test_a_layout_table_iterates_its_array_then_its_slots_then_its_hash_while_keys_are_cleared(tmp_path, runtime):
    out = run_probe(tmp_path, runtime, r'''
    strings(4);
    static uint16_t keys[2];
    static uint8_t index[4];
    static rt_layout layout;
    layout = boxed_layout(2, keys, index, 4);
    const rt_layout* layouts[] = {NULL, &layout};
    rt_register_tables(&view, layouts, 2, 0);
    rt_value t = shaped(&layout, NULL, RT_INT(5));
    // its key 2 comes before 1
    rt_keep_sizes(t, 0, 4);
    rt_rawset(t, RT_CONST_STR(RT_CHAR_STRS + 3), RT_INT(30));
    rt_rawset(t, RT_INT(2), RT_INT(2));
    rt_rawset(t, RT_INT(1), RT_INT(1));
    rt_rawset(t, RT_NUM_BITS(1 << 15), RT_INT(40));
    assert(tab(t)->layout == 1 && tab(t)->parts.arr_len == 2 && hash_cap(tab(t)) == HASH_MIN_CAP);
    rt_value key = RT_NIL_V, value = RT_NIL_V;
    while (rt_next(t, key, &key, &value)) {
        rt_print_value(key);
        // clearing the key just visited, which Lua allows during a traversal
        rt_rawset(t, key, RT_NIL_V);
    }
    rt_release(&value);
    assert(rt_rawlen(t) == 0 && rt_get(t, RT_CONST_STR(RT_CHAR_STRS)).tag == RT_NIL);
    rt_decref(t);
    assert(rt_debug_tables_used() == 0);
    ''')
    keys = out.split()
    assert keys[:4] == ["1", "2", "k00", "k01"] and sorted(keys[4:]) == ["0.5", "k03"]


@pytest.mark.parametrize("slots, hashed", [(2, 4), (30, 40), (32, 0)],
                         ids=["marked", "past the bits", "every bit a reference"])
def test_release_bits_cover_the_layouts_references_and_then_the_hash_slots(tmp_path, runtime, slots, hashed):
    run_probe(tmp_path, runtime, r'''
    strings(64);
    static uint16_t keys[SLOTS];
    static uint8_t index[64];
    static rt_layout layout;
    layout = boxed_layout(SLOTS, keys, index, 64);
    const rt_layout* layouts[] = {NULL, &layout};
    rt_register_tables(&view, layouts, 2, 0);
    rt_value child = rt_table_new(0, 0);
    rt_value t = shaped(&layout, NULL, child);
    // its integer keys leave holes
    rt_keep_sizes(t, 0, 64);
    for (uint16_t i = 0; i < HASHED; i++) rt_rawset(t, RT_INT(1000 + i), child);
    assert(table_refs[child.idx] == 1 + SLOTS + HASHED);
    rt_decref(t);
    assert(table_refs[child.idx] == 1 && rt_debug_tables_used() == 1);
    rt_decref(child);
    '''.replace("HASHED", str(hashed)).replace("SLOTS", str(slots)))


@pytest.mark.parametrize("abandoned", [False, True])
def test_a_local_array_moves_to_the_pool_when_it_outgrows_its_storage(tmp_path, runtime, abandoned):
    run_probe(tmp_path, runtime, r'''
    strings(1);
    const rt_layout* layouts[] = {NULL};
    rt_register_tables(&view, layouts, 1, 0);
    rt_value child = rt_table_new(0, 0);
    if (frame_arena == NULL) rt_register_arena(&ARENA);
    rt_arena mark = ARENA;
    rt_table_storage* storage = frame_storage(2);
    rt_value t = RT_NIL_V;
    rt_value* elements = rt_array_begin(2, RT_SLOT_BOXED, RT_COUNTING_MAYBE, storage, RT_FRAME_COUNTED, &t);
    elements[0] = RT_INT(7);
    elements[1] = child;
    rt_incref(child);
    assert(t.tag == RT_LOCAL_TAB && (tab(t)->flags & RT_TABLE_STORAGE_ARRAY) && tab(t)->layout == 0);
    rt_rawset(t, RT_CONST_STR(RT_CHAR_STRS), child);
    assert((tab(t)->flags & RT_TABLE_STORAGE_ARRAY) && hash_cap(tab(t)) == HASH_MIN_CAP);
    rt_rawset(t, RT_INT(3), child);
    assert(!(tab(t)->flags & RT_TABLE_STORAGE_ARRAY) && rt_rawlen(t) == 3);
    assert(rt_get_num(t, 1 << 16).num.i == 7 && rt_get_num(t, 3 << 16).idx == child.idx);
    assert(table_refs[child.idx] == 4);
    if (ABANDONED) {
        // the frame was left the way an error leaves one
        rt_reset();
        assert(rt_debug_tables_used() == 0);
        return 0;
    }
    rt_decref(t);
    assert(storage->refs == 0 && table_refs[child.idx] == 1);
    rt_frame_rewind(&ARENA, mark);
    rt_decref(child);
    assert(rt_debug_tables_used() == 0);
    '''.replace("ABANDONED", str(int(abandoned))))


def test_a_table_in_frame_storage_is_a_table_by_its_type_and_reaches_its_storage_by_its_local_bit(tmp_path, runtime):
    out = run_probe(tmp_path, runtime, r'''
    void rt_bi_type(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs);
    strings(1);
    const rt_layout* layouts[] = {NULL};
    rt_register_tables(&view, layouts, 1, 0);
    if (frame_arena == NULL) rt_register_arena(&ARENA);
    rt_arena mark = ARENA;
    rt_table_storage* storage = frame_storage(2);
    rt_value local = RT_NIL_V;
    rt_value* elements = rt_array_begin(2, RT_SLOT_BOXED, RT_COUNTING_MAYBE, storage, RT_FRAME_PLAIN, &local);
    elements[0] = RT_INT(1);
    elements[1] = RT_INT(2);
    rt_value heap = rt_table_new(0, 0);
    assert(rt_type_of(local) == RT_TYPE_TAB && rt_is_table(local) && (local.tag & RT_LOCAL) && local.local == storage);
    assert(rt_type_of(heap) == RT_TYPE_TAB && rt_is_table(heap) && !(heap.tag & RT_LOCAL));
    rt_value name = RT_NIL_V;
    rt_bi_type(&name, 1, &local, 1);
    rt_print_value(name);
    rt_release(&name);
    printf("%s %d\n", rt_typename(local), rt_rawlen(local));
    rt_decref(local);
    rt_decref(heap);
    rt_frame_rewind(&ARENA, mark);
    ''')
    assert out.split() == ["table", "table", "2"]


def run_lifetimes_probe(tmp_path, runtime, body: str, checked: bool) -> subprocess.CompletedProcess:
    source = tmp_path / "main.c"
    source.write_text(PRELUDE + "int main(void) {\n" + body + "\n    return 0;\n}\n")
    exe = tmp_path / ("checked" if checked else "trusted")
    compile = [flag for flag in runtime.compile if flag != "-DRT_CHECK_LOCAL_LIFETIMES"]
    compile += ["-DRT_CHECK_LOCAL_LIFETIMES"] if checked else []
    objects = [str(o) for o in runtime.objects if o.stem != "rt"]
    subprocess.run([*compile, str(source), *objects, "-lm", "-o", str(exe)], check=True, capture_output=True, text=True)
    return runtime.run(exe)


UNRELEASED = r'''
    strings(1);
    static uint16_t keys[1];
    static uint8_t index[4];
    static rt_layout layout;
    layout = boxed_layout(1, keys, index, 4);
    const rt_layout* layouts[] = {NULL, &layout};
    rt_register_tables(&view, layouts, 2, 0);
    if (frame_arena == NULL) rt_register_arena(&ARENA);
    rt_arena mark = ARENA;
    rt_table_storage* storage = frame_storage(1);
    rt_value t = shaped(&layout, storage, RT_INT(1));
    assert(ARENA.top != mark.top);
    (void)t;
    rt_frame_rewind(&ARENA, mark);
    assert(ARENA.top == mark.top && ARENA.end == mark.end);
    printf("rewound\n");
'''


@pytest.mark.parametrize("checked", [False, True], ids=["trusted", "checked"])
def test_a_rewind_only_restores_the_arena_and_a_checked_build_stops_at_a_frame_table_left_unreleased(tmp_path, runtime,
                                                                                                      checked):
    run = run_lifetimes_probe(tmp_path, runtime, UNRELEASED, checked)
    if checked:
        assert run.returncode != 0 and "outlived its frame" in run.stdout + run.stderr
        return
    assert run.returncode == 0 and run.stdout.split() == ["rewound"], run.stdout + run.stderr


def test_a_checked_build_stops_at_a_plain_frame_table_holding_something_to_release(tmp_path, runtime):
    run = run_lifetimes_probe(tmp_path, runtime, r'''
    strings(1);
    const rt_layout* layouts[] = {NULL};
    rt_register_tables(&view, layouts, 1, 0);
    if (frame_arena == NULL) rt_register_arena(&ARENA);
    rt_arena mark = ARENA;
    rt_value t = RT_NIL_V;
    rt_value* elements = rt_array_begin(1, RT_SLOT_BOXED, RT_COUNTING_MAYBE, frame_storage(1), RT_FRAME_PLAIN, &t);
    elements[0] = RT_INT(1);
    rt_value child = rt_table_new(0, 0);
    rt_rawset(t, RT_INT(1), child);
    rt_decref(child);
    rt_decref(t);
    rt_frame_rewind(&ARENA, mark);
    ''', True)
    assert run.returncode != 0 and "proven to hold nothing to release holds a counted element" in run.stdout + run.stderr
