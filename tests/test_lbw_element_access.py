"""Element accesses by a number key of arrays whose kind the compiler knows: a load or store of the unboxed element
where the access is proven to find one, a test of the key against the array part before it otherwise."""
import re

import pytest

from conftest import EVALUATOR, Runner
from lbw.c import KindChecks
from lbw.compile import compile_source
from test_lbw_ownership import function_body

VECTORS = '''
function dot(a, b)
    return a[1]*b[1]+a[2]*b[2]+a[3]*b[3]
end
function scale(v, s)
    v[1]*=s v[2]*=s v[3]*=s
end
function main()
    local s = 0
    for i=1,3 do
        local a = {i,2,3}
        scale(a, 2)
        s += dot(a, {i+3,i+4,i})
    end
    printh(s)
    return 0
end
'''


def output(source: str, tmp_path, run_cart, checks: KindChecks) -> list[str]:
    run = run_cart(source, tmp_path, kind_checks=checks)
    assert run.returncode == 0, run.stdout + run.stderr
    return run.stdout.splitlines()


@pytest.mark.parametrize("checks", [KindChecks.TRUSTED, KindChecks.CHECKED])
def test_an_element_proven_there_is_read_and_written_where_its_array_keeps_it(tmp_path, run_cart, checks):
    generated = compile_source(EVALUATOR, VECTORS, test_hooks=True)
    dot, scale = function_body(generated, "dot"), function_body(generated, "scale")
    # the reads give numbers as the array keeps them, with no call and no kind test
    assert len(re.findall(r"int32_t \w+ = RT_ELEMENT\(rt_\w*table_of\(&TV, \w+\), int32_t, [012]\);", dot)) == 6, dot
    assert "_element_or_get(" not in dot and "rt_get" not in dot, dot
    assert len(re.findall(r"RT_ELEMENT\(rt_\w*table_of\(&TV, \w+\), int32_t, [012]\) = ", scale)) == 3, scale
    assert "rt_set_element" not in scale, scale
    assert output(VECTORS, tmp_path, run_cart, checks) == ["172"]


INDEXED = '''
mt={__index=function(t,k) return "i"..k end}
function get(v, k) return v[k] end
function main()
    local nums=setmetatable({1,2,3}, mt)
    local words=setmetatable({"x",nil,"z"}, mt)
    local n=flr(rnd(1))
    printh(get(nums,2).." "..get(nums,5).." "..get(nums,n+3).." "..get(nums,1.5).." "..get(nums,0))
    printh(words[n+1].." "..words[n+2].." "..words[n+3].." "..words[n+4])
    return 0
end
'''


@pytest.mark.parametrize("checks", [KindChecks.TRUSTED, KindChecks.CHECKED])
def test_an_element_read_that_can_miss_tests_its_key_and_asks_index_for_a_miss_or_a_nil(tmp_path, run_cart, checks):
    generated = compile_source(EVALUATOR, INDEXED, test_hooks=True, kind_checks=checks)
    for read in ("rt_number_element_or_get(", "rt_handle_element_or_get("):
        assert read in generated, read
    assert "RT_ELEMENT(" not in function_body(generated, "get")
    assert output(INDEXED, tmp_path, run_cart, checks) == ["2 i5 3 i1.5 i0", "x i2 z i4"]


# the kind an element access relies on is tested only by a checking build, which is there to catch a wrong proof:
# here the access claims its array keeps truths, which the table, an array of numbers, doesn't
def test_a_checking_build_stops_at_an_element_access_of_an_array_of_another_kind(tmp_path, runtime):
    generated = compile_source(EVALUATOR, VECTORS, test_hooks=True, kind_checks=KindChecks.CHECKED)
    proven = re.compile(r"rt_checked_element\((\w+(?:\[\d+\])?), ([^,]+), RT_SLOT_NUMBER, (RT_COUNTING_\w+)\)")
    assert proven.search(function_body(generated, "dot"))
    trusted = compile_source(EVALUATOR, VECTORS, test_hooks=True)
    assert "rt_checked_element" not in trusted
    for name, c, error in (("right", generated, None),
                           ("wrong", proven.sub(r"rt_checked_element(\1, \2, RT_SLOT_TRUTH, \3)", generated, count=1),
                            "element access to an array of another kind")):
        (tmp_path / name).mkdir()
        source = tmp_path / name / "cart.c"
        source.write_text(c)
        run = runtime.run(runtime.build([source, runtime.runners[Runner.MAIN]], tmp_path / name / "cart"))
        if error is None:
            assert run.returncode == 0 and run.stdout.splitlines() == ["172"], run.stdout + run.stderr
        else:
            assert run.returncode != 0 and error in run.stdout + run.stderr, run.stdout + run.stderr
