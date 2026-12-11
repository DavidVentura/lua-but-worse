"""Calls of a cart's own functions on constants, worked out at compile time like the builtins' (folding.py).

A function folds when what it gives depends on nothing but its arguments: it reads no global but other such
functions and the runtime's deterministic builtins, writes no global, and reaches no variable of an enclosing
function. Those functions are compiled into a cart of their own, built against the evaluator's runtime, and run in a
child process, so a call that never ends or crashes costs the compile a timeout and leaves the call to the cart."""
import copy
import hashlib
import io
import os
import pickle
import signal
import struct
import subprocess
from dataclasses import dataclass, field
from enum import Enum, auto
from pathlib import Path
from typing import Callable, Optional, Sequence, Union

from . import ast
from .builtin_facts import BUILTINS
from .evaluate import COMPILE, Build, Evaluation, Evaluator, Folded, FoldedTable, Handles, StartReply, StartRequest, \
    constructor_sizes, item_key, same, tables_within
from .resolve import EnvRef, FunctionInfo, GlobalRef, HeaderRef, LocalRef, Resolution, UpvalueRef, is_constant_glyph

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
        if not (isinstance(stmt, ast.Assign) and len(stmt.targets) == 1):
            continue
        target, value = stmt.targets[0], stmt.values[0]
        if isinstance(target, ast.Name) and isinstance(value, ast.Function) and target.name in defined \
                and res.function(value) is defined[target.name]:
            found[target.name] = stmt
    return found


@dataclass(frozen=True)
class GlobalAssignment:
    """An assignment whose targets are all globals, by name."""
    statement: ast.Assign
    targets: tuple[ast.Name, ...]


def global_assignment(res: Resolution, stmt: ast.Stmt) -> Optional[GlobalAssignment]:
    if not isinstance(stmt, ast.Assign):
        return None
    targets = tuple(t for t in stmt.targets if isinstance(t, ast.Name) and isinstance(res.binding(t), GlobalRef))
    return GlobalAssignment(stmt, targets) if len(targets) == len(stmt.targets) else None


def nested(info: FunctionInfo) -> set[int]:
    found: set[int] = set()
    pending = [info]
    while pending:
        current = pending.pop()
        found.add(current.index)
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
    """The functions in `defined` whose calls on constants can be worked out at compile time anywhere: what they
    give and do depends on nothing but their arguments and the globals in `invariants`, they assign no global, and
    what they do is no more than `effects` allows."""
    uses = {name: use for name, info in defined.items()
            if (use := global_use(res, info, is_builtin, effects)) is not None}
    return closed(frozenset(name for name, use in uses.items() if not use.writes),
                  lambda name: uses[name].names - invariants)


def start_functions(res: Resolution, defined: dict[str, FunctionInfo],
                    is_builtin: Callable[[str], bool]) -> dict[str, "GlobalUse"]:
    """The functions in `defined` whose calls at the start of the cart can be worked out at compile time from the
    globals as the start leaves them, with every global each reads and assigns, through the functions it names."""
    uses = {name: use for name, info in defined.items()
            if (use := global_use(res, info, is_builtin, Effects.CONSOLE)) is not None}
    # a global function assigned anew would be called directly by compiled code all the same
    foldable = closed(frozenset(name for name, use in uses.items() if not use.writes & defined.keys()),
                      lambda name: uses[name].names & defined.keys())
    found = {}
    for name in foldable:
        reached: set[str] = set()
        pending = [name]
        while pending:
            current = pending.pop()
            if current not in reached:
                reached.add(current)
                pending.extend(uses[current].names & defined.keys())
        found[name] = GlobalUse(frozenset().union(*(uses[n].names - defined.keys() for n in reached)),
                                frozenset().union(*(uses[n].writes for n in reached)), frozenset(reached))
    return found


def closed(candidates: frozenset[str], needs: Callable[[str], frozenset[str]]) -> frozenset[str]:
    """The candidates whose needs are all candidates that stay, however deep."""
    kept = set(candidates)
    changed = True
    while changed:
        changed = False
        for name in list(kept):
            if not needs(name) <= kept:
                kept.discard(name)
                changed = True
    return frozenset(kept)


