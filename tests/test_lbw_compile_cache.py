"""lbw/compile_cache.py: a compile is kept by everything its C depends on, and given back as compiling would give it."""
import multiprocessing
import os
import shutil
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from lbw import compile_cache
from lbw.c import KindChecks
from lbw.cartfold import Folding
from lbw.compile import CompiledCart
from lbw.compile_cache import (CachedFailure, CompileInputs, DiskCache, ROOT, cached_compile, compiler_identity,
                               entry_key)
from lbw.parser import ParseError
from lbw.valueflow import CartNames
from conftest import EVALUATOR
from test_lbw_call_coverage import CONSOLE

CART = '''
function _init() x = 1 end
function _update() if btn(0) then load("#other_cart") end end
function _draw() print(x) end
'''
INPUTS = CompileInputs(CART, (CONSOLE,), "cart_exports", "cart.lua", False, KindChecks.TRUSTED,
                       Folding.BUILTINS_AND_FUNCTIONS)


class Compiles:
    """A compile that counts how often it ran, giving `outcome` or raising it."""

    def __init__(self, outcome):
        self.outcome = outcome
        self.runs = 0

    def __call__(self, evaluator) -> CompiledCart:
        self.runs += 1
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


@pytest.fixture(scope="module")
def identity():
    return compiler_identity(ROOT)


def no_folds_unanswered():
    evaluator = SimpleNamespace(unanswered_folds=0)
    return lambda: evaluator


def test_a_compile_kept_is_given_back_whole_without_compiling_again(tmp_path, identity):
    cache = DiskCache(tmp_path, identity)
    compiled = cached_compile(cache, lambda: EVALUATOR, INPUTS)
    assert compiled.cart_names.names == frozenset({b"#other_cart"})
    never = Compiles(AssertionError("compiled again"))
    assert cache.compiled(INPUTS, no_folds_unanswered(), never) == compiled
    assert never.runs == 0


@pytest.mark.parametrize("changed", [
    replace(INPUTS, src=CART + " "),
    replace(INPUTS, apis=()),
    replace(INPUTS, entry="other_exports"),
    replace(INPUTS, source_name="other.lua"),
    replace(INPUTS, test_hooks=True),
    replace(INPUTS, kind_checks=KindChecks.CHECKED),
    replace(INPUTS, folding=Folding.BUILTINS),
], ids=["cart", "apis", "entry", "source_name", "test_hooks", "kind_checks", "folding"])
def test_a_change_to_any_input_is_another_compile(tmp_path, identity, changed):
    cache = DiskCache(tmp_path, identity)
    compiled = CompiledCart("int c;", CartNames(frozenset(), False))
    cache.compiled(INPUTS, no_folds_unanswered(), Compiles(compiled))
    again = Compiles(compiled)
    cache.compiled(changed, no_folds_unanswered(), again)
    assert again.runs == 1


def test_a_change_to_what_an_api_header_holds_is_another_compile(tmp_path, identity):
    header = tmp_path / CONSOLE[0].name
    header.write_bytes(CONSOLE[0].read_bytes())
    inputs = replace(INPUTS, apis=((header, *CONSOLE[1:]),))
    before = entry_key(identity, inputs)
    header.write_bytes(CONSOLE[0].read_bytes() + b"\n")
    assert entry_key(identity, inputs) != before


def test_a_change_to_any_file_of_the_compiler_is_another_compiler(tmp_path, identity):
    copy = tmp_path / "lbw-copy"
    for directory in compile_cache.COMPILER_DIRECTORIES:
        shutil.copytree(ROOT / directory, copy / directory, ignore=shutil.ignore_patterns("__pycache__"))
    for name in compile_cache.COMPILER_FILES:
        shutil.copyfile(ROOT / name, copy / name)
    assert compiler_identity(copy) == identity
    files = [path for directory in compile_cache.COMPILER_DIRECTORIES for path in (copy / directory).iterdir()]
    files += [copy / name for name in compile_cache.COMPILER_FILES]
    assert {"evaluate.c", "compile.py", "builtin_facts.py", "slot_kinds.h", "builtins.c", "fix32.h"} <= \
        {path.name for path in files}
    for path in files:
        original = path.read_bytes()
        path.write_bytes(original + b"\n")
        assert compiler_identity(copy) != identity, path
        path.write_bytes(original)
    added = copy / "lbw" / "added.py"
    added.write_text("")
    assert compiler_identity(copy) != identity


def test_a_compile_that_failed_fails_again_with_what_it_failed_with(tmp_path, identity):
    cache = DiskCache(tmp_path, identity)
    inputs = replace(INPUTS, src="function _update( end")
    with pytest.raises(ParseError) as first:
        cached_compile(cache, lambda: EVALUATOR, inputs)
    never = Compiles(AssertionError("compiled again"))
    with pytest.raises(CachedFailure) as again:
        cache.compiled(inputs, no_folds_unanswered(), never)
    assert never.runs == 0
    assert f"lbw.parser.ParseError: {first.value}" in str(again.value)
    assert "lbw/parser.py" in str(again.value)


@pytest.mark.parametrize("failure", [MemoryError(), RecursionError(), OSError("disk"),
                                     subprocess.CalledProcessError(1, "gcc"), RuntimeError("fold cart didn't start")],
                         ids=lambda failure: type(failure).__name__)
