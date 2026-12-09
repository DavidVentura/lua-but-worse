from functools import partial
import re

import pytest

from lbw.cartfold import Folding
from lbw.compile import compile_source
from lbw.builtin_facts import NUMERIC
from lbw.codegen import NATIVE_BUILTINS, builtin_names, RT_DIR
from test_lbw_cases import ROOT
from conftest import EVALUATOR

# these look at calls of the cart's own functions, which on constants would be worked out at compile time instead
compile_source = partial(compile_source, folding=Folding.BUILTINS)


def inline_symbols() -> set[str]:
    inline = set()
    for header in (RT_DIR / "rt.h", RT_DIR.parent / "fix32.h"):
        inline |= set(re.findall(r"^static inline (?:__attribute__\(\(\w+\)\) )?\w+\*? (\w+)\(", header.read_text(), re.M))
    return inline


# what a cart can call: the runtime's exports, and the inline functions of the headers it compiles in
def reachable_symbols() -> set[str]:
    return set(builtin_names(RT_DIR / "rt.h", "RT_EXPORTS")) | inline_symbols()


# an operation compiled into carts has no exported copy, so a cart can never end up calling the runtime for it
def test_inline_operations_are_not_exported():
    assert set(builtin_names(RT_DIR / "rt.h", "RT_EXPORTS")) & inline_symbols() == set()


def test_numeric_builtin_symbols_are_reachable():
    assert {b.fix32 for b in NUMERIC.values() if b.fix32 is not None} <= reachable_symbols()


def test_numeric_calls_use_primitive_signatures():
    generated = compile_source(EVALUATOR, """
    function scale(x, y) return sqrt(x * x + y * y) end
    function main() local x = scale(rnd(3), 4) return x + sin(x) end
    """, test_hooks=True)
    assert re.search(r"static int32_t f\d+_scale_num\(int32_t a0, int32_t a1\)", generated)
    assert "fix32_sqrt(" in generated
    assert "fix32_sin(" in generated
    assert re.search(r"static void f\d+_scale\(rt_closure\*", generated)


def test_optional_arguments_and_escaping_functions_keep_generic_entries():
    generated = compile_source(EVALUATOR, """
    function optional(x) return abs(x) end
    function callback(x) return abs(x) end
    kept = callback
    function main()
        local a = optional()
        local b = callback(rnd(3))
        return a + b + sin(tostr(b))
    end
    """, test_hooks=True)
    # calls through the value reach a generic body; the call naming it passes a number to its own
    assert re.search(r"static int32_t f\d+_callback_num\(int32_t a0\)", generated)
    assert re.search(r"static void f\d+_callback\(rt_closure\* self, [^)]*\) \{\n(?!.*_callback_num)", generated)
    assert re.search(r"static int32_t f\d+_optional_num\(rt_value a0\)", generated)
    assert "rt_std_sin(" in generated


def test_functions_only_called_by_name_make_no_closure(tmp_path, run_cart):
    source = """
    local counted = 0
    function direct(x) return x + 1 end
    function captures() counted += 1 return counted end
    function named(x) return x * 2 end
    kept = named
    function main()
        __internal_debug_assert_eq(direct(1), 2)
        __internal_debug_assert_eq(captures(), 1)
        __internal_debug_assert_eq(kept(3), 6)
        __internal_debug_assert_eq(named(4), 8)
        printh("ok")
        return 0
    end
    """
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    assert not re.search(r"rt_closure_static\([^;]*\bf\d+_direct\b", generated)
    assert re.search(r"rt_closure_static\([^;]*\bf\d+_named\b", generated)
    # one with upvalues is called through the closure its global holds
    assert re.search(r"rt_closure_new\(f\d+_captures\b", generated)
    assert "rt_register_closures(CLOSURES_END);" in generated
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ["ok"]


def test_expanding_and_extra_arguments_use_tagged_numeric_entries():
    generated = compile_source(EVALUATOR, """
    function pair() return rnd(1), 2 end
    function main()
        local x = sin(pair())
        local y = cos(rnd(1), pair())
        return x + y
    end
    """, test_hooks=True)
    assert "fix32_sin(" not in generated
    assert "fix32_cos(" not in generated
    assert "rt_std_sin(" in generated
    assert "rt_std_cos(" in generated


