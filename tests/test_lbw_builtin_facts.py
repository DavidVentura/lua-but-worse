from pathlib import Path

import pytest

from lbw.builtin_facts import BUILTINS
from lbw.codegen import RT_DIR, api_functions, builtin_names
from lbw.compile import builtins_from
from lbw.effect_facts import builtin_effects
from lbw.lattice import TypeSummaries
from conftest import EVALUATOR

ROOT = Path(__file__).resolve().parents[1]
CONSOLE = (ROOT.parent / "src" / "console_api.h", "CONSOLE_API", "p8_", "CONSOLE_DIRECT_API")


def test_facts_describe_exactly_the_runtime_builtins():
    assert set(BUILTINS) == set(builtin_names(RT_DIR / "builtins.h", "RT_BUILTINS"))


def test_a_name_without_facts_is_an_error():
    facts = {name: function.facts for name, function in builtins_from(EVALUATOR, []).functions.items()}
    summaries = TypeSummaries(facts=facts)
    assert builtin_effects("rnd", summaries).external
    # without the console's header, spr is no builtin, and nothing may guess what calling it does
    with pytest.raises(KeyError):
        builtin_effects("spr", summaries)


def test_an_api_function_takes_its_facts_from_its_header():
    functions = builtins_from(EVALUATOR, [CONSOLE]).functions
    header = api_functions(CONSOLE[0], CONSOLE[1])
    assert functions["spr"].symbol == "p8_spr"
    assert {name: functions[name].facts for name in header} == header


def test_an_api_function_cannot_shadow_a_runtime_builtin(tmp_path):
    path = tmp_path / "api.h"
    path.write_text("#define API(X) X(rnd, 1, NUMBER, NONE)\n#define DIRECT(X)\n")
    with pytest.raises(ValueError, match="already a builtin"):
        builtins_from(EVALUATOR, [(path, "API", "p8_", "DIRECT")])


def test_split_gives_nothing_for_anything_but_text_or_a_number(tmp_path, run_cart):
    run = run_cart('''
    messages = {greet="hi,there"}
    function lookup(name)
        local pieces = split(messages[name])
        if not pieces then return "none" end
        return pieces[2]
    end
    function main()
        __internal_debug_assert_eq(lookup("greet"), "there")
        __internal_debug_assert_eq(lookup("missing"), "none")
        __internal_debug_assert_eq(split(false), nil)
        __internal_debug_assert_eq(select("#", split(nil)), 0)
        __internal_debug_assert_eq(select("#", split()), 0)
        __internal_debug_assert_eq(select("#", split("a")), 1)
        __internal_debug_assert_eq(#split(12), 1)
        printh("ok")
        return 0
    end
    ''', tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['ok']
