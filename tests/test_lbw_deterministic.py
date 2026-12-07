"""A cart compiles to the same C every time: nothing the compiler orders may follow an object's address or a string's
hash, both of which change from one process to the next."""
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


def cart_lua(cart) -> str:
    text = cart.read_text(encoding="utf-8")
    start = text.index("\n__lua__\n") + len("\n__lua__\n")
    end = re.compile(r"^__\w+__$", re.MULTILINE).search(text, start)
    return text[start:end.start() if end else len(text)]


def compiled(lua: str, run: int) -> str:
    environment = dict(os.environ, PYTHONHASHSEED=str(run))
    done = subprocess.run([sys.executable, "-c", COMPILE, str(ROOT), str(run), ":".join(map(str, CONSOLE))],
                          input=lua, capture_output=True, text=True, env=environment, timeout=300)
    assert done.returncode == 0, done.stderr
    return done.stdout


@pytest.mark.parametrize("cart", CARTS, ids=lambda cart: cart.stem)
def test_a_cart_compiles_to_the_same_c_in_every_process(cart):
    if not cart.exists():
        pytest.skip(f"{cart} isn't downloaded")
    lua = cart_lua(cart)
    first, *others = [compiled(lua, run) for run in range(3)]
    for other in others:
        assert other == first
