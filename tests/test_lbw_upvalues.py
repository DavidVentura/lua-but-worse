"""Closures capturing more variables than one word of the boxed mask covers, up to Lua's limit of 255."""
from pathlib import Path

import pytest

from lbw.compile import compile_source
from lbw.resolve import ResolveError
from conftest import EVALUATOR


def wide_closure(outer: int, inner: int) -> str:
    """A closure capturing `outer` locals of one function and `inner` of the next, every third one assigned
    (so boxed) and the rest only read (so copied in), with a sum to check every one is reached."""
    total = outer + inner
    names = [f"v{i}" for i in range(total)]
    written = [name for i, name in enumerate(names) if i % 3 == 0]
    outer_locals = "\n".join(f"    local {name} = 1" for name in names[:outer])
    inner_locals = "\n".join(f"        local {name} = 1" for name in names[outer:])
    bump = "\n".join(f"            {name} += 1" for name in written)
    # one statement per variable: a single sum of 255 terms nests deeper than the compiler recurses
    accumulate = "\n".join(f"            s += {name}" for name in names)
    return f"""
function make()
{outer_locals}
    local function middle()
{inner_locals}
        local function bump()
{bump}
        end
        local function sum()
            local s = 0
{accumulate}
            return s
        end
        return bump, sum, function() return {written[-1]} end
    end
    return middle()
end

function main()
    local bump, sum, last = make()
    printh(sum())
    bump()
    bump()
    printh(sum())
    printh(last())
    local bump2, sum2 = make()
    bump2()
    printh(sum2())
    printh(sum())
    return 0
end
"""


@pytest.mark.parametrize("outer, inner", [(20, 13), (40, 30), (128, 127)])
def test_closure_captures_many_variables(outer, inner, tmp_path, run_cart):
    total = outer + inner
    written = len(range(0, total, 3))
    run = run_cart(wide_closure(outer, inner), tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.split() == [str(total), str(total + 2 * written), "3", str(total + written), str(total + 2 * written)]


def test_closure_capturing_more_than_lua_allows_is_rejected():
    with pytest.raises(ResolveError, match="captures more than 255 variables"):
        compile_source(EVALUATOR, wide_closure(128, 128))
