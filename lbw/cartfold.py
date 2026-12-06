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
from .evaluate import COMPILE, Evaluation, Evaluator, Folded, FoldedTable
from .resolve import EnvRef, FunctionInfo, GlobalRef, LocalRef, Resolution, UpvalueRef, is_constant_glyph

# builtins with their own state or whose values can't be read back as constants: coroutines and metatables
UNFOLDABLE_BUILTINS = frozenset({"cocreate", "coresume", "costatus", "yield", "setmetatable", "getmetatable"})
# console calls a folded call may not make: those reading the console's state, which isn't known when compiling,
# and those reaching beyond the screen and memory, to sound, files, the cart's saved data, other carts or the frame.
# Any other, as a statement, is made again where the folded call was, in the order the call made them
UNRECORDED_CONSOLE = frozenset({
    "btn", "btnp", "dget", "fget", "mget", "peek", "peek2", "peek4", "pget", "sget", "stat", "t", "time",
    "cartdata", "cstore", "dset", "extcmd", "flip", "load", "ls", "menuitem", "music", "reload", "reset", "run", "sfx",
})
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


class Effects(Enum):
    NONE = auto()
    # console calls as statements, but for UNRECORDED_CONSOLE's: made again where the folded call was
    CONSOLE = auto()


def recorded_console(name: str) -> bool:
    return name not in BUILTINS and name not in UNRECORDED_CONSOLE


def pure_functions(res: Resolution, defined: dict[str, FunctionInfo], is_builtin: Callable[[str], bool]) -> frozenset[str]:
    """The functions in `defined` whose results depend on nothing but their arguments."""
    return foldable_functions(res, defined, is_builtin, frozenset(), Effects.NONE)


def foldable_functions(res: Resolution, defined: dict[str, FunctionInfo], is_builtin: Callable[[str], bool],
                       invariants: frozenset[str], effects: Effects) -> frozenset[str]:
    """The functions in `defined` whose calls on constants can be worked out at compile time: what they give and
    do depends on nothing but their arguments and the globals in `invariants`, and what they do is no more than
    `effects` allows."""
    foldable = set(defined)
    reads: dict[str, set[str]] = {}
    for name, info in defined.items():
        globals_read = function_globals(res, info, is_builtin, invariants, effects)
        if globals_read is None:
            foldable.discard(name)
        else:
            reads[name] = globals_read
    # a function reading one that isn't foldable isn't either
    changed = True
    while changed:
        changed = False
        for name in list(foldable):
            if not reads[name] <= foldable:
                foldable.discard(name)
                changed = True
    return frozenset(foldable)


def function_globals(res: Resolution, info: FunctionInfo, is_builtin: Callable[[str], bool],
                     invariants: frozenset[str], effects: Effects) -> Optional[set[str]]:
    """The cart functions `info` reads by name, or None if it touches anything else outside itself."""
    inside = nested(info)
    # what a call statement calls: its results go nowhere, so a console call there can be made again as it was
    statement_callees = {id(node.call.func) for node in ast.nodes(info.node.body)
                         if isinstance(node, ast.CallStmt) and isinstance(node.call, ast.Call)}
    # `_ENV[name](...)` as a statement: the folding cart's _ENV gives only what a folded call may reach
    env_callees = {id(node.call.func.obj) for node in ast.nodes(info.node.body)
                   if isinstance(node, ast.CallStmt) and isinstance(node.call, ast.Call)
                   and isinstance(node.call.func, ast.Index) and isinstance(node.call.func.obj, ast.Name)}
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
            case GlobalRef("_ENV"):
                if effects != Effects.CONSOLE or id(node) not in env_callees:
                    return None
            case GlobalRef(name):
                if name in invariants:
                    continue
                if is_builtin(name):
                    if foldable_builtin(name):
                        continue
                    if effects == Effects.CONSOLE and recorded_console(name) and id(node) in statement_callees:
                        continue
                    return None
                if not is_constant_glyph(res, name):
                    functions.add(name)
            case _:
                return None
    return functions


@dataclass(frozen=True)
class Candidate:
    """A top-level assignment of constants to globals assigned nowhere else, run before any code that could read
    them: `names` are its targets nothing could change, if their values turn out to be scalars or tables of
    scalars."""
    statement: ast.Assign
    names: frozenset[str]
    # those only ever read as `name[key]` or `#name`, so a table of scalars held there can't change either
    indexed: frozenset[str]