@dataclass(frozen=True)
class GlobalUse:
    """The globals a function names, reading them or calling them, but for builtins, and those it assigns; through
    the functions it reaches, `functions`, where it says so."""
    names: frozenset[str]
    writes: frozenset[str]
    functions: frozenset[str] = frozenset()


def global_use(res: Resolution, info: FunctionInfo, is_builtin: Callable[[str], bool],
               effects: Effects) -> Optional[GlobalUse]:
    """The globals `info` names and assigns, or None if it reaches anything else outside itself: an enclosing
    function's variable, a global by a name only known when it runs, or a builtin a folded call can't make."""
    inside = nested(info)
    # what a call statement calls: its results go nowhere, so a console call there can be made again as it was
    body = res.syntax.nodes(info.definition.body)
    statement_callees = {id(node.call.func) for node in body
                         if isinstance(node, ast.CallStmt) and isinstance(node.call, ast.Call)}
    # `_ENV[name](...)` as a statement: the folding cart's _ENV gives only what a folded call may reach
    env_callees = {id(node.call.func.obj) for node in body
                   if isinstance(node, ast.CallStmt) and isinstance(node.call, ast.Call)
                   and isinstance(node.call.func, ast.Index) and isinstance(node.call.func.obj, ast.Name)}
    names: set[str] = set()
    writes: set[str] = set()
    for node in body:
        if isinstance(node, (ast.Assign, ast.CompoundAssign)):
            for target in node.targets if isinstance(node, ast.Assign) else (node.target,):
                if isinstance(target, ast.Name) and isinstance(res.binding(target), EnvRef):
                    return None
                if isinstance(target, ast.Name) and isinstance(res.binding(target), GlobalRef):
                    writes.add(target.name)
        if not isinstance(node, ast.Name):
            continue
        match res.binding(node):
            case LocalRef(var) | UpvalueRef(var):
                if var.func.index not in inside:
                    return None
            case GlobalRef("_ENV"):
                if effects != Effects.CONSOLE or id(node) not in env_callees:
                    return None
            case GlobalRef(name):
                if is_builtin(name):
                    if foldable_builtin(name):
                        continue
                    if effects == Effects.CONSOLE and recorded_console(name) and id(node) in statement_callees:
                        continue
                    return None
                if not is_constant_glyph(res, name):
                    names.add(name)
            case HeaderRef(name):
                # the builtin it always holds, or nil
                if is_builtin(name) and not foldable_builtin(name) and not (
                        effects == Effects.CONSOLE and recorded_console(name) and id(node) in statement_callees):
                    return None
            case _:
                return None
    # an assigned global is named too: what the function leaves there can depend on what was there
    return GlobalUse(frozenset(names), frozenset(writes))


@dataclass(frozen=True)
class Candidate:
    """A top-level assignment of constants to globals assigned nowhere else, run before any code that could read
    them: `names` are its targets nothing could change, if their values turn out to be scalars or tables of
    scalars."""
    statement: ast.Assign
    targets: tuple[ast.Name, ...]
    names: frozenset[str]
    # those only ever read as `name[key]` or `#name`, so a table of scalars held there can't change either
    indexed: frozenset[str]


