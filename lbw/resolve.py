"""Name resolution: binds every name to a local, an upvalue or a global, and works out closure captures.

A variable referenced from a nested function is captured. Captured variables that are assigned after their
declaration need a shared box, so the declaring function and its closures see each other's writes; all other
captured variables are copied into the closure when it is created.
"""
from dataclasses import dataclass, field, replace
from typing import Callable, Iterable, Optional, Union

from . import ast, p8scii
from .lexer import GLYPH_GLOBALS


# Lua 5.2's own limit, which a closure's upvalue count in the runtime is sized to
MAX_UPVALUES = 255


class ResolveError(Exception):
    def __init__(self, message: str, line: int):
        super().__init__(f"line {line}: {message}")
        self.line = line


# pico-8 runs a cart after a hidden header declaring these as locals of the main chunk, each holding what the global
# of its name held at startup (`local time,sub,... = time,sub,...`), so the cart calls them through those locals:
# a store into the global table leaves them be, a local _ENV hides none of them, and assigning one by name assigns
# the local, leaving the global as it was
HEADER_LOCALS = tuple("""
    time sub chr ord tostr tonum add del deli clip color pal palt fillp pget pset sget sset fget fset circ circfill
    rect rectfill oval ovalfill line spr sspr mget mset tline peek poke peek2 poke2 peek4 poke4 memcpy memset max min
    mid flr ceil cos sin atan2 rand srand band bor bxor bnot shl shr lshr rotl rotr
""".split())

@dataclass(eq=False)
class Var:
    name: str
    func: "FunctionInfo"
    line: int
    # position among every variable the cart declares, in source order
    ordinal: int
    captured: bool = False
    # assigned anywhere besides its declaration
    reassigned: bool = False

    @property
    def boxed(self) -> bool:
        return self.captured and self.reassigned

    # compared by identity, and hashed by its place in the source rather than its address, which changes from one
    # process to the next, and so would the order sets of variables are walked in
    def __hash__(self) -> int:
        return self.ordinal


@dataclass(frozen=True)
class LocalRef:
    var: Var


@dataclass(frozen=True)
class UpvalueRef:
    var: Var
    index: int     # position in the referencing function's upvalue list


@dataclass(frozen=True)
class GlobalRef:
    name: str


@dataclass(frozen=True)
class HeaderRef:
    """A local of the hidden header (HEADER_LOCALS) the cart never assigns, so it always holds what the global of its
    name held when the cart started: the builtin, or nil for a name that has none."""
    name: str


@dataclass(frozen=True)
class EnvRef:
    """A free name under a local `_ENV`: a field of that local's value rather than a global."""
    env: Union[LocalRef, UpvalueRef]
    name: str


Binding = Union[LocalRef, UpvalueRef, GlobalRef, HeaderRef, EnvRef]


BindingKey = tuple[Union[int, str, "BindingKey"], ...]


def binding_order(binding: Binding) -> BindingKey:
    # a binding's repr walks its variable's whole function, so ordering by it is far too slow
    match binding:
        case LocalRef(var):
            return (0, var.ordinal)
        case UpvalueRef(var, index):
            return (1, var.ordinal, index)
        case GlobalRef(name):
            return (2, name)
        case EnvRef(env, name):
            return (3, binding_order(env), name)
        case HeaderRef(name):
            return (4, name)
    raise TypeError(f"not a binding: {binding!r}")


@dataclass(eq=False)
class FunctionInfo:
    node: Optional[ast.Function]        # None for the cart's top-level chunk
    parent: Optional["FunctionInfo"]
    # what the compiler knows the function by: its place among the cart's functions in source order, the main
    # chunk's 0, so that whatever is ordered by function comes out the same from one compile to the next
    index: int
    params: list[Var] = field(default_factory=list)
    locals: list[Var] = field(default_factory=list)    # every local declared in the body, params excluded
    # variables of enclosing functions this one needs, in order; includes ones only passed down to nested functions
    upvalues: list[Var] = field(default_factory=list)
    children: list["FunctionInfo"] = field(default_factory=list)

    # compared by identity, and hashed by its index rather than its address, which changes from one process to the
    # next, and so would the order sets of functions are walked in
    def __hash__(self) -> int:
        return self.index

    @property
    def definition(self) -> ast.Function:
        """The node of a function the cart defines, which every function but the main chunk is."""
        assert self.node is not None, "the main chunk is no function node"
        return self.node

    def upvalue_index(self, var: Var, line: int) -> int:
        if var not in self.upvalues:
            if len(self.upvalues) == MAX_UPVALUES:
                where = f"the function at line {self.node.line}" if self.node is not None else "the main chunk"
                raise ResolveError(f"{where} captures more than {MAX_UPVALUES} variables", line)
            self.upvalues.append(var)
        return self.upvalues.index(var)


