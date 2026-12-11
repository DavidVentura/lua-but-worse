"""Calls the cart makes once, at the start of _init, worked out at compile time from what the globals hold there.

Every global starts nil, and the main chunk and then _init run once, in order, before anything else: walking their
statements tells which globals hold constants at each one. A call there of a function cartfold.start_functions
allows, on constants, runs in the folding cart with the globals given those constants, and becomes what it left:
the console calls it made, the globals it changed and what it gives."""
from dataclasses import dataclass
from enum import Enum, auto
from typing import Callable, Optional, Union

from . import ast
from .cartfold import CartFolder, GlobalAssignment, GlobalUse, NOT_LITERAL, constant_expression, \
    constant_values, global_assignment, literal, literals
from .evaluate import Evaluation, Folded, FoldedTable, Scalar, same, tables_within
from .resolve import EnvRef, FunctionInfo, GlobalRef, HeaderRef, Resolution


class Unknown(Enum):
    # a global whose value the walk can't know
    UNKNOWN = auto()


UNKNOWN = Unknown.UNKNOWN


class Origin(Enum):
    # a constant the cart assigns, which the folding cart's analysis sees among the seeds
    SEED = auto()
    # what a folded call left, which the folding cart's analysis sees its own code assign
    CALL = auto()
    # what a folded call gave, assigned at the call
    RESULT = auto()


@dataclass(frozen=True)
class StartFold:
    """A call at the start worked out: what it gave and the console calls it made, the globals it changed with
    what it left in them, and for each table it was given, by its id, a global and the keys that reach it from
    there before the call."""
    evaluation: Evaluation
    written: tuple[tuple[str, Folded], ...]
    paths: dict[int, tuple[str, tuple[Scalar, ...]]]


@dataclass(frozen=True)
class Start:
    """What the walk needs of the cart."""
    chunk: ast.Block
    res: Resolution
    defined: dict[str, FunctionInfo]
    is_builtin: Callable[[str], bool]
    # the functions whose calls fold at the start, with every global each names and assigns
    uses: dict[str, GlobalUse]
    # the value of a constant expression, as a call the compiler works out or the literal gives
    fold_constant: Callable[[str, tuple[Folded, ...]], Optional[Evaluation]]
    # whether the cart has an _init that only the engine calls (engine_runs_init_once)
    init_runs_once: bool


# the constants each assignment of the main chunk and the start of _init gives globals, by the id of its statement,
# in order
Seeds = dict[int, tuple[tuple[str, Folded], ...]]


def start_seeds(start: Start) -> Seeds:
    """The constants the main chunk and the start of _init assign to globals."""
    found: Seeds = {}
    for stmt in start_statements(start):
        assignment = constant_assignment(start, stmt)
        if assignment is None:
            continue
        values = constant_values(assignment.statement, start.fold_constant)
        if values is not None:
            found[id(stmt)] = tuple((target.name, value) for target, value in zip(assignment.targets, values))
    return found


def ordered_seeds(seeds: Seeds) -> tuple[tuple[str, Folded], ...]:
    return tuple(seed for assigned in seeds.values() for seed in assigned)


def start_reached(start: Start) -> frozenset[str]:
    """The functions the calls at the start of _init that could fold reach: the folding cart has these besides."""
    if not starts_straight(start):
        return frozenset()
    return frozenset().union(*(start.uses[call.name].functions
                               for stmt in start.defined["_init"].definition.body.stmts
                               if (call := start_call(start, stmt)) is not None))


def start_statements(start: Start) -> list[ast.Stmt]:
    init = start.defined.get("_init")
    body = list(init.definition.body.stmts) if init is not None and start.init_runs_once else []
    return list(start.chunk.stmts) + body


def starts_straight(start: Start) -> bool:
    """Whether the cart starts by running the main chunk and then _init, each once from top to bottom."""
    if not start.init_runs_once:
        return False
    # a goto may go back to a label at the top of either, running what the walk saw run once again
    return not any(isinstance(stmt, ast.Label) for stmt in start_statements(start))


def engine_runs_init_once(chunk: ast.Block, res: Resolution, init: FunctionInfo) -> bool:
    """Whether only the engine calls _init: once, after the main chunk."""
    definition = init.node
    env, named = GlobalRef("_ENV"), GlobalRef("_init")
    for node in res.syntax.nodes(chunk):
        if not isinstance(node, ast.Name):
            continue
        binding = res.binding(node)
        # through _ENV the cart may reach _init by a name it builds
        if isinstance(binding, EnvRef) or binding == env:
            return False
        if binding == named and not defines(chunk, node, definition):
            return False
    return True


def defines(chunk: ast.Block, name: ast.Name, function: Optional[ast.Function]) -> bool:
    return any(isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and stmt.targets[0] is name
               and stmt.values[0] is function for stmt in chunk.stmts)


def constant_assignment(start: Start, stmt: ast.Stmt) -> Optional[GlobalAssignment]:
    """An assignment of constant expressions to globals."""
    if definition(stmt):
        return None
    assignment = global_assignment(start.res, stmt)
    if assignment is None or not all(constant_expression(v) for v in assignment.statement.values):
        return None
    return assignment


