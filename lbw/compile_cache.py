"""Compiles kept by a digest of everything their C depends on, in a directory every build on the machine shares, so a
cart one build compiled isn't compiled again by another: the console's build of the tree a host build compiled, or any
build of a commit another checkout built before.

What runs the compiler for a build (scripts/compile_native_carts.py in picopico) compiles through it, as a compiler
launcher would; the build still decides when a cart compiles. LBW_CACHE names the directory; unset, nothing is kept.
A compile kept is what compile_cart gives: its C and the carts it can load, or the failure it ended in, raised again
as a CachedFailure that carries the original traceback.
"""
import hashlib
import json
import os
import platform
import struct
import subprocess
import sys
import tempfile
import traceback
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from .c import KindChecks
from .cartfold import Folding
from .compile import CompiledCart, compile_cart
from .evaluate import COMPILE, Evaluator
from .valueflow import CartNames

if TYPE_CHECKING:
    from _hashlib import HASH

ENVIRONMENT = "LBW_CACHE"
# entries are a cart's C compressed, a few hundred kilobytes, so this keeps thousands of compiles
CAPACITY = 5 << 30
# eviction frees this much below the capacity at once, so a full cache doesn't scan itself after every compile
EVICTED_TO = CAPACITY * 9 // 10
ROOT = Path(__file__).resolve().parent.parent
# what the compiler reads, under its root: its modules, the evaluator's C, and the runtime it builds the evaluator
# from and reads the builtins and slot kinds of
COMPILER_DIRECTORIES = ("lbw", "rt")
COMPILER_FILES = ("fix32.c", "fix32.h")
# failures that tell of the machine rather than the cart, which another run of the same compile may not have
ENVIRONMENTAL = (MemoryError, RecursionError, OSError, subprocess.SubprocessError, RuntimeError)


@dataclass(frozen=True)
class CompileInputs:
    """Everything a compile is given; with the compiler's own sources and the tools it runs, all its C depends on."""
    src: str
    apis: tuple[tuple[Path, str, str, str], ...]
    entry: str
    source_name: str
    test_hooks: bool
    kind_checks: KindChecks
    folding: Folding


class CachedFailure(Exception):
    """A compile that failed when it was kept, failing again: its message is the traceback it failed with then."""


@dataclass(frozen=True)
class Failure:
    traceback: str


Outcome = CompiledCart | Failure


@dataclass(frozen=True)
class CompilerIdentity:
    """A digest of the compiler's sources and the tools whose behaviour its output depends on: the Python running it
    and the C compiler that builds the evaluator, whose runtime works out the calls it folds."""
    digest: bytes


def compiler_identity(root: Path) -> CompilerIdentity:
    digest = hashlib.sha256()
    listed = [path for directory in COMPILER_DIRECTORIES for path in (root / directory).iterdir() if path.is_file()]
    for path in sorted([*listed, *(root / name for name in COMPILER_FILES)]):
        update_field(digest, str(path.relative_to(root)).encode())
        update_field(digest, path.read_bytes())
    gcc = subprocess.run([COMPILE[0], "--version"], capture_output=True, check=True).stdout
    update_field(digest, gcc)
    # the micro version and not the build: distributions build one release alike
    python = (sys.implementation.name, *sys.version_info[:4], platform.machine(), struct.calcsize("P"))
    update_field(digest, repr(python).encode())
    return CompilerIdentity(digest.digest())


def update_field(digest: "HASH", data: bytes) -> None:
    # each field's length first, so no two sequences of fields hash the same bytes
    digest.update(len(data).to_bytes(8, "little"))
    digest.update(data)


def entry_key(identity: CompilerIdentity, inputs: CompileInputs) -> str:
    digest = hashlib.sha256(identity.digest)
    update_field(digest, inputs.src.encode("utf-8"))
    for header, macro, prefix, direct in inputs.apis:
        # the C includes a header by its name, and its functions come from what it holds
        update_field(digest, header.name.encode())
        update_field(digest, header.read_bytes())
        update_field(digest, json.dumps([macro, prefix, direct]).encode())
    update_field(digest, json.dumps([len(inputs.apis), inputs.entry, inputs.source_name, inputs.test_hooks,
                                     inputs.kind_checks.name, inputs.folding.name]).encode())
    return digest.hexdigest()


def encoded(outcome: Outcome) -> bytes:
    match outcome:
        case CompiledCart(c, CartNames(names, unknown)):
            # names are bytes, which latin-1 keeps one for one
            return _compressed({"compiled": {"c": c, "names": sorted(name.decode("latin-1") for name in names),
                                             "unknown": unknown}})
        case Failure(text):
            return _compressed({"failed": {"traceback": text}})
    raise AssertionError(outcome)