@dataclass
class Resolution:
    main: FunctionInfo
    functions: dict[int, FunctionInfo]          # id(ast.Function) -> info
    bindings: dict[int, Binding]                # id(ast.Name) -> binding
    declarations: dict[int, list[Var]]          # id(Local / LocalFunction / for statement) -> declared vars
    # globals assigned somewhere in the cart, by name or by a literal key of the global _ENV; predefined glyph globals
    # that are never assigned are constants
    assigned_globals: set[str]
    goto_targets: dict[int, ast.Label]          # id(ast.Goto) -> label
    # the main chunk's _ENV, declared for a cart that assigns the global _ENV (resolve_cart)
    chunk_env: Optional[Var] = None
    # id(ast.Return) of each `return f(...)` whose f names the function it's in (_self_tail_calls)
    self_tail_calls: frozenset[int] = frozenset()
    # id(node) -> what the compiler knows the node by: its place in a walk of the chunk in source order, from 1 as
    # the global table is site 0. An id is an address, which differs from one compile to the next, and anything
    # ordered by it would then come out in another order each time.
    ordinals: dict[int, int] = field(default_factory=dict)
    # the walks of the chunk the passes after resolving make, found once
    syntax: ast.SyntaxIndex = field(default_factory=lambda: ast.SyntaxIndex(ast.Block(())))

    def function(self, node: ast.Function) -> FunctionInfo:
        return self.functions[id(node)]

    def ordinal(self, node: ast.Syntax) -> int:
        return self.ordinals[id(node)]

    def binding(self, name: ast.Name) -> Binding:
        return self.bindings[id(name)]

    def builtin_name(self, e: ast.Expr, is_builtin: Callable[[str], bool]) -> Optional[str]:
        """The builtin a name always holds: a global the cart never assigns, or a header local it never assigns."""
        if isinstance(e, ast.Name) and isinstance(self.binding(e), (GlobalRef, HeaderRef)) and is_builtin(e.name):
            return e.name
        return None


@dataclass
class _Scope:
    names: dict[str, Var] = field(default_factory=dict)
    labels: dict[str, ast.Label] = field(default_factory=dict)
    is_loop: bool = False