def definition(stmt: ast.Stmt) -> bool:
    return isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.values[0], ast.Function) \
        and isinstance(stmt.targets[0], ast.Name)


def start_folds(start: Start, folder: CartFolder, seeds: Seeds) -> dict[int, StartFold]:
    """The calls at the start of _init worked out, by the id of their call expression."""
    if not starts_straight(start):
        return {}
    data_globals = frozenset(node.name for node in start.res.syntax.nodes(start.chunk) if isinstance(node, ast.Name)
                             and isinstance(start.res.binding(node), GlobalRef) and node.name not in start.defined
                             and not start.is_builtin(node.name))
    state = state_globals(start)
    seeded: dict[str, list[Folded]] = {}
    for name, value in ordered_seeds(seeds):
        seeded.setdefault(name, []).append(value)
    # what folded calls may assign, as the folding cart's analysis sees it assigned
    assigned = frozenset().union(*(use.writes for use in start.uses.values()))
    env: dict[str, Union[Folded, Unknown]] = {}
    origins: dict[str, Origin] = {}
    found = {}

    def covered(name: str) -> bool:
        # the folding cart is compiled for the values its analysis sees a global can hold
        value = env.get(name)
        if value is UNKNOWN:
            return False
        if value is None:
            return name not in seeded
        match origins[name]:
            case Origin.SEED:
                return any(same(value, seed) for seed in seeded.get(name, ()))
            case Origin.CALL:
                return name in assigned
        return False

    def forget(stmt: ast.Stmt) -> bool:
        effect = may_write(start, stmt)
        if effect is None:
            return False
        assigned, named = effect
        lost = [name for name in named if isinstance(env.get(name), FoldedTable)] + list(assigned)
        # a table reached through one global may be held by others, which see what is done to it
        while lost:
            reachable = {id(table) for table in tables_within(tuple(known(env.get(name)) for name in lost))}
            for name in lost:
                env[name] = UNKNOWN
            lost = [name for name, value in env.items() if isinstance(value, FoldedTable)
                    and any(id(table) in reachable for table in tables_within((value,)))]
        return True

    in_init = {id(stmt) for stmt in start.defined["_init"].definition.body.stmts}
    for stmt in start_statements(start):
        if definition(stmt) and id(stmt) not in in_init:
            continue
        call = start_call(start, stmt) if id(stmt) in in_init else None
        if call is not None:
            name = call.name
            args = literals(call.call.args)
            if all(covered(n) for n in start.uses[name].names):
                values = {n: known(env.get(n)) for n in start.uses[name].names}
                done = folder.fold_start(name, args, values, data_globals, state)
                # a table as a key is one only its own constructor's lookups would find
                if done is not None and not keyed_by_table(done):
                    evaluation, written = done
                    found[id(call.call)] = StartFold(evaluation, tuple(sorted(written.items(), key=lambda item: item[0])),
                                                     table_paths(env))
                    for global_name, value in written.items():
                        env[global_name], origins[global_name] = value, Origin.CALL
                    results = list(evaluation.results) + [None] * len(call.targets)
                    for target, result in zip(call.targets, results):
                        env[target.name], origins[target.name] = result, Origin.RESULT
                    continue
        assignment = constant_assignment(start, stmt)
        if assignment is not None:
            # a seed's very tables, which the folding cart is given: folding the statement again makes others
            assigned_values = [value for _, value in seeds[id(stmt)]] if id(stmt) in seeds \
                else constant_values(assignment.statement, start.fold_constant)
            if assigned_values is not None:
                for target, value in zip(assignment.targets, assigned_values):
                    env[target.name], origins[target.name] = value, Origin.SEED
                continue
        if not forget(stmt):
            break
    return found


@dataclass(frozen=True)
class StartCall:
    """A call of a function folding at the start, by its name, and the globals a statement assigns its results."""
    call: ast.Call
    name: str
    targets: tuple[ast.Name, ...]


def known(value: Union[Folded, Unknown]) -> Folded:
    """A global's value as the folding cart is given it: nil where the walk can't know it."""
    return None if value is UNKNOWN else value


def start_call(start: Start, stmt: ast.Stmt) -> Optional[StartCall]:
    """The call a statement of _init makes of a function folding at the start, on literals: as a statement, or
    giving the values of globals."""
    targets: tuple[ast.Name, ...]
    if isinstance(stmt, ast.CallStmt) and isinstance(stmt.call, ast.Call):
        call, targets = stmt.call, ()
    elif isinstance(stmt, ast.Assign) and len(stmt.values) == 1 and isinstance(stmt.values[0], ast.Call) \
            and (assignment := global_assignment(start.res, stmt)) is not None:
        call, targets = stmt.values[0], assignment.targets
    else:
        return None
    func = call.func
    if not (isinstance(func, ast.Name) and isinstance(start.res.binding(func), GlobalRef) and func.name in start.uses):
        return None
    if any(literal(a) is NOT_LITERAL for a in call.args):
        return None
    return StartCall(call, func.name, targets)