def invariant_candidates(chunk: ast.Block, res: Resolution, pure: frozenset[str],
                         is_builtin: Callable[[str], bool]) -> tuple[Candidate, ...]:
    """The assignments at the start of the main chunk that give globals a constant value for the whole run: before
    them nothing calls more than builtins and `pure` functions, so nothing reads the globals early."""
    assigned: dict[str, int] = {}
    env_names: list[ast.Name] = []
    # each global's names in the chunk, found once rather than by walking the chunk for each candidate's
    global_names: dict[str, list[ast.Name]] = {}
    for node in res.syntax.nodes(chunk):
        if isinstance(node, ast.Name) and isinstance(res.binding(node), GlobalRef):
            global_names.setdefault(node.name, []).append(node)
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
    def only_called(node: ast.Name) -> bool:
        index = res.syntax.parent(node)
        if not (isinstance(index, ast.Index) and index.obj is node):
            return False
        call = res.syntax.parent(index)
        return isinstance(call, ast.Call) and call.func is index

    # a table read out of _ENV and only called can't be changed through it
    env_only_called = all(only_called(node) for node in env_names)

    def harmless(stmt: ast.Stmt) -> bool:
        for node in res.syntax.nodes(stmt):
            if isinstance(node, ast.MethodCall):
                return False
            if isinstance(node, ast.Call):
                func = node.func
                if not (isinstance(func, ast.Name) and isinstance(res.binding(func), (GlobalRef, HeaderRef))):
                    return False
                name = func.name
                if name in UNFOLDABLE_BUILTINS or not (name in pure or is_builtin(name)):
                    return False
        return True

    found = []
    for stmt in chunk.stmts:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.values[0], ast.Function):
            continue
        assignment = global_assignment(res, stmt) if isinstance(stmt, ast.Assign) and harmless(stmt) \
            and all(constant_expression(v) for v in stmt.values) else None
        if assignment is not None:
            targets = assignment.targets
            names = frozenset(t.name for t in targets if assigned[t.name] == 1)
            indexed = frozenset(name for name in names if env_only_called and all(
                read_by_index(node, res.syntax) for node in global_names.get(name, ())
                if not any(node is t for t in targets)))
            found.append(Candidate(assignment.statement, targets, names, indexed))
            continue
        if not harmless(stmt):
            break
    return tuple(found)


def read_by_index(node: ast.Name, syntax: ast.SyntaxIndex) -> bool:
    """Whether the global `node` names is read as `#name`, or as `name[key]` whose value goes no further than a
    plain read: not written, indexed again or called as a method."""
    parent = syntax.parent(node)
    if isinstance(parent, ast.UnOp) and parent.op == "#":
        return True
    if not (isinstance(parent, ast.Index) and parent.obj is node):
        return False
    above = syntax.parent(parent)
    if isinstance(above, ast.Assign) and any(parent is t for t in above.targets):
        return False
    if isinstance(above, ast.CompoundAssign) and above.target is parent:
        return False
    return not ((isinstance(above, ast.Index) and above.obj is parent)
                or (isinstance(above, ast.MethodCall) and above.obj is parent))


def constant_expression(e: ast.Expr) -> bool:
    """A literal, or a call of a named function on literals: what a folded call or the literal itself gives."""
    if isinstance(e, ast.Call):
        return isinstance(e.func, ast.Name) and all(literal(a) is not NOT_LITERAL for a in e.args)
    return literal(e) is not NOT_LITERAL


class NotLiteral(Enum):
    NOT_LITERAL = auto()


NOT_LITERAL = NotLiteral.NOT_LITERAL


def literal(e: ast.Expr) -> Union[Folded, NotLiteral]:
    match e:
        case ast.Nil():
            return None
        case ast.Bool(_, value):
            return value
        case ast.Number(_, bits):
            return bits
        case ast.String(_, value):
            return value
        case ast.Table(_, fields):
            return literal_table(fields)
        case ast.UnOp(_, "-", ast.Number(_, bits)) if bits != -(1 << 31):
            return -bits
    return NOT_LITERAL


def literal_table(fields: tuple[ast.TableField, ...]) -> Union[FoldedTable, NotLiteral]:
    """A constructor of literals as the table it builds, if the elements it gives by position are a sequence from
    1 that its keys don't reach into."""
    array: list[Folded] = []
    entries: list[tuple[Folded, Folded]] = []
    for item in fields:
        value = literal(item.value)
        if value is NOT_LITERAL:
            return NOT_LITERAL
        if item.key is None:
            if value is None:
                return NOT_LITERAL
            array.append(value)
            continue
        key = literal(item.key)
        # a key given nil takes a node in Lua all the same, which a table of what it holds wouldn't
        if key is NOT_LITERAL or key is None or isinstance(key, FoldedTable) or type(key) is int and key & 0xFFFF == 0 \
                or value is None:
            return NOT_LITERAL
        entries.append((key, value))
    if len({item_key(key) for key, _ in entries}) != len(entries):
        return NOT_LITERAL
    return FoldedTable(tuple(array), tuple(entries), constructor_sizes(len(array), len(entries)))