class Resolver:
    def __init__(self) -> None:
        self.functions: dict[int, FunctionInfo] = {}
        self.bindings: dict[int, Binding] = {}
        self.declarations: dict[int, list[Var]] = {}
        self.assigned_globals: set[str] = set()
        # header locals the cart assigns, which resolve_cart declares as locals of the main chunk
        self.assigned_header: set[str] = set()
        self.goto_targets: dict[int, ast.Label] = {}
        self.declared = 0
        self.main = FunctionInfo(node=None, parent=None, index=0)
        self.func = self.main
        # per function: stack of block scopes
        self.scopes = [_Scope()]
        # scope stacks of the enclosing functions, innermost last
        self.outer_scopes: list[list[_Scope]] = []
        self.pending_gotos: list[tuple[ast.Goto, list[_Scope]]] = []
        # what each function is stored in where it's defined: the local of a `local function`, or the variable or
        # global a lone `name = function` assigns
        self.defined_in: dict[int, Var | str] = {}
        # every `return name(...)` of a function, with the function it's in
        self.named_tail_calls: list[tuple[FunctionInfo, ast.Return, ast.Name]] = []

    def resolve(self, chunk: ast.Block) -> Resolution:
        main = self.main
        self._block_stmts(chunk)
        self._finish_gotos()
        syntax = ast.SyntaxIndex(chunk)
        ordinals: dict[int, int] = {}
        for node in syntax.order:
            ordinals.setdefault(id(node), len(ordinals) + 1)
        return Resolution(main, self.functions, self.bindings, self.declarations, self.assigned_globals, self.goto_targets,
                          self_tail_calls=self._self_tail_calls(), ordinals=ordinals, syntax=syntax)

    def _self_tail_calls(self) -> frozenset[int]:
        """The tail calls of a function through the name it was defined under, which ir.py lowers to a jump back
        to its start where the name still holds the function itself: Lua's tail calls take no stack, and a
        function walking a string a character at a time this way would otherwise recurse once per character.
        Each such function's parameters are then assigned again, by the jump."""
        found: set[int] = set()
        for info, stmt, name in self.named_tail_calls:
            defined = self.defined_in.get(id(info.node))
            match self.bindings[id(name)]:
                case GlobalRef(called) if called == defined:
                    pass
                case LocalRef(var) | UpvalueRef(var) if var is defined:
                    pass
                case _:
                    continue
            found.add(id(stmt))
            for param in info.params:
                param.reassigned = True
        return frozenset(found)

    # ---- scopes ----

    def _declare(self, name: str, line: int, is_param: bool = False) -> Var:
        var = Var(name, self.func, line, self.declared)
        self.declared += 1
        if is_param:
            self.func.params.append(var)
        else:
            self.func.locals.append(var)
        self.scopes[-1].names[name] = var
        return var

    def _lookup(self, name: str) -> Optional[Var]:
        # innermost first, then the enclosing functions' scopes (saved on _function's call stack)
        for scope in reversed(self.scopes):
            if name in scope.names:
                return scope.names[name]
        return self._lookup_outer(name)

    def _lookup_outer(self, name: str) -> Optional[Var]:
        for scopes in reversed(self.outer_scopes):
            for scope in reversed(scopes):
                if name in scope.names:
                    return scope.names[name]
        return None

    def _bind(self, name_node: ast.Name, assigned: bool = False) -> None:
        var = self._lookup(name_node.name)
        if var is not None:
            if assigned:
                var.reassigned = True
            self.bindings[id(name_node)] = self._var_ref(var, name_node.line)
            return
        if name_node.name in HEADER_LOCALS:
            if assigned:
                self.assigned_header.add(name_node.name)
            self.bindings[id(name_node)] = HeaderRef(name_node.name)
            return
        # as in Lua 5.2, a free name is a field of the _ENV in scope; only the cart's own is the globals
        env = self._lookup("_ENV")
        if env is not None:
            self.bindings[id(name_node)] = EnvRef(self._var_ref(env, name_node.line), name_node.name)
            return
        self.bindings[id(name_node)] = GlobalRef(name_node.name)
        if assigned:
            self.assigned_globals.add(name_node.name)

    def _var_ref(self, var: Var, line: int) -> Union[LocalRef, UpvalueRef]:
        if var.func is self.func:
            return LocalRef(var)
        var.captured = True
        # every function between the use and the declaration needs the variable as an upvalue,
        # so each closure has something to hand down to the next
        chain = []
        f = self.func
        while f is not var.func:
            chain.append(f)
            assert f.parent is not None, f"{var.name} is used outside the function declaring it"
            f = f.parent
        for f in reversed(chain):
            f.upvalue_index(var, line)
        return UpvalueRef(var, self.func.upvalue_index(var, line))

    def _push(self, is_loop: bool = False) -> _Scope:
        scope = _Scope(is_loop=is_loop)
        self.scopes.append(scope)
        return scope

    def _pop(self) -> None:
        self.scopes.pop()

    def _in_loop(self) -> bool:
        return any(s.is_loop for s in self.scopes)

    # ---- statements ----

    def _block(self, block: ast.Block, is_loop: bool = False, declare: Iterable[tuple[str, int, int]] = ()) -> None:
        self._push(is_loop)
        for name, line, key in declare:
            self.declarations.setdefault(key, []).append(self._declare(name, line))
        self._block_stmts(block)
        self._pop()

    def _block_stmts(self, block: ast.Block) -> None:
        # labels are visible throughout their block, also to gotos before them
        for stmt in block.stmts:
            if isinstance(stmt, ast.Label):
                if stmt.name in self.scopes[-1].labels:
                    raise ResolveError(f"label '{stmt.name}' already defined", stmt.line)
                self.scopes[-1].labels[stmt.name] = stmt
        for stmt in block.stmts:
            self._stmt(stmt)

    def _stmt(self, s: ast.Stmt) -> None:
        match s:
            case ast.Local(_, names, values):
                for v in values:
                    self._expr(v)
                # the new locals come into scope after their initializers
                self.declarations[id(s)] = [self._declare(n, s.line) for n in names]
            case ast.LocalFunction(_, name, func):
                # in scope inside its own body, so it can recurse
                var = self._declare(name, s.line)
                self.declarations[id(s)] = [var]
                self.defined_in[id(func)] = var
                self._function(func)
                # its own closure captures it before the function is stored into it, so that capture has to see
                # the later store: a shared box, as for any local assigned after it's captured
                if var.captured:
                    var.reassigned = True
            case ast.Assign(_, targets, values):
                for v in values:
                    self._expr(v)
                for t in targets:
                    self._target(t)
                if len(targets) == 1 and len(values) == 1 and isinstance(values[0], ast.Function):
                    match self.bindings.get(id(targets[0])):
                        case GlobalRef(name):
                            self.defined_in[id(values[0])] = name
                        case LocalRef(var) | UpvalueRef(var):
                            self.defined_in[id(values[0])] = var
            case ast.CompoundAssign(_, target, _, value):
                self._expr(value)
                self._target(target)
            case ast.CallStmt(_, call):
                self._expr(call)
            case ast.Do(_, body):
                self._block(body)
            case ast.While(_, cond, body):
                self._expr(cond)
                self._block(body, is_loop=True)
            case ast.Repeat(_, body, cond):
                # the condition can see the body's locals
                self._push(is_loop=True)
                self._block_stmts(body)
                self._expr(cond)
                self._pop()
            case ast.If(_, clauses, orelse):
                for cond, body in clauses:
                    self._expr(cond)
                    self._block(body)
                if orelse is not None:
                    self._block(orelse)
            case ast.NumericFor(_, var, start, stop, step, body):
                for e in (start, stop, step):
                    if e is not None:
                        self._expr(e)
                self._block(body, is_loop=True, declare=[(var, s.line, id(s))])
            case ast.GenericFor(_, names, exprs, body):
                for e in exprs:
                    self._expr(e)
                self._block(body, is_loop=True, declare=[(n, s.line, id(s)) for n in names])
            case ast.Return(_, values):
                for v in values:
                    self._expr(v)
                # a vararg function's arguments past its parameters would have to be kept for the next run
                if self.func.node is not None and not self.func.node.is_vararg and len(values) == 1 \
                        and isinstance(values[0], ast.Call) and isinstance(values[0].func, ast.Name):
                    self.named_tail_calls.append((self.func, s, values[0].func))
            case ast.Break():
                if not self._in_loop():
                    raise ResolveError("'break' outside a loop", s.line)
            case ast.Goto():
                self.pending_gotos.append((s, list(self.scopes)))
            case ast.Label():
                pass
            case _:
                raise AssertionError(f"unhandled statement {s!r}")

    def _finish_gotos(self) -> None:
        for goto, scopes in self.pending_gotos:
            for scope in reversed(scopes):
                if goto.label in scope.labels:
                    self.goto_targets[id(goto)] = scope.labels[goto.label]
                    break
            else:
                raise ResolveError(f"no visible label '{goto.label}' for goto", goto.line)

    def _target(self, t: ast.Target) -> None:
        if isinstance(t, ast.Name):
            self._bind(t, assigned=True)
        elif isinstance(t, ast.Index):
            self._expr(t.obj)
            self._expr(t.key)
            # `_ENV.name = v` assigns the global as `name = v` would where no local is named so; a header local's
            # global no name of the cart reads, so its builtin stays the header local's
            if isinstance(t.obj, ast.Name) and self.bindings[id(t.obj)] == GlobalRef("_ENV") \
                    and isinstance(t.key, ast.String):
                name = "".join(p8scii.CHARS[byte] for byte in t.key.value)
                if name not in HEADER_LOCALS:
                    self.assigned_globals.add(name)
        else:
            raise AssertionError(f"unassignable target {t!r}")

    # ---- expressions ----

    def _expr(self, e: ast.Expr) -> None:
        match e:
            case ast.Nil() | ast.Bool() | ast.Number() | ast.String():
                pass
            case ast.Vararg():
                if not self._is_vararg():
                    raise ResolveError("cannot use '...' outside a vararg function", e.line)
            case ast.Name():
                self._bind(e)
            case ast.Index(_, obj, key):
                self._expr(obj)
                self._expr(key)
            case ast.Call(_, func, args):
                self._expr(func)
                for a in args:
                    self._expr(a)
            case ast.MethodCall(_, obj, _, args):
                self._expr(obj)
                for a in args:
                    self._expr(a)
            case ast.Function():
                self._function(e)
            case ast.Table(_, fields):
                for f in fields:
                    if f.key is not None:
                        self._expr(f.key)
                    self._expr(f.value)
            case ast.BinOp(_, _, left, right):
                self._expr(left)
                self._expr(right)
            case ast.UnOp(_, _, operand):
                self._expr(operand)
            case ast.Paren(_, inner):
                self._expr(inner)
            case _:
                raise AssertionError(f"unhandled expression {e!r}")

    def _is_vararg(self) -> bool:
        # the top-level chunk is vararg in Lua, but carts are never called with arguments
        return self.func.node is not None and self.func.node.is_vararg

    def _function(self, node: ast.Function) -> None:
        info = FunctionInfo(node=node, parent=self.func, index=len(self.functions) + 1)
        self.func.children.append(info)
        self.functions[id(node)] = info

        saved_func, saved_scopes = self.func, self.scopes
        self.outer_scopes = self.outer_scopes + [saved_scopes]
        self.func = info
        self.scopes = [_Scope()]
        for p in node.params:
            self._declare(p, node.line, is_param=True)
        self._block_stmts(node.body)
        self.func, self.scopes = saved_func, saved_scopes
        self.outer_scopes = self.outer_scopes[:-1]


