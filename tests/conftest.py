import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

sys.path.insert(0, ".")

from lbw.c import KindChecks  # noqa: E402
from lbw.compile import compile_source  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
SANITIZED = ["gcc", "-std=gnu11", "-g", "-O0", "-fsanitize=address,undefined", "-fno-sanitize-recover=undefined",
             f"-I{ROOT / 'rt'}", f"-I{ROOT}"]
ASAN_OPTIONS = "verify_asan_link_order=0:detect_leaks=0"


class Runtime:
    """The runtime and the test runner, built with the sanitizers once per session for every test to link its own
    C against: compiling the runtime took most of each test's build."""

    def __init__(self, directory: Path):
        sources = [ROOT / "rt" / "rt.c", ROOT / "rt" / "builtins.c", ROOT / "fix32.c",
                   ROOT / "tests" / "lbw_support" / "exit_on_abort.c", ROOT / "tests" / "lbw_support" / "runner.c"]
        objects = [directory / f"{source.stem}.o" for source in sources]
        with ThreadPoolExecutor() as pool:
            builds = [pool.submit(subprocess.run, [*SANITIZED, "-c", str(source), "-o", str(target)],
                                  check=True, capture_output=True, text=True)
                      for source, target in zip(sources, objects)]
            for build in builds:
                build.result()
        *self.objects, self.runner = objects

    def build(self, sources: list[Path], exe: Path) -> Path:
        subprocess.run([*SANITIZED, *map(str, sources), *map(str, self.objects), "-lm", "-o", str(exe)],
                       check=True, capture_output=True, text=True)
        return exe

    def run(self, exe: Path, asan_options: str = ASAN_OPTIONS) -> subprocess.CompletedProcess:
        return subprocess.run([str(exe)], capture_output=True, text=True,
                              env=dict(os.environ, ASAN_OPTIONS=asan_options), timeout=60)

    def run_cart(self, src: str, directory: Path) -> subprocess.CompletedProcess:
        """Compiles `src`, builds it with the test runner and runs its main()."""
        c = directory / "cart.c"
        c.write_text(compile_source(src, test_hooks=True, kind_checks=KindChecks.CHECKED))
        return self.run(self.build([c, self.runner], directory / "cart"))


@pytest.fixture(scope="session")
def runtime(tmp_path_factory) -> Runtime:
    return Runtime(tmp_path_factory.mktemp("runtime"))


@pytest.fixture(scope="session")
def run_cart(runtime: Runtime):
    return runtime.run_cart
