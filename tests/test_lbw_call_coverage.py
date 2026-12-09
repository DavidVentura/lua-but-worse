import pytest

from lbw.codegen import CartGen
from lbw.compile import builtins_from, compile_source
from lbw.parser import parse
from lbw.resolve import resolve
from lbw.results import ResultCount, VARYING
from lbw.lattice import NUM, TAB
from test_lbw_cases import ROOT
from conftest import EVALUATOR


CONSOLE = (ROOT.parent / 'src' / 'console_api.h', 'CONSOLE_API', 'p8_', 'CONSOLE_DIRECT_API')


def test_result_facts_propagate_through_cart_helpers():
    tree = parse('''
    function randomize(n) return rnd(n) end
    function append(t, n) return add(t, n) end
    function label(text) return print(text, 4, 5) end
    function cursor_label(text) return print(text) end
    function main()
        randomize(3)
        append({}, 4)
        label("hi")
        cursor_label("hi")
    end
    ''')
    res = resolve(tree)
    cart = CartGen(tree, res, builtins_from(EVALUATOR, [CONSOLE]), [], 'cart.lua', True)
    randomize = cart.known_globals['randomize']
    assert cart.type_summaries.functions[randomize.index].result_count == ResultCount(1)
    assert cart.type_summaries.functions[randomize.index].result.types == NUM
    # print gives where its text ended, right edge and the line below, with coordinates or at the cursor
    for name in ('label', 'cursor_label'):
        info = cart.known_globals[name]
        assert cart.type_summaries.functions[info.index].result_count == ResultCount(2)
        assert cart.type_summaries.functions[info.index].result.types == NUM
    # add gives nothing back when there's no table, so a helper returning its results has no fixed count
    assert cart.type_summaries.functions[cart.known_globals['append'].index].result_count == VARYING


def test_rnd_of_a_table_gives_one_result():
    tree = parse('''
    function pick(t) return rnd(t) end
    function main() return pick({}) end
    ''')
    res = resolve(tree)
    cart = CartGen(tree, res, builtins_from(EVALUATOR, []), [], 'cart.lua', True)
    info = cart.known_globals['pick']
    assert cart.type_summaries.functions[info.index].direct.types == (TAB,)
    # an empty table gives one nil
    assert cart.type_summaries.functions[info.index].result_count == ResultCount(1)
    generated = compile_source(EVALUATOR, '''
    function sample(t) local v = rnd(t) return v end
    function tail(t) return rnd(t) end
    keep_sample = sample
    keep_tail = tail
    function main() keep_sample({1}) keep_tail({2}) return 0 end
    ''', test_hooks=True)
    assert 'rt_std_rnd(' in generated
    # where every result counts, rnd is the generic builtin's, which gives its one result into a slot
    assert 'rt_bi_rnd(&r[0], 1,' in generated


def test_rnd_numeric_and_add_calls_skip_output_protocol():
    generated = compile_source(EVALUATOR, '''
    function main()
        local limits = {3, "2"}
        local a = rnd(3)
        local b = rnd(limits[rnd(2) \\ 1 + 1])
        local f = rnd()
        local c = add({}, 4)
        local d = add({}, 5, nil)
        local e = add({}, 6, 1)
        return a,b,c,d,e,f
    end
    ''', test_hooks=True)
    assert 'rt_rnd_limit(((int32_t)0x00030000))' in generated
    # a limit that may be a number's text is read as the runtime reads it
    assert 'rt_std_rnd_number(' in generated
    # no limit reads as 1, which compiling knows
    assert 'rt_rnd_limit(((int32_t)0x00010000))' in generated
    # a nil position adds at the end, straight into the array as add does
    assert generated.count('rt_append_number(') == 2
    assert 'rt_std_insert(' in generated
    assert 'rt_bi_rnd(' not in generated
    assert 'rt_bi_add(' not in generated
    assert 'rt_value q[' not in generated


def test_print_arity_uses_matched_variadic_return_count():
    generated = compile_source(EVALUATOR, '''
    function unknown(...) return ... end
    function main()
        print("cursor")
        print("at", nil, nil)
        print(unknown("dynamic", 1, 2))
    end
    ''', [CONSOLE], test_hooks=True)
    assert 'p8_print_cursor(' in generated
    assert 'p8_print_at(' in generated
    assert generated.count('p8_print_at(') == 2