def invariant_candidates(chunk: ast.Block, res: Resolution, pure: frozenset[str],
                         is_builtin: Callable[[str], bool]) -> tuple[Candidate, ...]:
    """The assignments at the start of the main chunk that give globals a constant value for the whole run: before
    them nothing calls more than builtins and `pure` functions, so nothing reads the globals early."""
    parents = {id(child): parent for parent in ast.nodes(chunk) for child in children(parent)}
    assigned: dict[str, int] = {}
    env_names = []
    for node in ast.nodes(chunk):
        if isinstance(node, ast.Name) and res.binding(node) == GlobalRef("_ENV"):
            env_names.append(node)
        if isinstance(node, (ast.Assign, ast.CompoundAssign)):
            for target in node.targets if isinstance(node, ast.Assign) else (node.target,):
                if isinstance(target, ast.Name) and isinstance(res.binding(target), GlobalRef):
                    assigned[target.name] = assigned.get(target.name, 0) + 1
                if isinstance(target, ast.Index) and isinstance(target.obj, ast.Name) \
                        and res.binding(target.obj) == GlobalRef("_ENV"):
                    # a global written by name could be any of them
                    return ()
    # a table read out of _ENV and only called can't be changed through it
    env_only_called = all(isinstance(parents.get(id(node)), ast.Index) and parents[id(node)].obj is node
                          and isinstance(parents.get(id(parents[id(node)])), ast.Call)
                          and parents[id(parents[id(node)])].func is parents[id(node)] for node in env_names)

    def harmless(stmt) -> bool:
        for node in ast.nodes(stmt):
            if isinstance(node, ast.MethodCall):
                return False
            if isinstance(node, ast.Call):
                if not (isinstance(node.func, ast.Name) and isinstance(res.binding(node.func), GlobalRef)):
                    return False
                name = node.func.name
                if name in UNFOLDABLE_BUILTINS or not (name in pure or is_builtin(name)):
                    return False
        return True

    found = []
    for stmt in chunk.stmts:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.values[0], ast.Function):
            continue
        if isinstance(stmt, ast.Assign) and harmless(stmt) and all(constant_expression(v) for v in stmt.values) \
                and all(isinstance(t, ast.Name) and isinstance(res.binding(t), GlobalRef) for t in stmt.targets):
            names = frozenset(t.name for t in stmt.targets if assigned[t.name] == 1)
            indexed = frozenset(name for name in names if env_only_called and all(
                read_by_index(node, parents) for node in ast.nodes(chunk)
                if isinstance(node, ast.Name) and node.name == name and isinstance(res.binding(node), GlobalRef)
                and not any(node is t for t in stmt.targets)))
            found.append(Candidate(stmt, names, indexed))
            continue
        if not harmless(stmt):
            break
    return tuple(found)


def children(node) -> list:
    """The nodes directly within `node`, as ast.nodes walks them."""
    found = []

    def walk(x):
        if isinstance(x, (list, tuple)):
            for item in x:
                walk(item)
        elif hasattr(x, "__dataclass_fields__"):
            found.append(x)

    for name in node.__dataclass_fields__:
        walk(getattr(node, name))
    return found


def read_by_index(node: ast.Name, parents: dict[int, object]) -> bool:
    """Whether the global `node` names is read as `#name`, or as `name[key]` whose value goes no further than a
    plain read: not written, indexed again or called as a method."""
    parent = parents.get(id(node))
    if isinstance(parent, ast.UnOp) and parent.op == "#":
        return True
    if not (isinstance(parent, ast.Index) and parent.obj is node):
        return False
    above = parents.get(id(parent))
    if isinstance(above, ast.Assign) and any(parent is t for t in above.targets):
        return False
    if isinstance(above, ast.CompoundAssign) and above.target is parent:
        return False
    return not ((isinstance(above, ast.Index) and above.obj is parent)
                or (isinstance(above, ast.MethodCall) and above.obj is parent))


def constant_expression(e) -> bool:
    """A literal, or a call of a named function on literals: what a folded call or the literal itself gives."""
    if isinstance(e, ast.Call):
        return isinstance(e.func, ast.Name) and all(literal(a) is not NOT_LITERAL for a in e.args)
    return literal(e) is not NOT_LITERAL


NOT_LITERAL = object()


def literal(e):
    match e:
        case ast.Nil():
            return None
        case ast.Bool(_, value):
            return value
        case ast.Number(_, bits):
            return bits
        case ast.String(_, value):
            return value
    return NOT_LITERAL


