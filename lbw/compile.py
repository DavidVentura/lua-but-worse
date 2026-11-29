"""Compiles a pico-8 cart's Lua to C for the lbw runtime.

usage: python -m lbw.compile cart.lua [--api header.h:MACRO]... > cart.c
"""
import argparse
import sys
from pathlib import Path

from .codegen import RT_DIR, builtin_names, generate
from .parser import parse
from .resolve import resolve


def builtins_from(apis: list[tuple[Path, str, str]]) -> dict[str, str]:
    """pico-8 name -> C symbol, for the runtime's builtins plus any engine-provided API lists."""
    symbols = {name: f"rt_bi_{name}" for name in builtin_names(RT_DIR / "builtins.h", "RT_BUILTINS")}
    for header, macro, prefix in apis:
        for name in builtin_names(header, macro):
            symbols[name] = f"{prefix}{name}"
    return symbols


def compile_source(src: str, apis: list[tuple[Path, str, str]] = (), entry: str = "cart_exports",
                   source_name: str = "cart.lua", test_hooks: bool = False) -> str:
    tree = parse(src)
    res = resolve(tree)
    headers = [h.name for h, _, _ in apis]
    return generate(tree, res, builtins_from(list(apis)), headers, entry, source_name, test_hooks)


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("source", type=Path)
    p.add_argument("--api", action="append", default=[],
                   help="HEADER:MACRO:PREFIX, an X-macro list of engine functions named PREFIX<name>")
    p.add_argument("--entry", default="cart_exports", help="name of the generated entry function")
    p.add_argument("--test-hooks", action="store_true", help="also let the host call any global function by name")
    args = p.parse_args()
    apis = []
    for spec in args.api:
        header, macro, prefix = spec.split(":")
        apis.append((Path(header), macro, prefix))
    sys.stdout.write(compile_source(args.source.read_text(encoding="utf-8"), apis, args.entry, args.source.name, args.test_hooks))


if __name__ == "__main__":
    main()
