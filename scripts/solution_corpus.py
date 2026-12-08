"""Dumps the solutions (lbw.solution) of a list of carts as an lbw tree finds them, and compares two such directories.

usage: python3 scripts/solution_corpus.py dump TREE OUT CART... [--api header.h:MACRO:PREFIX:DIRECT]... [--order ORDER]
                                               [--jobs N]
       python3 scripts/solution_corpus.py compare OLD NEW

dump runs TREE's own lbw, one process per cart, and writes OUT/<cart>.json, or OUT/<cart>.error with what the dump
said when it failed. compare lists, per cart and over all of them, every fact that got wider from OLD to NEW and those
that got narrower, and fails if any got wider or a cart OLD dumped has no dump in NEW.
"""
import argparse
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lbw.solution import Category, Direction, compare, from_json, report  # noqa: E402


def dump_one(tree: Path, out: Path, cart: Path, apis: list[str], order: str) -> bool:
    command = [sys.executable, "-m", "lbw.solution", "dump", str(cart.resolve()), "-o", str(out / f"{cart.stem}.json"),
               "--order", order, *(f"--api={api}" for api in apis)]
    # run from the tree, so it's that tree's lbw that solves
    done = subprocess.run(command, cwd=tree, capture_output=True, text=True)
    error = out / f"{cart.stem}.error"
    if done.returncode != 0:
        error.write_text(done.stderr)
        print(f"{cart.stem}: failed, see {error}", flush=True)
        return False
    error.unlink(missing_ok=True)
    print(f"{cart.stem}: dumped", flush=True)
    return True


def dump(tree: Path, out: Path, carts: list[Path], apis: list[str], order: str, jobs: int) -> int:
    out.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(jobs) as pool:
        done = list(pool.map(lambda cart: dump_one(tree, out, cart, apis, order), carts))
    return 0 if all(done) else 1


def compare_directories(old: Path, new: Path) -> int:
    olds = {path.stem: path for path in old.glob("*.json")}
    news = {path.stem: path for path in new.glob("*.json")}
    missing = sorted(olds.keys() - news.keys())
    totals: dict[tuple[Direction, Category], int] = {}
    widened = []
    for name in sorted(olds.keys() & news.keys()):
        before, after = from_json(olds[name].read_text()), from_json(news[name].read_text())
        changes = compare(before, after)
        report(before, after, changes, print)
        for change in changes:
            totals[change.direction, change.category] = totals.get((change.direction, change.category), 0) + 1
        if any(change.direction == Direction.WIDER for change in changes):
            widened.append(name)
    print(f"compared {len(olds.keys() & news.keys())} carts")
    for direction in Direction:
        counts = [f"{category.value} {count}" for (going, category), count in totals.items() if going == direction]
        print(f"  {direction.value}: {sum(count for (going, _), count in totals.items() if going == direction)}"
              + (f" ({', '.join(counts)})" if counts else ""))
    if widened:
        print(f"wider in: {' '.join(widened)}")
    if missing:
        print(f"no new dump of: {' '.join(missing)}")
    only_new = sorted(news.keys() - olds.keys())
    if only_new:
        print(f"no old dump of: {' '.join(only_new)}")
    return 1 if widened or missing else 0


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    commands = p.add_subparsers(dest="command", required=True)
    dumping = commands.add_parser("dump")
    dumping.add_argument("tree", type=Path, help="the lbw tree whose solver to run")
    dumping.add_argument("out", type=Path)
    dumping.add_argument("carts", type=Path, nargs="+", help=".p8 carts or .lua files")
    dumping.add_argument("--api", action="append", default=[])
    dumping.add_argument("--order", default="queued", help="as lbw.solution dump takes it")
    dumping.add_argument("--jobs", type=int, default=2)
    comparing = commands.add_parser("compare")
    comparing.add_argument("old", type=Path)
    comparing.add_argument("new", type=Path)
    args = p.parse_args()
    if args.command == "dump":
        return dump(args.tree.resolve(), args.out.resolve(), args.carts, args.api, args.order, args.jobs)
    return compare_directories(args.old, args.new)


if __name__ == "__main__":
    sys.exit(main())