def state_globals(start: Start) -> frozenset[str]:
    """The globals the main chunk assigns a constructor once whose table nothing else holds: everywhere else they
    are only indexed, to read or write a field, or measured."""
    assigned: dict[str, int] = {}
    references: dict[str, list[ast.Name]] = {}
    for node in start.res.syntax.nodes(start.chunk):
        if isinstance(node, (ast.Assign, ast.CompoundAssign)):
            for target in node.targets if isinstance(node, ast.Assign) else (node.target,):
                if isinstance(target, ast.Name) and isinstance(start.res.binding(target), GlobalRef):
                    assigned[target.name] = assigned.get(target.name, 0) + 1
        if isinstance(node, ast.Name) and isinstance(start.res.binding(node), GlobalRef):
            references.setdefault(node.name, []).append(node)
    found: set[str] = set()
    for stmt in start.chunk.stmts:
        if not isinstance(stmt, ast.Assign) or definition(stmt):
            continue
        for target, value in zip(stmt.targets, stmt.values):
            # a constructor makes a table nothing else holds yet
            if not isinstance(target, ast.Name) or assigned.get(target.name) != 1 or not isinstance(value, ast.Table):
                continue
            uses = [node for node in references[target.name] if node is not target]
            if all(indexed_or_measured(node, start.res.syntax) for node in uses):
                found.add(target.name)
    return frozenset(found)


def indexed_or_measured(node: ast.Name, syntax: ast.SyntaxIndex) -> bool:
    parent = syntax.parent(node)
    if isinstance(parent, ast.UnOp) and parent.op == "#":
        return True
    return isinstance(parent, ast.Index) and parent.obj is node


def may_write(start: Start, stmt: ast.Stmt) -> Optional[tuple[set[str], set[str]]]:
    """The globals a statement the walk doesn't fold may assign, a field of one at any depth included, and those
    whose tables it may reach, through the bodies of the functions it calls; or None if it may call code the walk
    can't name."""
    assigned: set[str] = set()
    named: set[str] = set()
    pending: list[ast.Syntax] = [stmt]
    reached: set[str] = set()
    while pending:
        node = pending.pop()
        walked = start.res.syntax.nodes(node)
        callees = {id(inner.func) for inner in walked if isinstance(inner, ast.Call)}
        for inner in walked:
            if isinstance(inner, (ast.Assign, ast.CompoundAssign)):
                for target in inner.targets if isinstance(inner, ast.Assign) else (inner.target,):
                    written: ast.Expr = target
                    while isinstance(written, ast.Index):
                        written = written.obj
                    if isinstance(written, ast.Name) and isinstance(start.res.binding(written), EnvRef):
                        return None
                    if isinstance(written, ast.Name) and isinstance(start.res.binding(written), GlobalRef):
                        assigned.add(written.name)
            if isinstance(inner, ast.MethodCall):
                return None
            if isinstance(inner, ast.Call):
                callee = inner.func
                if isinstance(callee, ast.Name) and isinstance(start.res.binding(callee), HeaderRef):
                    if not start.is_builtin(callee.name):
                        return None
                    continue
                if not (isinstance(callee, ast.Name) and isinstance(start.res.binding(callee), GlobalRef)):
                    return None
                if callee.name in start.defined and not start.is_builtin(callee.name):
                    if callee.name not in reached:
                        reached.add(callee.name)
                        pending.append(start.defined[callee.name].definition.body)
                elif not start.is_builtin(callee.name):
                    return None
            if isinstance(inner, ast.Name) and isinstance(start.res.binding(inner), GlobalRef):
                if inner.name == "_ENV":
                    return None
                if id(inner) not in callees:
                    named.add(inner.name)
    return assigned, named


def table_paths(env: dict[str, Union[Folded, Unknown]]) -> dict[int, tuple[str, tuple[Scalar, ...]]]:
    """For each table the globals hold, by id, a global and the keys reaching it from there."""
    found: dict[int, tuple[str, tuple[Scalar, ...]]] = {}
    pending: list[tuple[FoldedTable, str, tuple[Scalar, ...]]] = [
        (value, name, ()) for name, value in sorted(env.items(), key=lambda item: item[0])
        if isinstance(value, FoldedTable)]
    while pending:
        table, name, keys = pending.pop(0)
        if id(table) in found:
            continue
        found[id(table)] = (name, keys)
        entries = [((i + 1) << 16, item) for i, item in enumerate(table.array)] + list(table.hash)
        pending.extend((item, name, keys + (key,)) for key, item in entries
                       if isinstance(item, FoldedTable) and not isinstance(key, FoldedTable))
    return found


def keyed_by_table(done: tuple[Evaluation, dict[str, Folded]]) -> bool:
    evaluation, written = done
    items = list(evaluation.results) + list(written.values()) + [arg for _, args in evaluation.console for arg in args]
    return any(isinstance(key, FoldedTable) for table in tables_within(tuple(items)) for key, _ in table.hash)