def invariant_values(candidates: tuple[Candidate, ...], fold_builtin: Callable[[str, tuple[Folded, ...]], Optional[Evaluation]],
                     fold_function: Callable[[str, tuple[Folded, ...]], Optional[Evaluation]],
                     is_builtin: Callable[[str], bool]) -> dict[str, Folded]:
    """The value of each candidate's global that is a scalar, or a table of scalars only ever read by index."""
    found = {}
    for candidate in candidates:
        values: list[Folded] = []
        stmt = candidate.statement
        for i, e in enumerate(stmt.values):
            if isinstance(e, ast.Call):
                args = tuple(literal(a) for a in e.args)
                evaluation = fold_builtin(e.func.name, args) if is_builtin(e.func.name) else fold_function(e.func.name, args)
                if evaluation is None:
                    break
                results = evaluation.results
                values.extend(results if i == len(stmt.values) - 1 else results[:1] or (None,))
            else:
                values.append(literal(e))
        else:
            values.extend([None] * (len(stmt.targets) - len(values)))
            for target, value in zip(stmt.targets, values):
                if target.name not in candidate.names:
                    continue
                if not isinstance(value, FoldedTable):
                    found[target.name] = value
                elif target.name in candidate.indexed and not any(isinstance(item, FoldedTable) for item in table_items(value)):
                    found[target.name] = value
    return found


def table_items(table: FoldedTable) -> list[Folded]:
    return list(table.array) + [x for pair in table.hash for x in pair]


def literal_node(value: Folded, line: int):
    """The expression whose value is `value`."""
    if value is None:
        return ast.Nil(line)
    if type(value) is bool:
        return ast.Bool(line, value)
    if type(value) is int:
        return ast.Number(line, value)
    if type(value) is bytes:
        return ast.String(line, value)
    return ast.Table(line, tuple(ast.TableField(None, literal_node(item, line)) for item in value.array)
                     + tuple(ast.TableField(literal_node(key, line), literal_node(item, line)) for key, item in value.hash))


@dataclass
class _Child:
    pid: int
    requests: int     # the pipe the parent writes calls to
    replies: int


@dataclass
class CartFolder:
    """Works out calls of the cart's foldable functions on constants, by name."""
    evaluator: Evaluator
    statements: dict[str, ast.Assign]
    # compiles a chunk into a cart's C, giving it and the index in G of each global
    compile_chunk: Callable[[ast.Block], tuple[str, dict[str, int]]]
    # the invariant globals the functions read, given their values before the functions are defined
    invariants: dict[str, Folded] = field(default_factory=dict)
    # the console functions whose calls the cart records, by the index lbw_record takes
    console: tuple[str, ...] = ()
    library: Optional[tuple[Path, dict[str, int]]] = None
    child: Optional[_Child] = None
    folded: dict[tuple[str, tuple[tuple[type, Folded], ...]], Optional[Evaluation]] = field(default_factory=dict)

    def folds(self, name: str) -> bool:
        return name in self.statements

    def fold(self, name: str, args: tuple[Folded, ...]) -> Optional[Evaluation]:
        # a table passed in would be the call's own copy, and the cart's own table the function changes isn't
        if any(isinstance(arg, FoldedTable) for arg in args):
            return None
        # Python takes 0 for False and 1 for True, which the cart tells apart
        key = (name, tuple((type(arg), arg) for arg in args))
        if key not in self.folded:
            self.folded[key] = self.ask(name, args)
        return self.folded[key]

    def ask(self, name: str, args: tuple[Folded, ...]) -> Optional[Evaluation]:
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
        invariants = tuple(ast.Assign(0, (ast.Name(0, name),), (literal_node(value, 0),))
                           for name, value in sorted(self.invariants.items(), key=lambda item: item[0]))
        chunk = ast.Block(invariants + tuple(copy.deepcopy(self.statements[n]) for n in sorted(self.statements)))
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
                serve(self.evaluator, library, self.console, requests_read, replies_write)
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


def serve(evaluator: Evaluator, library: Path, console: tuple[str, ...], requests: int, replies: int):
    cart = evaluator.load_cart(library, GLOBALS_ACCESSOR, START, console)
    write_message(replies, READY)
    while (request := read_message(requests)) is not None:
        index, args = pickle.loads(request)
        # the process's own time, so a busy machine changes nothing that folds: SIGVTALRM ends the process
        signal.setitimer(signal.ITIMER_VIRTUAL, CPU_SECONDS)
        results = cart.call(index, args)
        signal.setitimer(signal.ITIMER_VIRTUAL, 0)
        write_message(replies, pickle.dumps(results))
