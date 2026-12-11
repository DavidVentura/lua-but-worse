"""Pinned strings, closures and tables, which a value's tag tells apart from counted ones: every value of an object has
the one tag, however the value was made, so equality, table keys and typed slots see one object."""
import re

import pytest
from pathlib import Path

from lbw.compile import compile_source, generated_cart
from conftest import EVALUATOR
from test_lbw_ownership import function_body
from test_lbw_runtime_limits import run_c
from test_lbw_table_parts import run_probe


def run_lua(source: str, tmp_path: Path, run_cart) -> list[str]:
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    return run.stdout.splitlines()


# a string made while the cart runs is the cart's constant when it has the same text, so it finds the constant's
# entries, and a string the cart never wrote is counted wherever it is kept
def test_made_and_constant_strings_are_one_key(tmp_path, run_cart):
    source = '''
    function main()
        local t = {}
        local made = "k" .. "ey"
        t["key"] = 1
        t[made] = (t[made] or 0) + 1
        local fresh = "fr" .. tostr(1 + 1)
        t[fresh] = 5
        local again = "fr" .. tostr(2)
        printh(t["key"])
        printh(t[again])
        printh(made == "key")
        printh(rawequal(fresh, again))
        local n = 0
        for k, v in pairs(t) do
            if k == "key" or k == again then n += v end
        end
        printh(n)
        return 0
    end
    '''
    assert run_lua(source, tmp_path, run_cart) == ["2", "5", "true", "true", "7"]


# a function without upvalues has one pinned closure, and one with upvalues a counted closure each time it is made;
# either is the same key and the same value however it was read back, a typed slot of functions included
def test_pinned_and_counted_closures_are_keys_and_compare_equal(tmp_path, run_cart):
    source = '''
    function static() return 1 end
    function make(n) return function() return n end end
    function main()
        local counted = make(2)
        local holder = {f = static, g = counted}
        holder.f = static
        holder.g = counted
        local keys = {}
        keys[static] = "s"
        keys[counted] = "c"
        printh(keys[holder.f])
        printh(keys[holder.g])
        printh(holder.f == static)
        printh(holder.g == counted)
        printh(rawequal(holder.f, static))
        printh(holder.g == make(2))
        local seen = 0
        for k, v in pairs(keys) do
            if k == static then seen += 1 end
            if k == counted then seen += 10 end
        end
        printh(seen)
        local list = {static, counted}
        printh(list[1] == holder.f and list[2] == holder.g)
        return 0
    end
    '''
    assert run_lua(source, tmp_path, run_cart) == ["s", "c", "true", "true", "true", "false", "11", "true"]


# type(), costatus() and tostr() of what isn't a number give the runtime's own names, pinned with the cart's
# constants, so the cart's equal constants are the same strings
def test_runtime_names_are_the_cart_constants(tmp_path, run_cart):
    source = '''
    function main()
        local co = cocreate(function() yield() end)
        local names = {}
        names[type(co)] = 1
        names[costatus(co)] = 2
        names[tostr(true)] = 3
        names[type(names)] = 4
        printh(names["thread"])
        printh(names["suspended"])
        printh(names["true"])
        printh(names["table"])
        coresume(co)
        coresume(co)
        printh(costatus(co) == "dead")
        return 0
    end
    '''
    assert run_lua(source, tmp_path, run_cart) == ["1", "2", "3", "4", "true"]


def test_a_string_each_context_has_as_a_constant_counts_where_their_shared_code_makes_it(tmp_path, run_cart):
    # each call gives a constant of its own, so neither folds into the one body both run, which makes the strings
    source = '''
    n=0
    function mk(s) n+=1 return {x=s.."z"} end
    p=mk("ab") q=mk("ef")
    function main()
        local x = p.x
        p.x=nil
        q.x=nil
        printh(x)
        printh(n)
        return 0
    end
    '''
    assert run_lua(source, tmp_path, run_cart) == ["abz", "2"]


