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
