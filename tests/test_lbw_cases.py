"""Behavioural tests for the lbw compiler: each test_cases/*/*/<name>.lua must print <name>.out when its
main() runs. The generated C is built with ASan and UBSan, so memory errors fail the test too."""
import glob
import subprocess
from pathlib import Path

import pytest

from lbw.c import KindChecks
from lbw.compile import compile_source
from conftest import EVALUATOR

ROOT = Path(__file__).resolve().parent.parent


def cases():
    for lua in sorted(glob.glob(str(ROOT / "test_cases" / "*" / "*" / "*.lua"))):
        lua = Path(lua)
        out = lua.with_suffix(".out")
        if out.exists():
            yield pytest.param(lua, out, id=f"{lua.parent.parent.name}/{lua.parent.name}/{lua.stem}")


# a release build trusts what a checking build verifies, and compiles accesses differently for it
@pytest.mark.parametrize("kind_checks", [KindChecks.CHECKED, KindChecks.TRUSTED], ids=["checked", "trusted"])
@pytest.mark.parametrize("lua, expected", cases())
def test_case(lua: Path, expected: Path, tmp_path: Path, run_cart, kind_checks: KindChecks):
    run = run_cart(lua.read_text(encoding="utf-8"), tmp_path, kind_checks=kind_checks)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.strip().splitlines() == expected.read_text().strip().splitlines()


# the cart's file name goes into #line directives as a C string, so quotes and backslashes in it must be escaped
def test_source_name_is_escaped_in_line_directives(tmp_path):
    name = 'we"ird\\cart.lua'
    c = tmp_path / "cart.c"
    c.write_text(compile_source(EVALUATOR, "function main() print(1) end", source_name=name))
    run = subprocess.run(["gcc", "-std=gnu11", "-E", f"-I{ROOT / 'rt'}", str(c)], capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    assert '"we\\"ird\\\\cart.lua"' in run.stdout