def test_a_made_string_with_a_constant_s_text_is_the_pinned_constant(tmp_path, run_cart):
    # each call gives a constant of its own, so the split runs in the one body both share, which makes its pieces,
    # and "ab" is a constant too
    source = '''
    names = {"ab", "cd"}
    n=0
    function first(s) n+=1 return split(s)[1] end
    a, z = first("ab,x"), first("zz,y")
    function main()
        local t = {a, z}
        names[1] = nil
        t[1], t[2] = nil, nil
        printh(a) printh(z) printh(names[2])
        return 0
    end
    '''
    cart, _ = generated_cart(EVALUATOR, source)
    assert b"ab" in cart.type_summaries.flow.made_texts and b"ab" not in cart.counted_texts
    assert run_lua(source, tmp_path, run_cart) == ["ab", "zz", "cd"]


def test_runtime_names_and_made_strings_have_their_tags(tmp_path, runtime):
    run = run_c("""
    rt_value named = rt_type_name(RT_INT(1));
    rt_value text = rt_str_new((const uint8_t*)"number", 6);
    rt_value made = rt_str_new((const uint8_t*)"made here", 9);
    rt_value one = rt_str_new((const uint8_t*)"x", 1);
    printf("%d %d %d %d\\n", named.tag == RT_STR_PINNED, text.word == named.word, made.tag == RT_STR_COUNTED,
           one.tag == RT_STR_PINNED);
    rt_decref(made);
    """, tmp_path, runtime)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout == "1 1 1 1\n"


# a value whose tag disagrees with its handle is one the runtime would neither count nor skip right, which a cart
# built with checked kinds stops at
def test_checked_kinds_catch_a_tag_its_handle_disagrees_with(tmp_path, runtime):
    run = run_c("""
    rt_value made = rt_str_new((const uint8_t*)"made here", 9);
    rt_check_kind(made, RT_KIND_STR, "made");
    printf("counted %u\\n", made.idx);
    rt_check_kind((rt_value){.tag = RT_STR_PINNED, .idx = made.idx}, RT_KIND_STR, "forged");
    """, tmp_path, runtime)
    assert run.returncode != 0
    handle = run.stdout.splitlines()[0].split()[1]
    assert run.stdout == f"counted {handle}\nruntime error: forged: a string of handle {handle} whose tag says it is pinned\n"


# what a cart calls to count references or to release a value that may hold one
REFCOUNTING = re.compile(r"\brt_(?:incref|decref|incref_obj|decref_obj|store|store_ref|init|init_ref|release"
                         r"|release_ref)\(")

CLASS = """
cls={}
cls.__index=cls
function cls.get(o) return o.n end
function pass(a,b) return b end
function hold()
    local c=cls
    local d=pass(c,c)
    local o=setmetatable({n=3},d)
    return d,o:get(),getmetatable(o)
end
"""


def pinned_tables(generated: str) -> int:
    return int(re.search(r"rt_register_tables\(&TV, LAYOUTS, [^,]+, (\d+)\);", generated).group(1))


# a table the main chunk builds into a global nothing else is ever assigned lives as long as the cart: reading it,
# passing it, returning it and giving it as a metatable count nothing
def test_a_pinned_global_tables_reads_and_passes_count_no_references(tmp_path, run_cart):
    source = CLASS + """
    function main()
        local d,n,m=hold()
        printh(d==cls)
        printh(n)
        printh(m==cls)
        return 0
    end
    """
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    assert pinned_tables(generated) == 1 and "rt_pin_table(" in generated
    hold = function_body(generated, "hold")
    assert "rt_meta_put" in hold
    assert not REFCOUNTING.findall(hold.split("rt_meta_put")[0]), hold
    assert run_lua(source, tmp_path, run_cart) == ["true", "3", "true"]


# a global given another table later, set to nil, or given a table a function builds on each call doesn't keep the
# one table for good, so its table stays counted; a table freed once nothing holds it shows it was
def test_a_table_that_is_replaced_or_may_be_freed_stays_counted(tmp_path, run_cart):
    replaced = CLASS + """
    function main()
        local d=hold()
        printh(d==cls)
        cls={}
        return 0
    end
    """
    generated = compile_source(EVALUATOR, replaced, test_hooks=True)
    assert pinned_tables(generated) == 0
    assert REFCOUNTING.findall(function_body(generated, "hold"))
    assert run_lua(replaced, tmp_path, run_cart) == ["true"]
    freed = """
    cache={1,2,3}
    function make() return {} end
    made=make()
    function main()
        local before=__internal_debug_tables_used()
        cache=nil
        made=nil
        printh(before-__internal_debug_tables_used())
        return 0
    end
    """
    generated = compile_source(EVALUATOR, freed, test_hooks=True)
    assert pinned_tables(generated) == 0
    assert run_lua(freed, tmp_path, run_cart) == ["2"]


