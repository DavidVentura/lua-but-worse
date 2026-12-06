"""Calls of a cart's own functions on constants, worked out at compile time like the builtins' (folding.py).

A function folds when what it gives depends on nothing but its arguments: it reads no global but other such
functions and the runtime's deterministic builtins, writes no global, and reaches no variable of an enclosing
function. Those functions are compiled into a cart of their own, built against the evaluator's runtime, and run in a
child process, so a call that never ends or crashes costs the compile a timeout and leaves the call to the cart."""
import copy
import hashlib
import os
import pickle
import signal
import struct
import subprocess
from dataclasses import dataclass, field
from enum import Enum, auto
from pathlib import Path
from typing import Callable, Optional

from . import ast
from .builtin_facts import BUILTINS
from .evaluate import COMPILE, Evaluator, Folded, FoldedTable
from .resolve import EnvRef, FunctionInfo, GlobalRef, LocalRef, Resolution, UpvalueRef, is_constant_glyph

# builtins with their own state or whose values can't be read back as constants: coroutines and metatables
UNFOLDABLE_BUILTINS = frozenset({"cocreate", "coresume", "costatus", "yield", "setmetatable", "getmetatable"})
# a call taking more of the processor than this is taken to never end
CPU_SECONDS = 1.0
GLOBALS_ACCESSOR = "lbw_fold_globals"
# what the child says once its cart has started
READY = b"ready"
START = "lbw_fold_start"


class Folding(Enum):
    BUILTINS = auto()
    BUILTINS_AND_FUNCTIONS = auto()


def foldable_builtin(name: str) -> bool:
    facts = BUILTINS.get(name)
    return facts is not None and not facts.external and not facts.suspends and name not in UNFOLDABLE_BUILTINS


def definitions(chunk: ast.Block, res: Resolution, defined: dict[str, FunctionInfo]) -> dict[str, ast.Assign]:
    """The top-level `function name()` statement of each function in `defined`."""
    found = {}
    for stmt in chunk.stmts:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name) \
                and isinstance(stmt.values[0], ast.Function) and stmt.targets[0].name in defined \
                and res.function(stmt.values[0]) is defined[stmt.targets[0].name]:
            found[stmt.targets[0].name] = stmt
    return found


def nested(info: FunctionInfo) -> set[int]:
    found, pending = set(), [info]
    while pending:
        current = pending.pop()
        found.add(id(current))
        pending.extend(current.children)
    return found


def pure_functions(res: Resolution, defined: dict[str, FunctionInfo], is_builtin: Callable[[str], bool]) -> frozenset[str]:
    """The functions in `defined` whose results depend on nothing but their arguments."""
    pure = set(defined)
    reads: dict[str, set[str]] = {}
    for name, info in defined.items():
        globals_read = function_globals(res, info, is_builtin)
        if globals_read is None:
            pure.discard(name)
        else:
            reads[name] = globals_read
    # a function reading one that isn't pure isn't either
    changed = True
    while changed:
        changed = False
        for name in list(pure):
            if not reads[name] <= pure:
                pure.discard(name)
                changed = True
    return frozenset(pure)


