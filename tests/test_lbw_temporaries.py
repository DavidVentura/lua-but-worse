import re

import pytest

from lbw.codegen import CartGen
from lbw.compile import builtins_from, compile_source
from lbw.parser import parse
from lbw.resolve import resolve
from lbw.types import TypeAnalysis


def preserves_values(expression: str, prefix: str = "") -> bool:
    tree = parse(prefix + "\nfunction probe(a, b) return " + expression + " end")
    res = resolve(tree)
    cart = CartGen(tree, res, builtins_from([]), [], "test.lua", False)
    info = next(info for info in res.main.children if info.node.name == "probe")
    analysis = TypeAnalysis(res, cart.is_builtin, cart.type_summaries, cart.known_globals).analyze(
        cart.lowered_functions[id(info)],
        cart.type_summaries.params.get(id(info)))
    return analysis.preserves_values(info.node.body.stmts[0].values[0])


@pytest.mark.parametrize("expression", [
    "a + b * 2", "a < b", "not a or b", "a.x", "a[b]", "#a", "sin(a) + cos(b)", "flr(abs(a))",
])
def test_read_only_expressions_preserve_values(expression):
    assert preserves_values(expression)


@pytest.mark.parametrize("expression", [
    "a + touch()", "a:touch()", "sin(touch())", "rawset(a, 'x', 1)", "yield()",
])
def test_mutation_and_unclassified_calls_require_preservation(expression):
    assert not preserves_values(expression)


def test_metamethods_and_shadowed_builtins_require_preservation():
    assert not preserves_values("a + b", "meta = {__add = function() changed = true return 1 end}")
    assert not preserves_values("a.x", "meta = {__index = function() changed = true return 1 end}")
    assert not preserves_values("sin(a)", "function sin(x) changed = true return 1 end")
    assert preserves_values("1 + 2", "meta = {__add = function() changed = true return 1 end}")


def test_scalar_call_and_operator_results_do_not_use_owned_slots():
    generated = compile_source("""
    function scalar(x) local y = abs(x) return y end
    kept = scalar
    function main()
        local a = scalar(3)
        local b = band(a, 3)
        local c = #{}
        return a, b, c
    end
    """)
    assert re.search(r"int32_t \w+ = rt_std_abs\(", generated)
    assert re.search(r"int32_t \w+ = f\d+_scalar_num\(", generated)
    assert "fix32_band(" in generated
    # a scalar result is a plain C local, not an owned slot
    assert re.search(r"rt_len\(&L\d+_v,", generated)


def test_reference_and_multiple_results_still_use_owned_slots():
    generated = compile_source("""
    function object() return {} end
    function pair() return 1, {} end
    function main()
        local a = object()
        local b, c = pair()
        return a, b, c
    end
    """)
    assert re.search(r"rt_move\(&r\[\d+\], f\d+_object_value\(", generated)
    assert re.search(r"f\d+_pair\(NULL, &r\[\d+\], 2,", generated)


def test_scalar_result_storage_is_reused_between_statements():
    generated = compile_source("""
    function sample(x)
        local a = #x
        local b = #x
        local c = #x
        return a + b + c
    end
    kept = sample
    function main() return sample({}) end
    """)
    # each scalar result is a plain C local the C compiler can keep in a register, never an owned slot
    assert len(re.findall(r"rt_len\(&L\d+_v,", generated)) == 3
    assert not re.search(r"rt_len\(&r\[", generated)
    assert "rt_release(&L" not in generated
