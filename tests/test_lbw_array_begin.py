"""An array part's buffer is left as the pool had it: its length covers only elements written, which a constructor
makes sure of by working out every element, and converting those whose conversion can fail, before it begins."""
import re

from conftest import EVALUATOR
from lbw.c import KindChecks
from lbw.compile import compile_source
from test_lbw_ownership import function_body
from test_lbw_table_parts import run_probe


def test_an_array_part_is_not_cleared_when_it_is_made_or_grown(tmp_path, runtime):
    run_probe(tmp_path, runtime, r"""
    strings(1);
    const rt_layout* layouts[] = {NULL};
    rt_register_tables(&view, layouts, 1, 0);
    rt_value first = RT_NIL_V;
    int32_t* written = rt_array_new(8, RT_SLOT_NUMBER, RT_COUNTING_NEVER, &first);
    for (int i = 0; i < 8; i++) written[i] = 0x55555555;
    rt_decref(first);
    // the next array of that size gets the same buffer back from the pool, with what it held
    rt_value next = RT_NIL_V;
    int32_t* again = rt_array_new(8, RT_SLOT_NUMBER, RT_COUNTING_NEVER, &next);
    assert(again == written && again[7] == 0x55555555);
    rt_decref(next);
    rt_value typed = rt_table_new_typed(8, 0, RT_SLOT_NUMBER, RT_COUNTING_NEVER);
    assert(tab(typed)->parts.arr == written && written[7] == 0x55555555 && tab(typed)->parts.arr_len == 0);
    // growing copies the elements there are, and leaves the rest of the new buffer as it was
    rt_set_element_number(typed, 1 << 16, 7 << 16);
    rt_reserve_elements(typed, 64);
    assert(tab(typed)->parts.arr_len == 1 && ((int32_t*)tab(typed)->parts.arr)[0] == 7 << 16);
    rt_decref(typed);
    assert(rt_debug_tables_used() == 0);
    """)


CONVERTED = '''
function main()
    for i=0,2 do
        local name = i > 0 and "n"..i or nil
        local t = {"a"..i, name, "c"..i}
        printh(t[1]..tostr(t[2])..t[3])
        names = t
    end
    return 0
end
'''


# a conversion that fails stops the cart while the table is half built, which it would then free over elements
# never written: a handle the table counts is converted before the array part begins
def test_an_array_of_counted_handles_converts_its_elements_before_it_begins(tmp_path, run_cart):
    for checks in (KindChecks.TRUSTED, KindChecks.CHECKED):
        main = function_body(compile_source(EVALUATOR, CONVERTED, test_hooks=True, kind_checks=checks), "main")
        begin = re.search(r"rt_array_(?:new|begin)\(3, RT_SLOT_STRING", main)
        assert begin and "rt_shape_handle(" in main, main
        assert main.rindex("rt_shape_handle(") < begin.start(), main
    run = run_cart(CONVERTED, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ["a0[nil]c0", "a1n1c1", "a2n2c2"]