def resolve(chunk: ast.Block) -> Resolution:
    resolver = Resolver()
    res = resolver.resolve(chunk)
    assert not resolver.assigned_header, \
        f"the chunk assigns header locals {sorted(resolver.assigned_header)}, which only resolve_cart declares"
    return res


def resolve_cart(chunk: ast.Block) -> tuple[ast.Block, Resolution]:
    """The cart as pico-8 runs it, and its resolution. The header locals the cart assigns are declared before its
    first statement, each starting as the builtin its header local holds; those it never assigns stay HeaderRefs,
    the builtins themselves, which no function has to capture.

    In Lua 5.2 the main chunk's _ENV is a local every function captures, and a free name a field of it. The
    compiler gives free names the globals' slots instead, as `_ENV` can only change where the cart declares its
    own; a cart that assigns the global _ENV declares the chunk's one first, so that assigning it rebinds every
    free name of the cart, the globals reached through the _ENV table as before."""
    resolver = Resolver()
    res = resolver.resolve(chunk)
    assigned = tuple(name for name in HEADER_LOCALS if name in resolver.assigned_header)
    header = (ast.Local(0, assigned, tuple(ast.Name(0, name) for name in assigned)),) if assigned else ()
    declared = ast.Block(header + chunk.stmts) if assigned else chunk
    if assigned:
        res = resolve(declared)
    if "_ENV" not in res.assigned_globals:
        return declared, _header_last(res, header)
    env_declaration = ast.Local(0, ("_ENV",), (ast.Name(0, "_ENV"),))
    declared = ast.Block(header + (env_declaration,) + chunk.stmts)
    res = resolve(declared)
    [env] = res.declarations[id(env_declaration)]
    return declared, replace(_header_last(res, header), chunk_env=env)


def _header_last(res: Resolution, header: tuple[ast.Stmt, ...]) -> Resolution:
    """The resolution with the header's declaration numbered after the cart's own nodes, which then keep the
    numbers they have in a cart that assigns no header local."""
    if not header:
        return res
    declared = {id(node) for stmt in header for node in res.syntax.nodes(stmt)}
    ordered = [node for node in res.syntax.order if id(node) not in declared] \
        + [node for node in res.syntax.order if id(node) in declared]
    ordinals: dict[int, int] = {}
    for node in ordered:
        ordinals.setdefault(id(node), len(ordinals) + 1)
    return replace(res, ordinals=ordinals)


def is_constant_glyph(res: Resolution, name: str) -> bool:
    """Predefined glyph globals the cart never assigns can be compiled as constants."""
    return name in GLYPH_GLOBALS and name not in res.assigned_globals
