"""Compiles a pico-8 cart's Lua to C for the lbw runtime.

usage: python -m lbw.compile cart.lua [--api header.h:MACRO:PREFIX:DIRECT]... > cart.c
"""
import argparse
import gc
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Sequence

from .c import KindChecks
from .builtin_facts import BUILTINS
from .results import VARYING
from .cartfold import Folding
from .codegen import RT_DIR, BuiltinFunction, Builtins, CartGen, api_functions, builtin_names, direct_calls
from .parser import parse
from .resolve import resolve_cart
from .evaluate import Evaluator, evaluator_cache, load_evaluator
from .valueflow import CartNames, Worklist, WorklistOrder


def builtins_from(evaluator: Evaluator, apis: list[tuple[Path, str, str, str]]) -> Builtins:
    """The runtime's builtins plus each engine-provided API: a header, its X-macro list of functions named
    <prefix><name>, and its list of direct entries."""
    names = builtin_names(RT_DIR / "builtins.h", "RT_BUILTINS")
    if set(names) != set(BUILTINS):
        raise ValueError(f"builtin_facts must describe exactly the runtime's builtins: it lacks "
                         f"{sorted(set(names) - set(BUILTINS))} and has {sorted(set(BUILTINS) - set(names))} besides")
    functions = {name: BuiltinFunction(f"rt_bi_{name}", BUILTINS[name]) for name in names}
    direct = {}
    for header, macro, prefix, direct_macro in apis:
        for name, builtin in api_functions(header, macro).items():
            if name in functions:
                raise ValueError(f"{header}: {macro} names {name}, which is already a builtin")
            functions[name] = BuiltinFunction(f"{prefix}{name}", builtin)
        for name, calls in direct_calls(header, direct_macro).items():
            if name not in functions:
                raise ValueError(f"{header}: {direct_macro} names {name}, which isn't a builtin")
            # which entry a call takes decides how many results it gives only where they vary, and that choice is
            # made before the constants a words entry reads are known
            varies = functions[name].facts.results_for(VARYING, 0) == VARYING
            if varies and any(call.entry.words is not None for call in calls):
                raise ValueError(f"{header}: {name} gives a varying number of results, so no entry of it takes words")
            direct[name] = calls
    return Builtins(functions, direct, evaluator)


# the analyses keep millions of objects for a large cart, and each collection of the older generations walks them
# all, again and again as the value flow grows, while what a compile leaves to collect is freed by reference counting
# as soon as it's done: no structure it builds is a cycle that holds much
@contextmanager
def collections_paused() -> Iterator[None]:
    enabled = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if enabled:
            gc.enable()


@dataclass(frozen=True)
class CompiledCart:
    c: str
    # the carts its load() and reload() calls can name, which a game made of several carts installs beside it
    cart_names: CartNames


def generated_cart(evaluator: Evaluator, src: str, apis: Sequence[tuple[Path, str, str, str]] = (),
                   entry: str = "cart_exports", source_name: str = "cart.lua", test_hooks: bool = False,
                   kind_checks: KindChecks = KindChecks.TRUSTED, folding: Folding = Folding.BUILTINS_AND_FUNCTIONS,
                   order: WorklistOrder = Worklist.QUEUED) -> tuple[CartGen, str]:
    """The cart's C, and what generated it, which keeps what every analysis on the way found."""
    tree, res = resolve_cart(parse(src))
    headers = [h.name for h, _, _, _ in apis]
    cart = CartGen(tree, res, builtins_from(evaluator, list(apis)), headers, source_name, test_hooks, kind_checks,
                   folding, order=order)
    return cart, cart.generate(entry)


def compile_cart(evaluator: Evaluator, src: str, apis: Sequence[tuple[Path, str, str, str]] = (), entry: str = "cart_exports",
                 source_name: str = "cart.lua", test_hooks: bool = False,
                 kind_checks: KindChecks = KindChecks.TRUSTED,
                 folding: Folding = Folding.BUILTINS_AND_FUNCTIONS) -> CompiledCart:
    with collections_paused():
        cart, c = generated_cart(evaluator, src, apis, entry, source_name, test_hooks, kind_checks, folding)
        flow = cart.type_summaries.flow
        assert flow is not None, "generating a cart solves its value flow"
        return CompiledCart(c, flow.cart_names)


def compile_source(evaluator: Evaluator, src: str, apis: Sequence[tuple[Path, str, str, str]] = (), entry: str = "cart_exports",
                   source_name: str = "cart.lua", test_hooks: bool = False,
                   kind_checks: KindChecks = KindChecks.TRUSTED,
                   folding: Folding = Folding.BUILTINS_AND_FUNCTIONS) -> str:
    return compile_cart(evaluator, src, apis, entry, source_name, test_hooks, kind_checks, folding).c


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("source", type=Path)
    p.add_argument("--api", action="append", default=[],
                   help="HEADER:MACRO:PREFIX:DIRECT, an X-macro list of engine functions named PREFIX<name> "
                        "and the list of their direct entries")
    p.add_argument("--entry", default="cart_exports", help="name of the generated entry function")
    p.add_argument("--test-hooks", action="store_true", help="also let the host call any global function by name")
    p.add_argument("--checked-kinds", action="store_true", help="test at runtime every kind the compiler relies on")
    p.add_argument("--cache", type=Path, default=evaluator_cache(),
                   help="where the runtime the compiler runs builtins in is built and kept")
    args = p.parse_args()
    apis = []
    for spec in args.api:
        header, macro, prefix, direct = spec.split(":")
        apis.append((Path(header), macro, prefix, direct))
    sys.stdout.write(compile_source(load_evaluator(args.cache), args.source.read_text(encoding="utf-8"), apis, args.entry, args.source.name, args.test_hooks,
                                    KindChecks.CHECKED if args.checked_kinds else KindChecks.TRUSTED))


if __name__ == "__main__":
    main()