def invariant_values(candidates: tuple[Candidate, ...],
                     fold_constant: Callable[[str, tuple[Folded, ...]], Optional[Evaluation]]) -> dict[str, Folded]:
    """The value of each candidate's global that is a scalar, or a table of scalars only ever read by index."""
    found: dict[str, Folded] = {}
    for candidate in candidates:
        values = constant_values(candidate.statement, fold_constant)
        if values is None:
            continue
        for target, value in zip(candidate.targets, values):
            if target.name not in candidate.names:
                continue
            if not isinstance(value, FoldedTable):
                found[target.name] = value
            elif target.name in candidate.indexed and not any(isinstance(item, FoldedTable) for item in table_items(value)):
                found[target.name] = value
    return found


def constant_values(stmt: ast.Assign, fold_constant: Callable[[str, tuple[Folded, ...]], Optional[Evaluation]]) \
        -> Optional[list[Folded]]:
    """What an assignment of constant expressions gives each target, if `fold_constant` works out its calls."""
    values: list[Folded] = []
    for i, e in enumerate(stmt.values):
        if isinstance(e, ast.Call):
            assert isinstance(e.func, ast.Name), "a constant expression calls a function by name"
            evaluation = fold_constant(e.func.name, literals(e.args))
            if evaluation is None or evaluation.console:
                return None
            results = evaluation.results
            values.extend(results if i == len(stmt.values) - 1 else results[:1] or (None,))
        else:
            values.append(known_literal(e))
    return (values + [None] * len(stmt.targets))[:len(stmt.targets)]


def known_literal(e: ast.Expr) -> Folded:
    """The value of an expression constant_expression found a literal."""
    value = literal(e)
    assert value is not NOT_LITERAL, e
    return value


def literals(args: tuple[ast.Expr, ...]) -> tuple[Folded, ...]:
    return tuple(known_literal(a) for a in args)


def table_items(table: FoldedTable) -> list[Folded]:
    return list(table.array) + [x for pair in table.hash for x in pair]


def literal_node(value: Folded, line: int) -> ast.Expr:
    """The expression whose value is `value`."""
    if value is None:
        return ast.Nil(line)
    if type(value) is bool:
        return ast.Bool(line, value)
    if type(value) is int:
        return ast.Number(line, value)
    if type(value) is bytes:
        return ast.String(line, value)
    assert isinstance(value, FoldedTable), value
    return ast.Table(line, tuple(ast.TableField(None, literal_node(item, line)) for item in value.array)
                     + tuple(ast.TableField(literal_node(key, line), literal_node(item, line)) for key, item in value.hash),
                     value.sizes)


def seed_builder(index: int) -> str:
    """The global of the folding cart's function assigning the seed at `index` its value: no cart's name, as no
    name has a space."""
    return f"lbw seed {index}"