def test_numeric_builtin_edges_match_generic_calls(tmp_path, run_cart):
    source = []
    builtins = {name: b.arity for name, b in NUMERIC.items() if name != "atan2"}
    source += [f"via_{name} = {name}" for name in builtins]
    source.append("function main()")
    for name, arity in builtins.items():
        for value in ("-32768", "-2.5", "-1", "0", "0.25", "1", "32767.99998"):
            args = ", ".join([value] + ["1"] * (arity - 1))
            source.append(f"__internal_debug_assert_eq({name}({args}), via_{name}({args}))")
    source += ['printh("ok")', "return 0", "end"]
    run = run_cart("\n".join(source), tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ["ok"]


def test_normal_stdlib_symbols_are_reachable():
    assert {"rt_std_" + name for name in NATIVE_BUILTINS} <= reachable_symbols()


def test_normal_calls_cover_values_void_captures_and_varargs():
    generated = compile_source(EVALUATOR, """
    local captured = {}
    function object(x) return x or captured end
    function consume(x, ...) local a = ... captured.value = a end
    function first(x, ...) local a = ... return a end
    function main()
        consume(0, 2)
        local a = object()
        local b = first(0, a)
        return b
    end
    """, test_hooks=True)
    assert re.search(r"static rt_value f\d+_object_value\(rt_closure\* self, rt_value a0\)", generated)
    assert re.search(r"static void f\d+_consume_direct\(rt_closure\* self, int32_t a0, const rt_value\* varargs, uint16_t nvarargs\)", generated)
    assert re.search(r"static rt_value f\d+_first_value\(int32_t a0, const rt_value\* varargs, uint16_t nvarargs\)", generated)
    assert re.search(r"r\[\d+\] = f\d+_object_value\(", generated)


def test_normal_and_generic_calls_preserve_lua_semantics(tmp_path, run_cart):
    run = run_cart("""
    local captured = {value=3}
    local log = 0
    function bump() log += 1 return log end
    function pair() return 4, 5 end
    function nothing() log += 1 end
    function fixed(a, b) return {a=a, b=b} end
    function first(a, ...) local b, c = ... return {a=a,b=b,c=c,tail=pack(...)} end
    function closed(a) return captured end
    via_fixed = fixed
    via_first = first
    via_closed = closed
    via_nothing = nothing
    function unknown(...) return ... end
    function main()
        local a = fixed()
        __internal_debug_assert_eq(a.a, nil)
        __internal_debug_assert_eq(a.b, nil)
        a = fixed(bump(), bump(), bump())
        __internal_debug_assert_eq(a.a, 1)
        __internal_debug_assert_eq(a.b, 2)
        __internal_debug_assert_eq(log, 3)
        a = fixed(pair())
        __internal_debug_assert_eq(a.a, 4)
        __internal_debug_assert_eq(a.b, 5)
        a = fixed(unknown(6,7))
        __internal_debug_assert_eq(a.b, 7)
        local b = via_fixed(8)
        __internal_debug_assert_eq(b.a, 8)
        __internal_debug_assert_eq(b.b, nil)
        a = first(1, pair())
        __internal_debug_assert_eq(a.a, 1)
        __internal_debug_assert_eq(a.b, 4)
        __internal_debug_assert_eq(a.c, 5)
        __internal_debug_assert_eq(a.tail.n, 2)
        a = via_first(1, nil, {})
        __internal_debug_assert_eq(a.b, nil)
        __internal_debug_assert_eq(a.tail.n, 2)
        __internal_debug_assert_eq(closed(), via_closed())
        __internal_debug_assert_eq(nothing(), nil)
        __internal_debug_assert_eq(via_nothing(), nil)
        __internal_debug_assert_eq(log, 5)
        local receiver = {method=first}
        a = receiver:method(9)
        __internal_debug_assert_eq(a.a, receiver)
        __internal_debug_assert_eq(a.b, 9)
        printh("ok")
        return 0
    end
    """, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ["ok"]


def test_normal_stdlib_matches_generic_entries(tmp_path, run_cart):
    run = run_cart("""
    via_pack = pack
    via_rawset = rawset
    via_rawget = rawget
    via_rawlen = rawlen
    via_rawequal = rawequal
    via_setmetatable = setmetatable
    via_getmetatable = getmetatable
    function main()
        local a = pack(1, nil, {}, "a")
        local b = via_pack(1, nil, {}, "a")
        __internal_debug_assert_eq(a.n, b.n)
        __internal_debug_assert_eq(rawlen(a), via_rawlen(b))
        __internal_debug_assert_eq(rawlen("abc"), via_rawlen("abc"))
        local v = {}
        __internal_debug_assert_eq(rawset(a, "v", v), a)
        __internal_debug_assert_eq(via_rawset(b, "v", v), b)
        __internal_debug_assert_eq(rawget(a, "v"), via_rawget(b, "v"))
        __internal_debug_assert_eq(rawequal(a, b), via_rawequal(a, b))
        __internal_debug_assert_eq(rawequal(v, v), via_rawequal(v, v))
        local meta = {}
        __internal_debug_assert_eq(setmetatable(a, meta), a)
        __internal_debug_assert_eq(via_setmetatable(b, meta), b)
        __internal_debug_assert_eq(getmetatable(a), via_getmetatable(b))
        __internal_debug_assert_eq(getmetatable(3), via_getmetatable(3))
        __internal_debug_assert_eq(rawequal(nil, nil), via_rawequal(nil, nil))
        __internal_debug_assert_eq(pack().n, via_pack().n)
        printh("ok")
        return 0
    end
    """, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ["ok"]


def test_argument_lifetimes_and_return_ownership(tmp_path, run_cart):
    run = run_cart("""
    g = {value=7}
    local box = {value=11}
    function drop(a) g = nil return a end
    function overwrite(a, b) return a end
    function replace() g = {} return 1 end
    function take() local v = box box = nil return v end
    function main()
        local x = drop(g)
        __internal_debug_assert_eq(x.value, 7)
        g = {value=9}
        x = overwrite(g, replace())
        __internal_debug_assert_eq(x.value, 9)
        x = take()
        __internal_debug_assert_eq(x.value, 11)
        printh("ok")
        return 0
    end
    """, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ["ok"]


def test_varargs_forward_directly_to_normal_entries():
    generated = compile_source(EVALUATOR, """
    function collect(x, ...) local t = pack(...) return t end
    function forward(x, ...) return collect(x, ...) end
    function main() return forward(1, rnd(2), 3) end
    """, test_hooks=True)
    assert "rt_std_pack(varargs, nvarargs)" in generated
    assert re.search(r"f\d+_collect_value\(\w+, varargs, nvarargs\)", generated)
    assert "rt_expand_values(" not in generated


def test_varargs_of_a_known_count_reach_builtins_and_constructors(tmp_path, runtime):
    # every call passes the same number of arguments, so the varargs' count is known and no expansion is made
    source = """
    function between(...) return mid(...) == ... end
    function largest(a, ...) return max(a, ...) end
    function listed(...) local t = {...} return #t * 16 + t[2] end
    function main()
        __internal_debug_assert_eq(between(0, 1, 16), false)
        __internal_debug_assert_eq(between(5, 1, 16), true)
        __internal_debug_assert_eq(largest(1, 7), 7)
        __internal_debug_assert_eq(listed(4, 5, 6), 53)
        return 0
    end
    main()
    """
    generated = compile_source(EVALUATOR, source)
    assert "rt_expand_values(" not in generated
    assert "varargs[2]" in generated
    harness = """
    uint8_t rt_peek(uint16_t addr) { (void)addr; return 0; }
    int main(void) { cart_exports()->run_main(); return 0; }
    """
    cart = tmp_path / "cart.c"
    cart.write_text(generated + harness)
    run = runtime.run(runtime.build([cart], tmp_path / "cart"))
    assert run.returncode == 0, run.stdout + run.stderr


def test_varargs_of_varying_counts_reach_constructors_and_add(tmp_path, runtime):
    # the calls pass different numbers of arguments, so the varargs are expanded where they are read
    source = """
    function listed(...) local t = {...} return #t end
    function added(t, ...) add(t, ...) return #t end
    function main()
        __internal_debug_assert_eq(listed(4, 5), 2)
        __internal_debug_assert_eq(listed(4, 5, 6), 3)
        __internal_debug_assert_eq(added({}, 1), 1)
        __internal_debug_assert_eq(added({}, 1, 1), 1)
        return 0
    end
    main()
    """
    generated = compile_source(EVALUATOR, source)
    assert "rt_expand_values(" in generated
    harness = """
    uint8_t rt_peek(uint16_t addr) { (void)addr; return 0; }
    int main(void) { cart_exports()->run_main(); return 0; }
    """
    cart = tmp_path / "cart.c"
    cart.write_text(generated + harness)
    run = runtime.run(runtime.build([cart], tmp_path / "cart"))
    assert run.returncode == 0, run.stdout + run.stderr


def test_typed_normal_entries_run_with_inferred_parameters(tmp_path, runtime):
    source = """
    local captured = 7
    function calc(a, b) return a * b + captured end
    function wide(a,b,c,d,e,f,g) return a+b+c+d+e+f+g end
    function main()
        __internal_debug_assert_eq(calc(3, 4), 19)
        __internal_debug_assert_eq(wide(1,2,3,4,5,6,7), 28)
        return 0
    end
    main()
    """
    generated = compile_source(EVALUATOR, source)
    assert re.search(r"calc_num\(rt_closure\* self, int32_t a0, int32_t a1\)", generated)
    assert re.search(r"wide_num\(const rt_value\* args, uint16_t nargs\)", generated)
    harness = """
    uint8_t rt_peek(uint16_t addr) { (void)addr; return 0; }
    int main(void) { cart_exports()->run_main(); return 0; }
    """
    cart = tmp_path / "cart.c"
    cart.write_text(generated + harness)
    run = runtime.run(runtime.build([cart], tmp_path / "cart"))
    assert run.returncode == 0, run.stdout + run.stderr


@pytest.mark.parametrize("name,args", [
    ("rawget", ""), ("rawset", "1, {}, {}"), ("rawlen", "nil"), ("setmetatable", "1, nil"),
])
def test_normal_stdlib_errors_match_generic_calls(tmp_path, name, args, run_cart):
    outputs = []
    for mode in ("direct", "generic"):
        directory = tmp_path / mode
        directory.mkdir()
        call = name if mode == "direct" else "via"
        run = run_cart(f"via = {name} function main() {call}({args}) end", directory)
        assert run.returncode != 0
        outputs.append(run.stdout)
    assert outputs[0] == outputs[1]


def test_tagged_numeric_calls_have_no_result_slots():
    generated = compile_source(EVALUATOR, """
    function probe(x) return sin(x) + cos(x) + abs(x) + min(x, nil) end
    kept = probe
    function main() return probe(tostr(rnd(1))) end
    """, test_hooks=True)
    assert "rt_std_sin(" in generated
    assert "rt_std_cos(" in generated
    assert "rt_std_abs(" in generated
    assert "rt_std_min(" in generated
    assert "rt_value q[" not in generated
    assert "rt_bi_sin(" not in generated


def test_tagged_numeric_coercions_match_generic_calls(tmp_path, run_cart):
    builtins = {name: b.arity for name, b in NUMERIC.items()}
    source = [f"via_{name} = {name}" for name in builtins]
    source.append("function main()")
    bitwise = {"band", "bor", "bxor", "bnot", "shl", "shr", "lshr", "rotl", "rotr"}
    for name, arity in builtins.items():
        values = ['"0"', '"0.25"', '"-1"', '"0x1"']
        if name not in bitwise:
            values += ["nil", '"not a number"']
            source.append(f"__internal_debug_assert_eq({name}(), via_{name}())")
        for value in values:
            args = ", ".join([value] + ['"1"'] * (arity - 1))
            source.append(f"__internal_debug_assert_eq({name}({args}), via_{name}({args}))")
    source += ['printh("ok")', "return 0", "end"]
    run = run_cart("\n".join(source), tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ["ok"]


# pico-8's math builtins read anything that isn't a number as 0 (test_cases/pico8/coerce has its values), and the
# direct entries must read them as the generic builtins do
@pytest.mark.parametrize("name,args", [
    ("sin", "{}"), ("cos", "true"), ("abs", "false"), ("flr", "{}"),
    ("min", '"0", {}'), ("mid", '0, 1, {}'), ("atan2", '0, {}'),
    ("band", "nil, 1"), ("bnot", '"bad"'),
])
def test_tagged_numeric_other_values_match_generic_calls(tmp_path, name, args, run_cart):
    outputs = []
    for mode in ("direct", "generic"):
        directory = tmp_path / mode
        directory.mkdir()
        call = name if mode == "direct" else "via"
        run = run_cart(f"via = {name} function main() printh(tostr({call}({args}), true)) return 0 end", directory)
        assert run.returncode == 0, run.stdout + run.stderr
        outputs.append(run.stdout)
    assert outputs[0] == outputs[1]


def test_numeric_conversion_follows_operand_evaluation(tmp_path, run_cart):
    run = run_cart("""
    function later() printh("later") return 0 end
    function main() return {} + later() end
    """, tmp_path)
    assert run.returncode != 0
    assert run.stdout == "later\nruntime error: attempt to perform arithmetic on a table value\n"


def test_packed_calls_expansions_and_result_ownership(tmp_path, run_cart):
    run = run_cart("""
    local captured = {}
    function many(a,b,c,d,e,f,g,...) local x,y = ... return {a=a,g=g,x=x,y=y,n=pack(...).n,cap=captured} end
    function same(a,b,c,d) return a == b end
    function drop(a,b,c,d) captured = nil end
    function identity(x) return x end
    function unknown(...) return ... end
    via_many = many
    via_same = same
    via_drop = drop
    function main()
        local a = many(1,2,3,4,5,6,7,8,nil)
        __internal_debug_assert_eq(a.a, 1)
        __internal_debug_assert_eq(a.g, 7)
        __internal_debug_assert_eq(a.x, 8)
        __internal_debug_assert_eq(a.y, nil)
        __internal_debug_assert_eq(a.n, 2)
        local b = via_many(1,2,3,4,5,6,7,8,nil)
        __internal_debug_assert_eq(a.cap, b.cap)
        a = many(unknown(1,2,3,4,5,6,7,{},9))
        __internal_debug_assert_eq(a.y, 9)
        __internal_debug_assert_eq(same(a,a,nil,nil), via_same(a,a))
        local saved = identity(unknown({value=11}))
        __internal_debug_assert_eq(saved.value, 11)
        __internal_debug_assert_eq(sin(unknown("0.25", 99)),  -1)
        __internal_debug_assert_eq(cos(unknown()), 1)
        drop(a,b,nil,nil)
        via_drop()
        __internal_debug_assert_eq(captured, nil)
        printh("ok")
        return 0
    end
    """, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ["ok"]


def test_dynamic_expansion_uses_direct_scalar_return():
    generated = compile_source(EVALUATOR, """
    function unknown(...) if rnd(2)>1 then return ... end end
    function main() return sin(unknown("0.25")) end
    """, test_hooks=True)
    assert "rt_expand_results(" in generated
    assert "rt_std_sin(" in generated
    assert "rt_bi_sin(" not in generated
    assert "rt_value q[" not in generated


def test_console_clock_has_scalar_and_generic_entries():
    header = ROOT.parent / "src" / "console_api.h"
    generated = compile_source(EVALUATOR, """
    function main() return time() + t(1) end
    """, [(header, "CONSOLE_API", "p8_", "CONSOLE_DIRECT_API")], test_hooks=True)
    assert generated.count("= p8_time_value();") == 2
    assert "rt_value q[" not in generated


def test_packed_scalar_results_keep_ownership_separate():
    generated = compile_source(EVALUATOR, """
    function number(a,b,c,d) return abs(a) end
    function scalar(a,b,c,d) return a == b end
    function none(a,b,c,d) end
    function reference(a,b,c,d) return a end
    keep_number = number
    keep_scalar = scalar
    keep_none = none
    keep_reference = reference
    function main(a,b,c,d)
        number(a,b,c,d)
        scalar(a,b,c,d)
        none(a,b,c,d)
        return reference(a,b,c,d)
    end
    """, test_hooks=True)
    assert re.search(r"static int32_t f\d+_number_num\(const rt_value\* args, uint16_t nargs\)", generated)
    assert re.search(r"static rt_value f\d+_scalar_scalar\(const rt_value\* args, uint16_t nargs\)", generated)
    assert re.search(r"static void f\d+_none_direct\(const rt_value\* args, uint16_t nargs\)", generated)
    assert not re.search(r"f\d+_reference_value\(", generated)


def test_tagged_numeric_defaults_keep_existing_values(tmp_path, run_cart):
    run = run_cart("""
    function main()
        __internal_debug_assert_eq(sin("0.25"), -1)
        __internal_debug_assert_eq(sin("not a number"), 0)
        __internal_debug_assert_eq(cos(nil), 1)
        __internal_debug_assert_eq(abs(), 0)
        __internal_debug_assert_eq(flr(nil), 0)
        __internal_debug_assert_eq(min(nil, "1"), 0)
        __internal_debug_assert_eq(max("-2", nil), 0)
        __internal_debug_assert_eq(band("3", "1"), 1)
        printh("ok")
        return 0
    end
    """, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ["ok"]


VECTORS = """
scale = rnd(1) + 1
function vec(x, y)
    if getmetatable(x) == tvec then return vec(x[1], x[2]) end
    return setmetatable({x or 0, y or 0}, tvec)
end
tvec = {
    __add = function(a, b) return vec(a[1] + b[1], a[2] + b[2]) end,
    __mul = function(a, b)
        if getmetatable(b) == tvec then return a[1] * b[1] + a[2] * b[2] end
        return vec(a[1] * b, a[2] * b)
    end,
    __unm = function(a) return vec(-a[1], -a[2]) end,
}
function mat(a, b) return setmetatable({a, b}, tmat) end
tmat = {__mul = function(m, v) return vec(m[1] * v, m[2] * v) end}
function shift(a, b) return a * 2 + -b end
"""


def test_operators_on_one_class_call_its_metamethods_directly(tmp_path, run_cart):
    source = VECTORS + """
    function main()
        local a, b = vec(1, 2), vec(vec(3, 4))
        local c = shift(a, b)
        local m = mat(vec(1, 0), vec(0, 1))
        printh(c[1] .. " " .. c[2] .. " " .. a * b .. " " .. (m * c)[2])
        return 0
    end
    """
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    shift = re.search(r"static \w+ f\d+_shift_value\([^;]*?\{\n.*?\n}\n", generated, re.S).group()
    # the class tables are set up before any operator can run a metamethod, so every vector has tvec
    assert not re.search(r"rt_(arith|add|unm)\(", shift)
    assert len(re.findall(r"f\d+_anon_value\(", shift)) == 3
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ["-1 0 11 0"]


def test_the_tables_metamethods_build_take_storage_from_the_operators_frame(tmp_path, run_cart):
    # vec's self tail call makes its body a loop, whose tables its caller can't hold, so this vec has none
    source = VECTORS.replace("if getmetatable(x) == tvec then return vec(x[1], x[2]) end", "") + """
    function main()
        local a, b = vec(1, 2), vec(3, 4)
        local c = shift(a, b)
        printh(c[1] .. " " .. c[2] .. " " .. (a + b + c)[1])
        return 0
    end
    """
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    shift = re.search(r"static \w+ f\d+_shift_value\([^;]*?\{\n.*?\n}\n", generated, re.S).group()
    # a * 2 and -b die in shift, and what their sum builds is shift's own result
    assert len(re.findall(r"f\d+_anon_value\(\(rt_table_storage\*\)\(L\d+_frame \+ [^,]+\), ", shift)) == 2
    assert re.search(r"f\d+_anon_value\(table_storage, ", shift)
    assert "_value(NULL" not in shift
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ["-1 0 3"]


def test_a_table_handed_to_its_index_or_newindex_function_stays_off_the_frame(tmp_path, run_cart):
    run = run_cart("""
    kept = {}
    mt = {
        __index = function(t, k) add(kept, t) return k end,
        __newindex = function(t, k, v) add(kept, t) end,
    }
    function probe(n)
        local p = setmetatable({x = n}, mt)
        local q = setmetatable({x = n + 10}, mt)
        q.z = 1
        return p.y
    end
    function main()
        probe(1)
        probe(2)
        local junk = {x = 9}
        printh(#kept .. " " .. kept[1].x .. " " .. kept[2].x .. " " .. kept[4].x)
        return 0
    end
    """, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ["4 11 1 2"]


def test_an_operand_that_may_not_be_a_table_tests_before_calling_its_metamethod(tmp_path, run_cart):
    source = VECTORS + """
    function twice(a) return a * 2 end
    function main()
        printh(twice(flr(scale) + 2) .. " " .. twice(vec(1, 2))[2])
        return 0
    end
    """
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    twice = re.search(r"static \w+ f\d+_twice_value\([^;]*?\{\n.*?\n}\n", generated, re.S).group()
    assert re.search(r"if \(rt_is_table\(\w+\)\) \{\n[^}]*\S+ = f\d+_anon_value\(", twice)
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ["6 4"]


def test_a_metamethod_that_can_change_is_looked_up_when_the_operator_runs(tmp_path, run_cart):
    source = VECTORS + """
    function main()
        local a = vec(1, 2)
        local before = a * 2
        tvec.__mul = function(a, b) return vec(9, 9) end
        printh(before[2] .. " " .. shift(a, a)[1])
        return 0
    end
    """
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    shift = re.search(r"static \w+ f\d+_shift_value\([^;]*?\{\n.*?\n}\n", generated, re.S).group()
    assert "rt_arith(" in shift
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ["4 8"]


def test_a_class_filled_in_after_its_constructor_calls_its_metamethods_directly(tmp_path, run_cart):
    source = """
    vec = {}
    vec.__index = vec
    function vec.new(x, y) return setmetatable({x = x, y = y}, vec) end
    function vec.__add(a, b) return vec.new(a.x + b.x, a.y + b.y) end
    function vec:len2() return self.x * self.x + self.y * self.y end
    local box = {}
    box.__index = box
    function box.__mul(a, k) return a.w * k end
    function grow(b) return b * 3 end
    function main()
        local p = vec.new(1, 2) + vec.new(3, 4)
        printh(p.x .. " " .. p.y .. " " .. p:len2() .. " " .. grow(setmetatable({w = 2}, box)))
        return 0
    end
    """
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    main = re.search(r"static \w+ f\d+_main_\w+\([^;]*?\{\n.*?\n}\n", generated, re.S).group()
    grow = re.search(r"static \w+ f\d+_grow_\w+\([^;]*?\{\n.*?\n}\n", generated, re.S).group()
    # nothing runs between the class tables' constructors and the stores after them, so the stores build them
    assert not re.search(r"rt_(arith|add)\(", main + grow)
    assert re.search(r"f\d+_vec___add_value\(", main)
    assert re.search(r"f\d+_box___mul_num\(", grow)
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ["4 6 52 6"]


def test_a_field_stored_after_code_runs_is_not_part_of_the_construction(tmp_path, run_cart):
    source = """
    function probe() printh(tostr(t.x) .. " " .. tostr(t.y)) end
    t = {}
    t.y = 2
    probe()
    t.x = 1
    function main()
        probe()
        return 0
    end
    """
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ["[nil] 2", "1 2"]


def test_text_spelling_a_number_is_read_when_compiling(tmp_path, run_cart):
    source = """
    function main()
        local v = rnd(1) \\ 2 + 3
        srand(5)
        local a, b = rnd"2", v * "0x10"
        srand(5)
        __internal_debug_assert_eq(a, rnd(2))
        __internal_debug_assert_eq(b, v * 16)
        srand(5)
        local c = rnd"x"
        srand(5)
        __internal_debug_assert_eq(c, rnd(0))
    end
    """
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    assert "rt_std_rnd_number(" not in generated
    assert "rt_tonumber_arith(" not in generated
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stderr