def test_random_state_and_empty_result_semantics(tmp_path, run_cart):
    run = run_cart('''
    via = rnd
    function length(...) return select("#", ...) end
    function tail(t) return rnd(t) end
    function unknown(...) return ... end
    function main()
        srand(123)
        local a,b,c = rnd(5), rnd(), rnd("3")
        srand(123)
        __internal_debug_assert_eq(a, via(5))
        __internal_debug_assert_eq(b, via())
        __internal_debug_assert_eq(c, via("3"))
        srand(321)
        local expected = rnd()
        srand(321)
        __internal_debug_assert_eq(rnd(0), 0)
        __internal_debug_assert_eq(rnd({}), nil)
        __internal_debug_assert_eq(rnd(), expected)
        -- an empty table gives one nil, as pico-8's rnd does
        __internal_debug_assert_eq(length(rnd({})), 1)
        __internal_debug_assert_eq(length(tail({})), 1)
        __internal_debug_assert_eq(length(rnd()), 1)
        local obj = {value=17}
        __internal_debug_assert_eq(rnd({obj}), obj)
        __internal_debug_assert_eq(tail({obj}), obj)
        srand(222)
        expected = via("5")
        srand(222)
        __internal_debug_assert_eq(rnd(unknown("5", "ignored")), expected)
        printh("ok")
        return 0
    end
    ''', tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['ok']


def test_add_presence_mutation_and_borrowed_result(tmp_path, run_cart):
    run = run_cart('''
    via = add
    g = {value=9}
    function unknown(...) return ... end
    function length(...) return select("#", ...) end
    function main()
        local a = {10,20}
        __internal_debug_assert_eq(add(a, 30), 30)
        __internal_debug_assert_eq(a[3], 30)
        -- a nil position appends, as pico-8's add does
        __internal_debug_assert_eq(add(a, 5, nil), 5)
        __internal_debug_assert_eq(a[1], 10)
        __internal_debug_assert_eq(a[4], 5)
        -- nothing to add to gives nothing back, directly or through the builtin
        __internal_debug_assert_eq(length(via(nil, g)), 0)
        __internal_debug_assert_eq(via(nil, g, {}), nil)
        __internal_debug_assert_eq(add(nil, g, {}), nil)
        __internal_debug_assert_eq(length(add(nil, g)), 0)
        __internal_debug_assert_eq(length(add({}, g)), 1)
        local x = add(a, g)
        g = nil
        __internal_debug_assert_eq(x.value, 9)
        local b = {}
        x = add(unknown(b, {value=12}, 1))
        __internal_debug_assert_eq(x.value, 12)
        __internal_debug_assert_eq(b[1], x)
        __internal_debug_assert_eq(via(b, 4, 1), 4)
        __internal_debug_assert_eq(b[1], 4)
        printh("ok")
        return 0
    end
    ''', tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['ok']


@pytest.mark.parametrize('name,args', [('rnd','true'),('rnd','"not a number"'),('add','1, 2'),('add','{}, 1, {}')])
def test_ordinary_error_parity(tmp_path, name, args, run_cart):
    outputs = []
    for mode in ('direct','generic'):
        directory = tmp_path / mode
        directory.mkdir()
        call = name if mode == 'direct' else 'via'
        run = run_cart(f'via={name} function main() {call}({args}) end', directory)
        # rnd reads what isn't a number as 0, and add quietly gives nothing for what isn't a table, as pico-8 does
        if (name, args) != ('add', '{}, 1, {}'):
            assert run.returncode == 0, run.stdout + run.stderr
        else:
            assert run.returncode != 0
        outputs.append(run.stdout)
    assert outputs[0] == outputs[1]


def test_shadowed_names_keep_cart_semantics(tmp_path, run_cart):
    run = run_cart('''
    function rnd(x) return "cart" end
    function add(t,v) return "helper" end
    function main()
        __internal_debug_assert_eq(rnd(3), "cart")
        __internal_debug_assert_eq(add({},4), "helper")
        printh("ok")
        return 0
    end
    ''', tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['ok']


def test_dead_direct_call_compiles_without_activating_callee(tmp_path, run_cart):
    run = run_cart('''
    function dead() end
    function main() if false then dead() end return 0 end
    ''', tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr


def test_matched_variadic_result_count_at_runtime(tmp_path, run_cart):
    run = run_cart('''
    function identity(...) return ... end
    function main()
        local a,b,c=identity("x",1,2)
        __internal_debug_assert_eq(a,"x")
        __internal_debug_assert_eq(b,1)
        __internal_debug_assert_eq(c,2)
        return 0
    end
    ''', tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr


def test_native_variadic_returns_read_positional_and_packed_arguments(tmp_path, run_cart):
    run = run_cart('''
    function positional(head,...) return ... end
    function packed(a,b,c,d,...) return ... end
    function main()
        local t=positional(0,{x=9})
        local n=packed(1,2,3,4,7)
        __internal_debug_assert_eq(t.x,9)
        __internal_debug_assert_eq(n,7)
        return 0
    end
    ''', tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