def has_table_keys(table: FoldedTable) -> bool:
    """Whether a table within `table` has a table as a key: one only its own constructor's lookups would find."""
    return any(isinstance(key, FoldedTable) for inner in tables_within((table,)) for key, _ in inner.hash)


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
    # assignments of constants to globals made before the functions are defined: the values of the invariant
    # globals, and every value the globals start calls read can hold, for the folding cart's analysis to see
    seeds: tuple[tuple[str, Folded], ...] = ()
    # the console functions whose calls the cart records, by the index lbw_record takes
    console: tuple[str, ...] = ()
    # the functions whose calls fold anywhere: the others assign globals, and fold only at the start
    anywhere: frozenset[str] = frozenset()
    library: Optional[tuple[Path, dict[str, int]]] = None
    child: Optional[_Child] = None
    # the tables the child keeps for calls at the start, which die with it
    kept: Handles = field(default_factory=Handles)
    folded: dict[tuple[str, tuple[tuple[type, Folded], ...]], Optional[Evaluation]] = field(default_factory=dict)

    def folds(self, name: str) -> bool:
        return name in self.anywhere

    def fold(self, name: str, args: tuple[Folded, ...]) -> Optional[Evaluation]:
        # a table passed in would be the call's own copy, and the cart's own table the function changes isn't
        if any(isinstance(arg, FoldedTable) for arg in args):
            return None
        # Python takes 0 for False and 1 for True, which the cart tells apart
        key = (name, tuple((type(arg), arg) for arg in args))
        if key not in self.folded:
            self.folded[key] = self.ask(name, args)
        # each call makes tables of its own, which another call folding alike doesn't share
        return copy.deepcopy(self.folded[key])

    def ask(self, name: str, args: tuple[Folded, ...]) -> Optional[Evaluation]:
        _, globals_at = self.built()
        match self.request((globals_at[name], args, None)):
            case None:
                return None
            case Evaluation() as evaluation:
                return evaluation
            case reply:
                raise AssertionError(f"the folding cart replied {reply!r} to a call")

    def fold_start(self, name: str, args: tuple[Folded, ...], values: dict[str, Folded], data_globals: frozenset[str],
                   changing: frozenset[str]) -> Optional[tuple[Evaluation, dict[str, Folded]]]:
        """A call at the start of the cart given the value in `values` of each global it names, every other one of
        the cart's `data_globals` nil: what it gives and does, and the globals it changed with what it left there.
        Tables given stay the very objects they were where the call left them as they were; only the values of
        globals in `changing` may change. Each table given is one the folding cart's code made: a seed's, built by
        its constructor there, or one an earlier call left, which the child kept."""
        # the evaluator calls the folding cart's functions with scalars, which is all its analysis sees them given
        if any(isinstance(arg, FoldedTable) for arg in args):
            return None
        _, globals_at = self.built()
        # what the child keeps is gone with a child that died, so it starts first
        if self.child is None:
            self.spawn()
        builds: dict[int, Build] = {}
        for global_name, value in sorted(values.items(), key=lambda item: item[0]):
            if not isinstance(value, FoldedTable) or id(value) in self.kept.handles or id(value) in builds:
                continue
            seed = next((index for index, (seeded, seed_value) in enumerate(self.seeds)
                         if seeded == global_name and same(seed_value, value)), None)
            # a table an earlier call left, which a child that died kept
            if seed is None or has_table_keys(value):
                return None
            builds[id(value)] = Build(globals_at[seed_builder(seed)], globals_at[global_name], value)
        given = {index: values[global_name] for global_name, index in globals_at.items()
                 if global_name in data_globals and global_name in values}
        # every other one too, so what an earlier call left is gone
        cleared = frozenset(index for global_name, index in globals_at.items()
                            if global_name in data_globals and global_name not in values)
        request = StartRequest(tuple(builds.values()), given, cleared,
                               frozenset(globals_at[n] for n in changing if n in globals_at))
        reply = self.request((globals_at[name], args, request))
        if reply is None:
            return None
        assert isinstance(reply, StartReply), f"the folding cart replied {reply!r} to a call at the start"
        for build, handles in zip(request.builds, reply.built):
            for table, handle in zip(tables_within((build.table,)), handles, strict=True):
                self.kept.name(handle, table)
        for handle, table in reply.kept.items():
            self.kept.name(handle, table)
        if reply.outcome is None:
            return None
        evaluation, written = reply.outcome
        names = {index: name for name, index in globals_at.items()}
        return evaluation, {names[index]: value for index, value in written.written.items()}

    def request(self, request: "_Request") -> object:
        """What the child replies, unpickled: what serve() sends back."""
        self.built()
        child = self.child or self.spawn()
        sent = io.BytesIO()
        _KnownPickler(sent, self.kept, frozenset(), []).dump(request)
        try:
            write_message(child.requests, sent.getvalue())
            reply = read_message(child.replies)
        except BrokenPipeError:
            reply = None
        if reply is None:
            # it ran out of time or crashed: the cart makes the call when it runs
            self.evaluator.unanswered_folds += 1
            self.close()
            return None
        return _KnownUnpickler(io.BytesIO(reply), self.kept, built_tables(request[2])).load()

    def built(self) -> tuple[Path, dict[str, int]]:
        if self.library is None:
            self.library = self.build()
        return self.library

    def build(self) -> tuple[Path, dict[str, int]]:
        # each seed assigned by a function of its own, which the main chunk calls in order and the child calls
        # again to build a seed's table afresh for a call at the start
        builders = tuple(ast.Assign(0, (ast.Name(0, seed_builder(index)),), (ast.Function(
            0, (), False, ast.Block((ast.Assign(0, (ast.Name(0, name),), (literal_node(value, 0),)),)),
            seed_builder(index)),)) for index, (name, value) in enumerate(self.seeds))
        seeding = tuple(ast.CallStmt(0, ast.Call(0, ast.Name(0, seed_builder(index)), ()))
                        for index in range(len(self.seeds)))
        chunk = ast.Block(builders + seeding + tuple(copy.deepcopy(self.statements[n]) for n in sorted(self.statements)))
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

    def close(self) -> None:
        if self.child is None:
            return
        os.close(self.child.requests)
        os.close(self.child.replies)
        os.kill(self.child.pid, signal.SIGKILL)
        os.waitpid(self.child.pid, 0)
        self.child = None
        self.kept = Handles()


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


