"""Pinned strings and closures, which a value's tag tells apart from counted ones: every value of an object has the
one tag, however the value was made, so equality, table keys and typed slots see one object."""
from pathlib import Path

from test_lbw_runtime_limits import run_c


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
