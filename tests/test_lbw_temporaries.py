import re

import pytest

from lbw.codegen import CartGen
from lbw.compile import builtins_from, compile_source
from lbw.parser import parse
from lbw.resolve import resolve
from lbw.types import TypeAnalysis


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
