"""setmetatable on a table just built, which has no metatable yet and which nothing else can see, puts the metatable
straight in, as rt_setmetatable would after its checks."""
import re

from conftest import EVALUATOR
from lbw.compile import compile_source
from test_lbw_ownership import function_body
from test_lbw_table_parts import run_probe

VECTORS = '''
tvec={__add=function(a,b) return vec(a[1]+b[1],a[2]+b[2]) end}
other={}
function vec(x,y)
    local v={x or 0,y or 0}
    setmetatable(v,tvec)
    return v
end
function retag(v)
    setmetatable(v,other)
    return v
end
function twice(x)
    local v=setmetatable({x},tvec)
    setmetatable(v,other)
    return v
end
function main()
    local a=vec(1,2)+vec(3,4)
    printh(a[1].." "..a[2].." "..tostr(getmetatable(a)==tvec))
    printh(tostr(getmetatable(retag(a))==other).." "..tostr(getmetatable(twice(5))==other))
    return 0
end
'''


def test_a_table_just_built_gets_its_first_metatable_stored_and_others_go_through_setmetatable(tmp_path, run_cart):
    generated = compile_source(EVALUATOR, VECTORS, test_hooks=True)
    vec, retag, twice = (function_body(generated, name) for name in ("vec", "retag", "twice"))
    assert re.search(r"rt_meta_put\(rt_(heap_)?table_of\(&TV, ", vec) and "rt_setmetatable" not in vec, vec
    # a parameter's table may have one already, as may a table after its first
    assert "rt_setmetatable(" in retag and "rt_meta_put" not in retag, retag
    assert twice.count("rt_meta_put(") == 1 and twice.count("rt_setmetatable(") == 1, twice
    run = run_cart(VECTORS, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ["4 6 true", "true true"]


# the store leaves a table as rt_setmetatable leaves it, with the metatable's reference taken the same way, for a
# counted metatable and a pinned one
def test_storing_a_first_metatable_leaves_the_table_as_setmetatable_does(tmp_path, runtime):
    run_probe(tmp_path, runtime, r"""
    strings(1);
    const rt_layout* layouts[] = {NULL};
    rt_register_tables(&view, layouts, 1, 1);
    rt_value pinned_meta = rt_table_new(0, 0);
    rt_pin_table(&pinned_meta, 0);
    rt_value counted_meta = rt_table_new(0, 0);
    rt_value metas[] = {counted_meta, pinned_meta, RT_NIL_V};
    for (int m = 0; m < 3; m++) {
        rt_value set = rt_table_new(2, 0), put = rt_table_new(2, 0);
        uint16_t before = counted_meta.tag == RT_TAB ? table_refs[counted_meta.idx] : 0;
        rt_setmetatable(set, metas[m]);
        uint16_t after_set = table_refs[counted_meta.idx];
        rt_meta_put(tab(put), metas[m]);
        uint16_t after_put = table_refs[counted_meta.idx];
        assert(after_put - after_set == after_set - before);
        assert(tab(set)->meta == tab(put)->meta && tab(set)->flags == tab(put)->flags);
        assert(memcmp(tab(set), tab(put), offsetof(rt_table, parts)) == 0);
        rt_decref(set);
        rt_decref(put);
        assert(table_refs[counted_meta.idx] == before);
    }
    rt_decref(counted_meta);
    """)
