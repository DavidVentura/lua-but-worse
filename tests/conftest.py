import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from enum import Enum
from pathlib import Path

import pytest

sys.path.insert(0, ".")

from lbw.c import KindChecks  # noqa: E402
from lbw.compile import compile_source  # noqa: E402
from lbw.evaluate import evaluator_cache, load_evaluator  # noqa: E402
from lbw.folding import Folder  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
ASAN_OPTIONS = "verify_asan_link_order=0:detect_leaks=0"


class Sanitizers(Enum):
    # off by default: the output checks and the runtime's own reference checks catch nearly everything they do, at
    # a third of the run's time; worth turning on for work on the runtime and its memory handling
    OFF = ()
    ON = ("-fsanitize=address,undefined", "-fno-sanitize-recover=undefined")

    @staticmethod
    def from_environment() -> "Sanitizers":
        setting = os.environ.get("LBW_ASAN", "")
        if setting not in ("", "1"):
            raise pytest.UsageError(f"LBW_ASAN must be 1 or unset, not {setting!r}")
        return Sanitizers.ON if setting == "1" else Sanitizers.OFF


class Lifetimes(Enum):
    # checked by default: the runtime counts references to tables in frame storage and stops a cart when one outlives
    # its storage, which is what tests the compiler's proof; trusted is what the console runs, which retires them
    CHECKED = ("-DRT_CHECK_LOCAL_LIFETIMES",)
    TRUSTED = ()

    @staticmethod
    def from_environment() -> "Lifetimes":
        setting = os.environ.get("LBW_LOCAL_LIFETIMES", "checked")
        if setting not in ("checked", "trusted"):
            raise pytest.UsageError(f"LBW_LOCAL_LIFETIMES must be checked or trusted, not {setting!r}")
        return Lifetimes.CHECKED if setting == "checked" else Lifetimes.TRUSTED


class Runner(Enum):
    """How a test cart starts once its main chunk ran: by main() alone, or by _init() as the engine calls it, then
    main()."""
    MAIN = "runner"
    INIT = "init_runner"


class Runtime:
    """The runtime and the test runner, built once per session for every test to link its own C against: compiling
    the runtime took most of each test's build."""

    def __init__(self, directory: Path, sanitizers: Sanitizers, lifetimes: Lifetimes):
        self.sanitizers = sanitizers
        self.compile = ["gcc", "-std=gnu11", "-g", "-O0", *sanitizers.value, *lifetimes.value, f"-I{ROOT / 'rt'}",
                        f"-I{ROOT}"]
        sources = [ROOT / "rt" / "rt.c", ROOT / "rt" / "builtins.c", ROOT / "fix32.c",
                   ROOT / "tests" / "lbw_support" / "exit_on_crash.c"] \
            + [ROOT / "tests" / "lbw_support" / f"{runner.value}.c" for runner in Runner]
        objects = [directory / f"{source.stem}.o" for source in sources]
        with ThreadPoolExecutor() as pool:
            builds = [pool.submit(subprocess.run, [*self.compile, "-c", str(source), "-o", str(target)],
                                  check=True, capture_output=True, text=True)
                      for source, target in zip(sources, objects)]
            for build in builds:
                build.result()
        self.objects = objects[:-len(Runner)]
        self.runners = dict(zip(Runner, objects[-len(Runner):]))

    def build(self, sources: list[Path], exe: Path) -> Path:
        subprocess.run([*self.compile, *map(str, sources), *map(str, self.objects), "-lm", "-o", str(exe)],
                       check=True, capture_output=True, text=True)
        return exe

    def run(self, exe: Path, asan_options: str = ASAN_OPTIONS) -> subprocess.CompletedProcess:
        return subprocess.run([str(exe)], capture_output=True, text=True,
                              env=dict(os.environ, ASAN_OPTIONS=asan_options), timeout=60)

    def run_cart(self, src: str, directory: Path, runner: Runner = Runner.MAIN,
                 kind_checks: KindChecks = KindChecks.CHECKED) -> subprocess.CompletedProcess:
        """Compiles `src`, builds it with the test runner and runs its main()."""
        c = directory / "cart.c"
        c.write_text(compile_source(EVALUATOR, src, test_hooks=True, kind_checks=kind_checks))
        return self.run(self.build([c, self.runners[runner]], directory / "cart"))


