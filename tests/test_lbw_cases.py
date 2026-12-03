"""Behavioural tests for the lbw compiler: each test_cases/*/*/<name>.lua must print <name>.out when its
main() runs. The generated C is built with ASan and UBSan, so memory errors fail the test too."""
import glob
import os
import subprocess
from pathlib import Path

import pytest

from lbw.c import KindChecks
from lbw.compile import compile_source

ROOT = Path(__file__).resolve().parent.parent
RUNTIME = [ROOT / "rt" / "rt.c", ROOT / "rt" / "builtins.c", ROOT / "fix32.c"]
RUNNER = ROOT / "tests" / "lbw_support" / "runner.c"


def cases():
    for lua in sorted(glob.glob(str(ROOT / "test_cases" / "*" / "*" / "*.lua"))):
        lua = Path(lua)
        out = lua.with_suffix(".out")
        if out.exists():
            yield pytest.param(lua, out, id=f"{lua.parent.parent.name}/{lua.parent.name}/{lua.stem}")


def run_cart(src: str, tmp_path: Path) -> subprocess.CompletedProcess:
    """Compiles `src`, builds it sanitized with the test runner and runs its main()."""
    c = tmp_path / "cart.c"
    c.write_text(compile_source(src, test_hooks=True, kind_checks=KindChecks.CHECKED))
    exe = tmp_path / "cart"
    subprocess.run(["gcc", "-std=gnu11", "-g", "-O0", "-fsanitize=address,undefined", "-fno-sanitize-recover=undefined",
                    f"-I{ROOT / 'rt'}", str(c), str(RUNNER), *map(str, RUNTIME), "-lm", "-o", str(exe)],
                   check=True, capture_output=True, text=True)
    env = dict(os.environ, ASAN_OPTIONS="verify_asan_link_order=0:detect_leaks=0")
    return subprocess.run([str(exe)], capture_output=True, text=True, env=env, timeout=60)


@pytest.mark.parametrize("lua, expected", cases())
def test_case(lua: Path, expected: Path, tmp_path: Path):
    run = run_cart(lua.read_text(encoding="utf-8"), tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.strip().splitlines() == expected.read_text().strip().splitlines()


# the cart's file name goes into #line directives as a C string, so quotes and backslashes in it must be escaped
def test_source_name_is_escaped_in_line_directives(tmp_path):
    name = 'we"ird\\cart.lua'
    c = tmp_path / "cart.c"
    c.write_text(compile_source("function main() print(1) end", source_name=name))
    run = subprocess.run(["gcc", "-std=gnu11", "-E", f"-I{ROOT / 'rt'}", str(c)], capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    assert '"we\\"ird\\\\cart.lua"' in run.stdout