def write_message(fd: int, data: bytes) -> None:
    os.write(fd, struct.pack("<I", len(data)) + data)


# what the compiler asks the child: the index in G of the function to call, its arguments, and for a call at the
# start what it is given
_Request = tuple[int, tuple[Folded, ...], Optional[StartRequest]]


class _Known(Enum):
    # a table both ends know by its handle
    HANDLE = auto()
    # a table within the builds of the request the reply is for, by where tables_within finds it among them
    BUILT = auto()


class _KnownPickler(pickle.Pickler):
    """Pickles each table both ends know as what names it, but the tables of handles in `fresh`, which the other
    end learns of here."""

    def __init__(self, file: io.BytesIO, known: Handles, fresh: frozenset[int], built: Sequence[FoldedTable]):
        super().__init__(file)
        self.known = known
        self.fresh = fresh
        self.built = {id(table): position for position, table in enumerate(built)}

    def persistent_id(self, obj: object) -> Optional[tuple[_Known, int]]:
        if not isinstance(obj, FoldedTable):
            return None
        if id(obj) in self.built:
            return _Known.BUILT, self.built[id(obj)]
        handle = self.known.handles.get(id(obj))
        return None if handle is None or handle in self.fresh else (_Known.HANDLE, handle)


class _KnownUnpickler(pickle.Unpickler):
    """Unpickles what _KnownPickler pickled as a name as the table this end knows by it."""

    def __init__(self, file: io.BytesIO, known: Handles, built: Sequence[FoldedTable]):
        super().__init__(file)
        self.known = known
        self.built = built

    def persistent_load(self, pid: object) -> FoldedTable:
        match pid:
            case (_Known.HANDLE, int(handle)):
                return self.known.tables[handle]
            case (_Known.BUILT, int(position)):
                return self.built[position]
        raise AssertionError(pid)


def built_tables(request: Optional[StartRequest]) -> list[FoldedTable]:
    return [] if request is None else tables_within(tuple(build.table for build in request.builds))


def serve(evaluator: Evaluator, library: Path, console: tuple[str, ...], requests: int, replies: int) -> None:
    cart = evaluator.load_cart(library, GLOBALS_ACCESSOR, START, console)
    write_message(replies, READY)
    while (request := read_message(requests)) is not None:
        index, args, start = _KnownUnpickler(io.BytesIO(request), cart.kept.names, []).load()
        # the process's own time, so a busy machine changes nothing that folds: SIGVTALRM ends the process
        signal.setitimer(signal.ITIMER_VIRTUAL, CPU_SECONDS)
        results: object
        fresh: frozenset[int] = frozenset()
        if start is None:
            results = cart.call(index, args)
        else:
            results = cart.call_at_start(index, args, start)
            assert isinstance(results, StartReply)
            fresh = frozenset(results.kept)
        signal.setitimer(signal.ITIMER_VIRTUAL, 0)
        # the tables the compiler knows go back as their handles, so it finds its own
        reply = io.BytesIO()
        _KnownPickler(reply, cart.kept.names, fresh, built_tables(start)).dump(results)
        write_message(replies, reply.getvalue())