def _compressed(document: dict[str, dict[str, object]]) -> bytes:
    return zlib.compress(json.dumps(document).encode("utf-8"))


def decoded(data: bytes) -> Outcome:
    document = json.loads(zlib.decompress(data))
    match document:
        case {"compiled": {"c": str(c), "names": list(names), "unknown": bool(unknown)}} \
                if all(isinstance(name, str) for name in names):
            return CompiledCart(c, CartNames(frozenset(name.encode("latin-1") for name in names), unknown))
        case {"failed": {"traceback": str(text)}}:
            return Failure(text)
    raise ValueError(f"a compile cache entry of an unknown form: {sorted(document)}")


def given(outcome: Outcome) -> CompiledCart:
    match outcome:
        case CompiledCart():
            return outcome
        case Failure(text):
            raise CachedFailure(f"the compile failed when it was cached:\n{text}")


@dataclass(frozen=True)
class Uncached:
    pass


@dataclass(frozen=True)
class DiskCache:
    directory: Path
    identity: CompilerIdentity

    def compiled(self, inputs: CompileInputs, evaluator: Callable[[], Evaluator],
                 compile: Callable[[Evaluator], CompiledCart]) -> CompiledCart:
        path = self.directory / entry_key(self.identity, inputs)
        try:
            file = open(path, "rb")
        except FileNotFoundError:
            return self.compiled_anew(path, evaluator(), compile)
        # read and marked through the one open file, as another build may evict or replace the entry by its name
        # between the two
        with file:
            data = file.read()
            # its time is when it was last used, which eviction goes by
            os.utime(file.fileno())
        return given(decoded(data))

    def compiled_anew(self, path: Path, evaluator: Evaluator,
                      compile: Callable[[Evaluator], CompiledCart]) -> CompiledCart:
        # a call whose fold ran out of time or memory leaves the call to the cart, which on a less busy machine or
        # with more memory it may not have: what such a compile gives isn't the inputs' alone
        unanswered = evaluator.unanswered_folds
        try:
            compiled = compile(evaluator)
        except ENVIRONMENTAL:
            raise
        except Exception:
            if evaluator.unanswered_folds == unanswered:
                self.store(path, Failure(traceback.format_exc()))
            raise
        if evaluator.unanswered_folds == unanswered:
            self.store(path, compiled)
        return compiled

    def store(self, path: Path, outcome: Outcome) -> None:
        data = encoded(outcome)
        # named by the system, as a container's process ids are another's on the host
        descriptor, partial = tempfile.mkstemp(dir=self.directory, prefix=f".{path.name}.", suffix=".partial")
        with open(descriptor, "wb") as file:
            # the directory's owner owns its entries, so a build running as root in a container leaves entries the
            # owner's own builds can mark as used and evict
            owner = self.directory.stat()
            os.fchown(file.fileno(), owner.st_uid, owner.st_gid)
            file.write(data)
        # whole or not at all, for every build reading it at once; writers of one key write the same entry
        os.replace(partial, path)
        self.evict()

    def evict(self) -> None:
        entries = []
        for entry in os.scandir(self.directory):
            try:
                status = entry.stat()
            except FileNotFoundError:
                # another build evicted it, or renamed its partial entry into place, since the scan listed it
                continue
            entries.append((status.st_mtime, status.st_size, entry.path))
        total = sum(size for _, size, _ in entries)
        if total <= CAPACITY:
            return
        for _, size, entry_path in sorted(entries):
            if total <= EVICTED_TO:
                return
            Path(entry_path).unlink(missing_ok=True)
            total -= size


CompileCache = Uncached | DiskCache


def cached_compile(cache: CompileCache, evaluator: Callable[[], Evaluator], inputs: CompileInputs) -> CompiledCart:
    """compile_cart's C for `inputs`, from `cache` when it has it. The evaluator is asked for only to compile, as a
    build directory's first compile builds it."""
    def compile(loaded: Evaluator) -> CompiledCart:
        return compile_cart(loaded, inputs.src, list(inputs.apis), inputs.entry, inputs.source_name,
                            inputs.test_hooks, inputs.kind_checks, inputs.folding)

    match cache:
        case Uncached():
            return compile(evaluator())
        case DiskCache():
            return cache.compiled(inputs, evaluator, compile)


def cache_from_environment() -> CompileCache:
    setting = os.environ.get(ENVIRONMENT)
    if setting is None:
        return Uncached()
    directory = Path(setting)
    if not directory.is_absolute():
        raise ValueError(f"{ENVIRONMENT} must be an absolute directory, not {setting!r}")
    directory.mkdir(parents=True, exist_ok=True)
    return DiskCache(directory, compiler_identity(ROOT))