# a table built in a function the main chunk calls once is as pinned as one the main chunk builds, and one built
# by a function called twice isn't (rnd keeps the compiler from building those tables itself)
def test_a_function_called_once_from_the_start_builds_pinned_tables(tmp_path, run_cart):
    source = """
    function setup() kept={x=1} end
    function twice() return {x=2+flr(rnd(0))} end
    setup()
    first=twice()
    second=twice()
    function main()
        printh(kept.x+first.x+second.x)
        return 0
    end
    """
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    assert pinned_tables(generated) == 1
    assert run_lua(source, tmp_path, run_cart) == ["5"]


# a pinned table's handle is below the reserved count, which every reader of a handle alone gives its pinned tag:
# a typed slot, an array of tables and a metatable; counting it does nothing, so it is never freed
def test_a_pinned_tables_handle_reads_back_pinned_and_is_never_freed(tmp_path, runtime):
    run_probe(tmp_path, runtime, r"""
    strings(1);
    const rt_layout* layouts[] = {NULL};
    // the second handle's constructor never runs, which resetting allows
    rt_register_tables(&view, layouts, 1, 2);
    rt_value kept = rt_table_new(0, 0);
    rt_rawset(kept, RT_INT(1), RT_INT(7));
    uint16_t made = kept.idx;
    assert(made >= 2);
    rt_pin_table(&kept, 0);
    assert(kept.tag == RT_TAB_PINNED && kept.idx == 0 && tables.items[made] == NULL);
    assert(rt_get_num(kept, 1 << 16).num.i == 7 && rt_rawlen(kept) == 1);
    for (int i = 0; i < 3; i++) {
        rt_decref(kept);
        rt_decref_obj(kept);
    }
    rt_check_kind(kept, RT_KIND_TAB, "kept");
    rt_value counted = rt_table_new(0, 0);
    uint16_t slots[2] = {(uint16_t)(kept.idx + 1), (uint16_t)(counted.idx + 1)};
    assert(rt_table_at(&view, (rt_value*)slots, 0).word == kept.word);
    assert(rt_table_at(&view, (rt_value*)slots, 2).word == counted.word);
    assert(rt_counted_table_at(&view, (rt_value*)slots, 2).word == counted.word);
    rt_setmetatable(counted, kept);
    assert(rt_getmetatable(counted).word == kept.word && rt_meta_of(&view, counted).word == kept.word);
    rt_decref(counted);
    assert(rt_debug_tables_used() == 2 && tables.items[0] != NULL && rt_rawlen(kept) == 1);
    // a pinned table counts no references, which a leak check mustn't read
    assert(rt_debug_max_refcount() == 0);
    rt_reset();
    """)


# pinning moves a table to its handle, which only a table nothing else holds yet can do
def test_pinning_a_table_something_else_holds_stops_the_cart(tmp_path, runtime):
    run = run_c("""
    rt_tables_view view;
    rt_register_tables(&view, (const rt_layout* const[]){NULL}, 1, 1);
    rt_value t = rt_table_new(0, 0);
    rt_value held = rt_table_new(0, 0);
    rt_rawset(held, RT_INT(1), t);
    rt_pin_table(&t, 0);
    """, tmp_path, runtime)
    assert run.returncode != 0
    assert run.stdout == "runtime error: a table was pinned while something else held it\n"


# the runtime reads an array of tables' handles as counted ones, so lbw keeps an array that may hold a pinned table as
# values, and one that gets one anyway was proven wrong
def test_a_pinned_table_in_an_array_kept_for_tables_stops_the_cart(tmp_path, runtime):
    run = run_c("""
    rt_tables_view view;
    rt_register_tables(&view, (const rt_layout* const[]){NULL}, 1, 1);
    rt_value kept = rt_table_new(0, 0);
    rt_pin_table(&kept, 0);
    rt_value list = RT_NIL_V;
    rt_array_begin(0, RT_SLOT_COUNTED_TABLE, RT_COUNTING_MAYBE, NULL, RT_FRAME_COUNTED, &list);
    rt_set_element_handle(list, 1 << 16, RT_SLOT_COUNTED_TABLE, kept);
    """, tmp_path, runtime)
    assert run.returncode != 0
    assert run.stdout == "runtime error: a pinned table in a place kept for counted ones\n"