def function_globals(res: Resolution, info: FunctionInfo, is_builtin: Callable[[str], bool]) -> Optional[set[str]]:
    """The cart functions `info` reads by name, or None if it touches anything else outside itself."""
    inside = nested(info)
    functions: set[str] = set()
    for node in ast.nodes(info.node.body):
        if isinstance(node, (ast.Assign, ast.CompoundAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else (node.target,)
            if any(isinstance(t, ast.Name) and isinstance(res.binding(t), (GlobalRef, EnvRef)) for t in targets):
                return None
        if not isinstance(node, ast.Name):
            continue
        binding = res.binding(node)
        match binding:
            case LocalRef(var) | UpvalueRef(var):
                if id(var.func) not in inside:
                    return None
            case GlobalRef(name):
                if is_builtin(name):
                    if not foldable_builtin(name):
                        return None
                elif not is_constant_glyph(res, name):
                    functions.add(name)
            case _:
                return None
    return functions


@dataclass
class _Child:
    pid: int
    requests: int     # the pipe the parent writes calls to
    replies: int


@dataclass
class CartFolder:
    """Works out calls of the cart's pure functions on constants, by name."""
    evaluator: Evaluator
    statements: dict[str, ast.Assign]
    # compiles a chunk into a cart's C, giving it and the index in G of each global
    compile_chunk: Callable[[ast.Block], tuple[str, dict[str, int]]]
    library: Optional[tuple[Path, dict[str, int]]] = None
    child: Optional[_Child] = None
    folded: dict[tuple[str, tuple[tuple[type, Folded], ...]], Optional[tuple[Folded, ...]]] = field(default_factory=dict)

    def folds(self, name: str) -> bool:
        return name in self.statements

    def fold(self, name: str, args: tuple[Folded, ...]) -> Optional[tuple[Folded, ...]]:
        # a table passed in would be the call's own copy, and the cart's own table the function changes isn't
        if any(isinstance(arg, FoldedTable) for arg in args):
            return None
        # Python takes 0 for False and 1 for True, which the cart tells apart
        key = (name, tuple((type(arg), arg) for arg in args))
        if key not in self.folded:
            self.folded[key] = self.ask(name, args)
        return self.folded[key]

    def ask(self, name: str, args: tuple[Folded, ...]) -> Optional[tuple[Folded, ...]]:
        _, globals_at = self.built()
        child = self.child or self.spawn()
        try:
            write_message(child.requests, pickle.dumps((globals_at[name], args)))
            reply = read_message(child.replies)
        except BrokenPipeError:
            reply = None
        if reply is None:
            # it ran out of time or crashed: the cart makes the call when it runs
            self.close()
            return None
        return pickle.loads(reply)

    def built(self) -> tuple[Path, dict[str, int]]:
        if self.library is None:
            self.library = self.build()
        return self.library

    def build(self) -> tuple[Path, dict[str, int]]:
        chunk = ast.Block(tuple(copy.deepcopy(self.statements[n]) for n in sorted(self.statements)))
        c, globals_at = self.compile_chunk(chunk)
        c += f"\nrt_value* {GLOBALS_ACCESSOR}(void) {{ return G; }}\nvoid {START}(void) {{ run_main(); }}\n"
        digest = hashlib.sha256(" ".join(COMPILE).encode() + self.evaluator.lib._name.encode() + c.encode())
        library = self.evaluator.cache / f"lbw-fold-{digest.hexdigest()[:16]}.so"
        if not library.exists():
            self.evaluator.cache.mkdir(parents=True, exist_ok=True)
            source = library.with_suffix(f".{os.getpid()}.c")
            partial = library.with_suffix(f".{os.getpid()}.partial")
            source.write_text(c, encoding="utf-8")
            try:
                # the runtime's symbols come from the evaluator, loaded before it
                subprocess.run([*COMPILE, str(source), "-o", str(partial)], check=True, capture_output=True, text=True)
            finally:
                source.unlink()
            os.replace(partial, library)
        return library, globals_at

    def spawn(self) -> _Child:
        library, _ = self.built()
        requests_read, requests_write = os.pipe()
        replies_read, replies_write = os.pipe()
        pid = os.fork()
        if pid == 0:
            try:
                os.close(requests_write)
                os.close(replies_read)
                serve(self.evaluator, library, requests_read, replies_write)
            finally:
                os._exit(0)
        os.close(requests_read)
        os.close(replies_write)
        self.child = _Child(pid, requests_write, replies_read)
        if read_message(replies_read) != READY:
            self.close()
            raise RuntimeError(f"{library}: the cart of the functions to fold calls of didn't start")
        return self.child

    def close(self):
        if self.child is None:
            return
        os.close(self.child.requests)
        os.close(self.child.replies)
        os.kill(self.child.pid, signal.SIGKILL)
        os.waitpid(self.child.pid, 0)
        self.child = None


def read_message(fd: int) -> Optional[bytes]:
    """A message write_message sent, or None if the other end closed first."""
    header = read_exactly(fd, 4)
    if header is None:
        return None
    return read_exactly(fd, struct.unpack("<I", header)[0])


def read_exactly(fd: int, n: int) -> Optional[bytes]:
    data = b""
    while len(data) < n:
        chunk = os.read(fd, n - len(data))
        if not chunk:
            return None
        data += chunk
    return data


def write_message(fd: int, data: bytes):
    os.write(fd, struct.pack("<I", len(data)) + data)


def serve(evaluator: Evaluator, library: Path, requests: int, replies: int):
    cart = evaluator.load_cart(library, GLOBALS_ACCESSOR, START)
    write_message(replies, READY)
    while (request := read_message(requests)) is not None:
        index, args = pickle.loads(request)
        # the process's own time, so a busy machine changes nothing that folds: SIGVTALRM ends the process
        signal.setitimer(signal.ITIMER_VIRTUAL, CPU_SECONDS)
        results = cart.call(index, args)
        signal.setitimer(signal.ITIMER_VIRTUAL, 0)
        write_message(replies, pickle.dumps(results))
