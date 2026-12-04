"""Compiles a pico-8 cart's Lua to C for the lbw runtime.

usage: python -m lbw.compile cart.lua [--api header.h:MACRO:PREFIX:DIRECT]... > cart.c
"""
import argparse
import sys
from pathlib import Path

from .c import KindChecks
from .builtin_facts import BUILTINS
from .codegen import RT_DIR, Builtins, api_functions, builtin_names, direct_calls, generate
from .parser import parse
from .resolve import resolve


def builtins_from(apis: list[tuple[Path, str, str, str]]) -> Builtins:
    """The runtime's builtins plus each engine-provided API: a header, its X-macro list of functions named
    <prefix><name>, and its list of direct entries."""
    symbols = {name: f"rt_bi_{name}" for name in builtin_names(RT_DIR / "builtins.h", "RT_BUILTINS")}
    direct = {}
    facts = dict(BUILTINS)
    for header, macro, prefix, direct_macro in apis:
        for name, builtin in api_functions(header, macro).items():
            symbols[name] = f"{prefix}{name}"
            facts[name] = builtin
        for name, calls in direct_calls(header, direct_macro).items():
            if name not in symbols:
                raise ValueError(f"{header}: {direct_macro} names {name}, which isn't a builtin")
            direct[name] = calls
    return Builtins(symbols, direct, facts)


def compile_source(src: str, apis: list[tuple[Path, str, str, str]] = (), entry: str = "cart_exports",
                   source_name: str = "cart.lua", test_hooks: bool = False,
                   kind_checks: KindChecks = KindChecks.TRUSTED) -> str:
    tree = parse(src)
    res = resolve(tree)
    headers = [h.name for h, _, _, _ in apis]
    return generate(tree, res, builtins_from(list(apis)), headers, entry, source_name, test_hooks, kind_checks)


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("source", type=Path)
    p.add_argument("--api", action="append", default=[],
                   help="HEADER:MACRO:PREFIX:DIRECT, an X-macro list of engine functions named PREFIX<name> "
                        "and the list of their direct entries")
    p.add_argument("--entry", default="cart_exports", help="name of the generated entry function")
    p.add_argument("--test-hooks", action="store_true", help="also let the host call any global function by name")
    p.add_argument("--checked-kinds", action="store_true", help="test at runtime every kind the compiler relies on")
    args = p.parse_args()
    apis = []
    for spec in args.api:
        header, macro, prefix, direct = spec.split(":")
        apis.append((Path(header), macro, prefix, direct))
    sys.stdout.write(compile_source(args.source.read_text(encoding="utf-8"), apis, args.entry, args.source.name, args.test_hooks,
                                    KindChecks.CHECKED if args.checked_kinds else KindChecks.TRUSTED))


if __name__ == "__main__":
    main()
