"""A cart compiles to the same C, and solves to the same facts, every time: nothing the compiler orders may follow an
object's address or a string's hash, both of which change from one process to the next."""
import os
import re
import subprocess
import sys

import pytest

from test_lbw_cases import ROOT

CONSOLE = (ROOT.parent / "src" / "console_api.h", "CONSOLE_API", "p8_", "CONSOLE_DIRECT_API")
# terranova is the console's own; the others are BBS carts a checkout downloads into extra/, with many constructors
# whose tables differ in layout and many functions, which is where an order taken from addresses shows
CARTS = (ROOT.parent / "carts" / "terranova.p8", ROOT.parent / "extra" / "uppercasserole_slimeclimb-2.p8",
         ROOT.parent / "extra" / "mot_pool-23.p8", ROOT.parent / "extra" / "mot_airpicogame-3.p8")

# compiles the cart on stdin after freeing a different scattering of small objects for each run, so that the
# compiler's objects take up the holes left in another order and their addresses are ordered differently
COMPILE = """
import random, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from lbw.compile import compile_source
from lbw.evaluate import evaluator_cache, load_evaluator
scattered = random.Random(int(sys.argv[2]))
held = [bytearray(scattered.randrange(1, 480)) for _ in range(200000)]
scattered.shuffle(held)
del held[:len(held) // 2]
header, macro, prefix, direct = sys.argv[3].split(":")
sys.stdout.write(compile_source(load_evaluator(evaluator_cache()), sys.stdin.read(),
                                [(Path(header), macro, prefix, direct)]))
"""


# dumps what the solve finds of the cart on stdin, the scattering done before lbw is imported, so that its own
# objects (each Primitive and IndexMode, the console's names) land at other addresses too
DUMP = """
import random, sys
scattered = random.Random(int(sys.argv[2]))
held = [bytearray(scattered.randrange(1, 480)) for _ in range(200000)]
scattered.shuffle(held)
del held[:len(held) // 2]
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from lbw.evaluate import evaluator_cache, load_evaluator
from lbw.solution import dump, to_json
header, macro, prefix, direct = sys.argv[3].split(":")
sys.stdout.write(to_json(dump(load_evaluator(evaluator_cache()), sys.stdin.read(), "cart",
                              [(Path(header), macro, prefix, direct)])))
"""
# the console's own carts the solve has the most to decide in at rest: contexts keyed by what factories are given,
# calls kept apart, folds of constant strings
SOLVED_CARTS = tuple(ROOT.parent / "carts" / f"{name}.p8" for name in ("terranova", "nano_villager", "rockets"))


def cart_lua(cart) -> str:
    text = cart.read_text(encoding="utf-8")
    start = text.index("\n__lua__\n") + len("\n__lua__\n")
    end = re.compile(r"^__\w+__$", re.MULTILINE).search(text, start)
    return text[start:end.start() if end else len(text)]


def printed(lua: str, run: int, script: str) -> str:
    """What script prints of lua in a process of its own, each run under another hash seed and scattering."""
    environment = dict(os.environ, PYTHONHASHSEED=str(run))
    done = subprocess.run([sys.executable, "-c", script, str(ROOT), str(run), ":".join(map(str, CONSOLE))],
                          input=lua, capture_output=True, text=True, env=environment, timeout=300)
    assert done.returncode == 0, done.stderr
    return done.stdout


@pytest.mark.parametrize("cart", CARTS, ids=lambda cart: cart.stem)
def test_a_cart_compiles_to_the_same_c_in_every_process(cart):
    if not cart.exists():
        pytest.skip(f"{cart} isn't downloaded")
    lua = cart_lua(cart)
    first, *others = [printed(lua, run, COMPILE) for run in range(3)]
    for other in others:
        assert other == first


@pytest.mark.parametrize("cart", SOLVED_CARTS, ids=lambda cart: cart.stem)
def test_what_the_solve_finds_of_a_cart_is_the_same_in_every_process(cart):
    lua = cart_lua(cart)
    first, *others = [printed(lua, run, DUMP) for run in range(3)]
    for other in others:
        assert other == first