# an array that may hold a pinned table keeps its elements as values, which read it back pinned
def test_an_array_that_may_hold_a_pinned_table_keeps_values(tmp_path, run_cart):
    source = """
    k={}
    local l={k,{}}
    function main()
        printh(l[1]==k)
        printh(l[2]==k)
        return 0
    end
    """
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    assert pinned_tables(generated) == 1
    assert "RT_SLOT_COUNTED_TABLE, " not in generated
    assert run_lua(source, tmp_path, run_cart) == ["true", "false"]


PINNED_FIELDS = """
cls={}
function greet() return "hi" end
function wave() return "yo" end
function make(i)
    return {name="a", fn=greet, class=cls, n=i}
end
function main()
    local p=make(flr(rnd(1))+1)
    p.name="b"
    p.fn=wave
    p.class=cls
    local names, fns, classes={"x","y","z"}, {greet,wave}, {cls,cls}
    add(names, p.name)
    printh(p.name..p.fn()..tostr(p.class==cls)..p.n)
    printh(names[4]..#names..fns[2]()..tostr(classes[2]==cls)..#fns..#classes)
    return 0
end
"""


# a field or an array that only ever holds constant strings, closures without upvalues or pinned tables is kept as
# a kind that never counts: a write is a plain store, with no reference to take or release and no release bit to
# mark, and the table's references leave it out
def test_slots_and_elements_of_pinned_objects_store_without_counting(tmp_path, run_cart):
    generated = compile_source(EVALUATOR, PINNED_FIELDS, test_hooks=True)
    assert pinned_tables(generated) == 1
    main = function_body(generated, "main")
    assert main.count("rt_put_handle(") == 3 and "rt_put(" not in main, main
    # the layout of make's table: four slots, of which none is a reference, each handle among its kind's uncounted
    layout = re.search(r"static const rt_layout LAYOUT\d+ = \{\d+, \d+, 4, 0, RT_SLOT_BOXED, RT_COUNTING_MAYBE, "
                       r"\{([\d, ]+)\}, \{([\d, ]+)\}", generated)
    assert layout and layout.group(1) == layout.group(2) == "0, 0, 1, 1, 1, 0, 1, 0", generated
    assert "rt_table_new_typed(0, 0, RT_SLOT_STRING, RT_COUNTING_NEVER)" not in generated
    for kind in ("STRING", "FUNCTION", "TABLE"):
        assert re.search(rf"rt_array_begin\(\d, RT_SLOT_{kind}, RT_COUNTING_NEVER,", generated), kind
    writes = [line for line in main.splitlines() if "rt_put_handle(" in line]
    assert not any(REFCOUNTING.findall(line) or "rt_mark" in line for line in writes), writes
    assert run_lua(PINNED_FIELDS, tmp_path, run_cart) == ["byotrue1", "b4yotrue22"]


# freeing a table reads none of an array part whose elements never count: this one's buffer is missing, which a
# read of its elements would find
@pytest.mark.parametrize("kind, counting", [("NUMBER", "MAYBE"), ("TRUTH", "MAYBE"), ("STRING", "NEVER"),
                                            ("TABLE", "NEVER"), ("FUNCTION", "NEVER")])
def test_an_array_of_what_never_counts_is_not_read_when_its_table_is_freed(tmp_path, runtime, kind, counting):
    run_probe(tmp_path, runtime, r"""
    strings(1);
    const rt_layout* layouts[] = {NULL};
    rt_register_tables(&view, layouts, 1, 0);
    rt_value t = rt_table_new_typed(0, 0, RT_SLOT_KIND, RT_COUNTING_HOW);
    assert(tab(t)->parts.arr == NULL);
    tab(t)->parts.arr_len = 3;
    rt_decref(t);
    assert(rt_debug_tables_used() == 0);
    """.replace("KIND", kind).replace("HOW", counting))