SANITIZERS = pytest.StashKey[Sanitizers]()
LIFETIMES = pytest.StashKey[Lifetimes]()


def pytest_configure(config):
    config.stash[SANITIZERS] = Sanitizers.from_environment()
    config.stash[LIFETIMES] = Lifetimes.from_environment()


@pytest.fixture(scope="session")
def runtime(tmp_path_factory, pytestconfig) -> Runtime:
    return Runtime(tmp_path_factory.mktemp("runtime"), pytestconfig.stash[SANITIZERS], pytestconfig.stash[LIFETIMES])


@pytest.fixture(scope="session")
def run_cart(runtime: Runtime):
    return runtime.run_cart


EVALUATOR = load_evaluator(evaluator_cache())
# these tests look at lowering itself: no builtin is worked out at compile time
NO_FOLDING = Folder(EVALUATOR, {})


def lowered_analyses(res, solved, summaries):
    """The analyses of solved functions as compiling lowers them, and the lowered functions."""
    from lbw.controlflow import executable
    from lbw.types import FunctionAnalyses
    code = {fid: executable(function, summaries.flow, summaries.facts) for fid, function in solved.items()}
    lowered = {fid: found.function for fid, found in code.items()}
    return FunctionAnalyses(res, lowered, summaries, {fid: found.reach for fid, found in code.items()}), lowered


def unlowered_analyses(res, functions, summaries):
    """The analyses of functions taken as their own lowered code, each operation run where the solve ran it, so
    that what is looked at is what the solve found rather than what compiling keeps."""
    from lbw.flow_facts import Ran, operation_key
    from lbw.lattice import Body
    from lbw.types import FunctionAnalyses
    flow = summaries.flow
    reach = {fid: {context: Ran(frozenset(operation_key(op) for op in points.operations(function)),
                                frozenset(block.index for block in function.blocks if points.at(block, 0)),
                                frozenset(block.index for block in function.blocks
                                          if points.at(block, len(block.operations))))
                   for context in flow.body_contexts(fid, Body.GENERIC)
                   if (points := flow.context_points.get(context)) is not None}
             for fid, function in functions.items()}
    return FunctionAnalyses(res, functions, summaries, reach)


def emitted_functions(source, kind_checks=KindChecks.TRUSTED, test_hooks=True):
    """Each FunctionEmitter compiling source makes, once it has generated its function: what a pass of the emitter
    is given is then its function, flow facts and cart, as compiling made them."""
    from lbw.backend import FunctionEmitter
    found = []
    original = FunctionEmitter.generate

    def recording(self):
        lines = original(self)
        found.append(self)
        return lines

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(FunctionEmitter, "generate", recording)
        compile_source(EVALUATOR, source, test_hooks=test_hooks, kind_checks=kind_checks)
    # a cart whose code is folded is first compiled for the evaluator to run, so the last cart is the one compiled
    return [emitter for emitter in found if emitter.cart is found[-1].cart]


def emitted_function(source, name, kind_checks=KindChecks.TRUSTED, test_hooks=True, body=None):
    """The one body of the function of this name compiling source emits, the main chunk's for None; of a function
    with two (Body), the one asked for."""
    found = [emitter for emitter in emitted_functions(source, kind_checks, test_hooks)
             if (emitter.info is emitter.cart.res.main if name is None
                 else emitter.info.node is not None and emitter.info.node.name == name)
             and (body is None or emitter.body == body)]
    assert len(found) == 1, f"{len(found)} bodies of {name}"
    return found[0]