def test_a_failure_of_the_machine_rather_than_the_cart_is_not_kept(tmp_path, identity, failure):
    cache = DiskCache(tmp_path, identity)
    for _ in range(2):
        compiles = Compiles(failure)
        with pytest.raises(type(failure)):
            cache.compiled(INPUTS, no_folds_unanswered(), compiles)
        assert compiles.runs == 1
    assert list(tmp_path.iterdir()) == []


def test_a_compile_in_which_a_fold_went_unanswered_is_not_kept(tmp_path, identity):
    cache = DiskCache(tmp_path, identity)
    evaluator = no_folds_unanswered()
    compiled = CompiledCart("int c;", CartNames(frozenset(), False))

    def timed_out(loaded):
        loaded.unanswered_folds += 1
        return compiled

    assert cache.compiled(INPUTS, evaluator, timed_out) == compiled
    again = Compiles(compiled)
    cache.compiled(INPUTS, evaluator, again)
    assert again.runs == 1


def test_eviction_drops_what_was_used_longest_ago(tmp_path, identity, monkeypatch):
    cache = DiskCache(tmp_path, identity)
    # random text, which compression keeps about as long
    compiled = CompiledCart(os.urandom(500).hex(), CartNames(frozenset(), False))
    inputs = [replace(INPUTS, src=f"-- {i}") for i in range(5)]
    for i, each in enumerate(inputs[:4]):
        cache.compiled(each, no_folds_unanswered(), Compiles(compiled))
        os.utime(tmp_path / entry_key(identity, each), (i, i))
    # using the oldest makes it the newest
    cache.compiled(inputs[0], no_folds_unanswered(), Compiles(AssertionError("compiled again")))
    size = (tmp_path / entry_key(identity, inputs[0])).stat().st_size
    monkeypatch.setattr(compile_cache, "CAPACITY", 3 * size)
    monkeypatch.setattr(compile_cache, "EVICTED_TO", 2 * size)
    cache.compiled(inputs[4], no_folds_unanswered(), Compiles(compiled))
    assert {path.name for path in tmp_path.iterdir()} == {entry_key(identity, inputs[0]),
                                                          entry_key(identity, inputs[4])}


def write_and_read(directory: Path, identity, compiled: CompiledCart, times: int):
    cache = DiskCache(directory, identity)
    for _ in range(times):
        # each time a miss for some writers and a hit for others, which may read what another is replacing
        (directory / entry_key(identity, INPUTS)).unlink(missing_ok=True)
        assert cache.compiled(INPUTS, no_folds_unanswered(), lambda _: compiled) == compiled


def test_builds_writing_one_compile_at_once_leave_it_whole(tmp_path, identity):
    # large enough that a write takes several system calls
    compiled = CompiledCart(os.urandom(1 << 20).hex(), CartNames(frozenset({b"#a"}), True))
    context = multiprocessing.get_context("fork")
    writers = [context.Process(target=write_and_read, args=(tmp_path, identity, compiled, 5)) for _ in range(4)]
    for writer in writers:
        writer.start()
    for writer in writers:
        writer.join()
    assert [writer.exitcode for writer in writers] == [0] * len(writers)
    assert [path.name for path in tmp_path.iterdir()] == [entry_key(identity, INPUTS)]
    never = Compiles(AssertionError("compiled again"))
    assert DiskCache(tmp_path, identity).compiled(INPUTS, no_folds_unanswered(), never) == compiled


COMPILE = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from lbw.compile_cache import CompileInputs, cache_from_environment, cached_compile
from test_lbw_compile_cache import INPUTS
from conftest import EVALUATOR
sys.stdout.write(cached_compile(cache_from_environment(), lambda: EVALUATOR, INPUTS).c)
"""


def test_a_process_keeps_its_compiles_where_lbw_cache_says(tmp_path):
    cache = tmp_path / "cache"
    command = [sys.executable, "-c", COMPILE, str(ROOT)]
    environment = dict(os.environ, LBW_CACHE=str(cache))
    tests = Path(__file__).parent
    first = subprocess.run(command, cwd=tests, env=environment, capture_output=True, text=True, timeout=300)
    assert first.returncode == 0, first.stderr
    assert len(list(cache.iterdir())) == 1
    again = subprocess.run(command, cwd=tests, env=environment, capture_output=True, text=True, timeout=300)
    assert again.returncode == 0, again.stderr
    assert again.stdout == first.stdout
    uncached = subprocess.run(command, cwd=tests, env={k: v for k, v in os.environ.items() if k != "LBW_CACHE"},
                              capture_output=True, text=True, timeout=300)
    assert uncached.stdout == first.stdout


def test_a_kept_compile_loads_no_evaluator(tmp_path, identity):
    cache = DiskCache(tmp_path, identity)
    compiled = CompiledCart("int c;", CartNames(frozenset(), False))
    cache.compiled(INPUTS, no_folds_unanswered(), Compiles(compiled))

    def unloadable():
        raise AssertionError("loaded the evaluator")

    assert cached_compile(cache, unloadable, INPUTS) == compiled


def test_a_relative_cache_directory_is_refused(monkeypatch):
    monkeypatch.setenv("LBW_CACHE", "lbw-cache")
    with pytest.raises(ValueError, match="absolute"):
        compile_cache.cache_from_environment()
