"""Type inference for a function's locals: the set of Lua types each one can hold.

A type is a set of the runtime's tags (nil, boolean, number, ...), as a bitmask; the empty set is "nothing
seen yet" and ANY is every tag. Booleans are split into true and false, so `c and x or y` knows the false
that `c and x` can give is replaced by y. Each local's type is the union of the types of everything assigned to it,
worked out to a fixed point starting from the empty set, so self-referencing updates like `x = x + 1` keep
the type the rest of their assignments give them. Locals that only ever hold numbers live in raw fixed-point
C variables.

Expressions whose type isn't known here are ANY: parameters, upvalues, globals, table fields and the results
of calls into Lua code.
"""
from dataclasses import dataclass, field
from typing import Callable, Optional

from . import ast
from .resolve import EnvRef, FunctionInfo, GlobalRef, LocalRef, Resolution, Var, is_constant_glyph
from .summaries import direct_callee

NIL, FALSE, TRUE, NUM, STR, TAB, FUN, THREAD = (1 << i for i in range(8))
BOOL = FALSE | TRUE
ANY = NIL | BOOL | NUM | STR | TAB | FUN | THREAD
NONE = 0
# what holds no reference: values of these types need no counting when copied or dropped
SCALAR = NIL | BOOL | NUM
FALSY = NIL | FALSE

# builtins (runtime or console) whose result is always a number, whatever their arguments
NUMERIC_BUILTINS = {
    "flr", "ceil", "abs", "sgn", "min", "max", "mid", "sqrt", "sin", "cos", "atan2",
    "band", "bor", "bxor", "bnot", "shl", "shr", "lshr", "rotl", "rotr",
    "peek", "peek2", "peek4", "mget", "pget", "sget", "time", "t", "dget", "count",
}
ARITHMETIC = {"+", "-", "*", "/", "%", "\\", "^"}
ARITHMETIC_METAMETHODS = ("__add", "__sub", "__mul", "__div", "__mod", "__pow", "__idiv", "__unm")
METAMETHODS = set(ARITHMETIC_METAMETHODS) | {"__len", "__concat"}
BITWISE = {"&", "|", "^^", "<<", ">>", ">>>", "<<>", ">><"}
COMPARISON = {"==", "~=", "!=", "<", "<=", ">", ">="}


def only(t: int, tags: int) -> bool:
    """Whether a type can only hold these tags, and has been seen holding something."""
    return t != NONE and t & ~tags == 0


@dataclass
class TypeSummaries:
    """What calls to the cart's directly called functions pass and get back (infer_summaries)."""
    # id(FunctionInfo) -> each parameter's type, for functions that are only ever called directly
    params: dict[int, list[int]] = field(default_factory=dict)
    # id(FunctionInfo) -> the type of its first result
    results: dict[int, int] = field(default_factory=dict)
    # global name -> what it can hold, for the cart's own globals (not its functions); others are ANY
    globals: dict[str, int] = field(default_factory=dict)
    # field name -> what reading it can give, whatever the table; None when something could write any field
    # with anything, which makes every field ANY
    fields: Optional[dict[str, int]] = field(default_factory=dict)
    # what writes with a computed key that could be a string can put in any field
    any_field: int = NONE
    # the metamethods the cart can define; without them operators can't run its code
    metamethods: frozenset = frozenset()

    def field_type(self, name: str) -> int:
        return ANY if self.fields is None else self.fields.get(name, NIL) | self.any_field

    def may_define(self, *names: str) -> bool:
        return self.fields is None or any(n in self.metamethods for n in names)


@dataclass(frozen=True)
class _Known:
    """A source whose type is known without an expression: a parameter's, from its callers."""
    type: int


class TypeAnalysis:
    def __init__(self, res: Resolution, is_builtin: Callable[[str], bool],
                 summaries: TypeSummaries, known_globals: dict[str, FunctionInfo]):
        self.res = res
        self.is_builtin = is_builtin
        self.summaries = summaries
        self.known_globals = known_globals
        self.var_types: dict[int, int] = {}

    def analyze(self, body: ast.Block, for_vars: Callable[[ast.Stmt], list[Var]],
                params: list[Var] = (), param_types: Optional[list[int]] = None) -> "TypeAnalysis":
        """Types for the function's parameters and the locals declared directly in its body (not nested
        functions). Without param_types, a parameter is whatever a caller could pass."""
        self.for_vars = for_vars
        # var id -> the expressions assigned to it; None stands for nil or an unknown value
        self.sources: dict[int, list[Optional[ast.Expr]]] = {}
        self.vars: dict[int, Var] = {}
        for i, p in enumerate(params):
            self._note(p, _Known(param_types[i]) if param_types is not None else None)
        self._block(body)
        # captured locals that are reassigned live in shared boxes, which nested functions can write
        self.var_types = {vid: (ANY if var.boxed else NONE) for vid, var in self.vars.items()}
        changed = True
        while changed:
            changed = False
            for vid, var in self.vars.items():
                if var.boxed:
                    continue
                t = NONE
                for src in self.sources[vid]:
                    t |= ANY if src is None else src.type if isinstance(src, _Known) else self.type_of(src)
                if t != self.var_types[vid]:
                    self.var_types[vid] = t
                    changed = True
        return self

    def numeric_vars(self) -> set[int]:
        """ids of the locals that only ever hold numbers."""
        return {vid for vid, t in self.var_types.items() if t == NUM}

    def scalar_vars(self) -> set[int]:
        """ids of the other locals that never hold a reference: booleans, nil, and numbers mixed with those."""
        return {vid for vid, t in self.var_types.items() if only(t, SCALAR) and t != NUM}

    def is_scalar(self, e: ast.Expr) -> bool:
        return only(self.type_of(e), SCALAR)

    def is_num(self, e: ast.Expr) -> bool:
        return only(self.type_of(e), NUM)

    def type_of(self, e: ast.Expr) -> int:
        match e:
            case ast.Number():
                return NUM
            case ast.Nil():
                return NIL
            case ast.Bool(_, value):
                return TRUE if value else FALSE
            case ast.String():
                return STR
            case ast.Table():
                return TAB
            case ast.Function():
                return FUN
            case ast.Paren(_, inner):
                return self.type_of(inner)
            case ast.Index(_, _, ast.String(_, key)):
                return self.summaries.field_type(key.decode("latin1"))
            case ast.Name():
                binding = self.res.binding(e)
                if isinstance(binding, LocalRef):
                    return self.var_types.get(id(binding.var), ANY)
                if isinstance(binding, EnvRef):
                    # a free name under a local _ENV is that table's field
                    return self.summaries.field_type(e.name)
                if isinstance(binding, GlobalRef) and is_constant_glyph(self.res, binding.name):
                    return NUM
                if isinstance(binding, GlobalRef):
                    return self.summaries.globals.get(binding.name, ANY)
                return ANY
            case ast.UnOp(_, op, operand):
                if op == "-":
                    # as for arithmetic: only a table could have __unm
                    if not self.summaries.may_define("__unm"):
                        return NUM
                    return NUM if self.type_of(operand) & ~(SCALAR | STR) == 0 else ANY
                if op == "#":
                    # a string's or table's length, unless a table could have __len
                    return ANY if self.summaries.may_define("__len") else NUM
                if op == "~":
                    return NUM
                if op == "not":
                    return BOOL
                return ANY
            case ast.BinOp(_, op, left, right):
                if op in ARITHMETIC:
                    # without a table on either side no metamethod can run: the result is a number, or an
                    # error for nil and booleans, and strings convert. A cart that never defines an arithmetic
                    # metamethod has no table that could.
                    if not self.summaries.may_define(*ARITHMETIC_METAMETHODS):
                        return NUM
                    lt, rt = self.type_of(left), self.type_of(right)
                    return NUM if (lt | rt) & ~(SCALAR | STR) == 0 else ANY
                if op == "..":
                    return ANY if self.summaries.may_define("__concat") else STR
                # bitwise operators return a number or raise an error
                if op in BITWISE:
                    return NUM
                if op in COMPARISON:
                    return BOOL
                # `and` gives its left side when that's falsy, `or` when it's truthy, and otherwise its right
                if op == "and":
                    return (self.type_of(left) & FALSY) | self.type_of(right)
                if op == "or":
                    return (self.type_of(left) & ~FALSY) | self.type_of(right)
                return ANY
            case ast.Call(_, func, args):
                if isinstance(func, ast.Name):
                    binding = self.res.binding(func)
                    if isinstance(binding, GlobalRef) and binding.name in NUMERIC_BUILTINS and self.is_builtin(binding.name):
                        return NUM
                    if isinstance(binding, GlobalRef) and binding.name == "rnd" and self.is_builtin("rnd"):
                        # a random number below its argument, unless that's a table to pick an element from
                        return ANY if args and self.type_of(args[0]) & TAB else NUM
                callee = direct_callee(self.res, e, self.known_globals)
                if callee is not None and id(callee) in self.summaries.results:
                    return self.summaries.results[id(callee)]
                return ANY
        return ANY

    # ---- collecting assignments ----

    def _note(self, var: Var, source: Optional[ast.Expr]):
        self.vars[id(var)] = var
        self.sources.setdefault(id(var), []).append(source)

    def _block(self, block: ast.Block):
        for s in block.stmts:
            self._stmt(s)

    def _stmt(self, s: ast.Stmt):
        match s:
            case ast.Local(_, _, values):
                for i, var in enumerate(self.res.declarations[id(s)]):
                    self._note(var, self._source(values, i, len(self.res.declarations[id(s)])))
            case ast.LocalFunction():
                (var,) = self.res.declarations[id(s)]
                self._note(var, None)
            case ast.Assign(_, targets, values):
                for i, t in enumerate(targets):
                    if isinstance(t, ast.Name):
                        binding = self.res.binding(t)
                        if isinstance(binding, LocalRef):
                            self._note(binding.var, self._source(values, i, len(targets)))
            case ast.CompoundAssign(_, target, op, value):
                if isinstance(target, ast.Name):
                    binding = self.res.binding(target)
                    if isinstance(binding, LocalRef):
                        self._note(binding.var, ast.BinOp(s.line, op, target, value))
            case ast.Do(_, body) | ast.While(_, _, body):
                self._block(body)
            case ast.Repeat(_, body, _):
                self._block(body)
            case ast.If(_, clauses, orelse):
                for _, body in clauses:
                    self._block(body)
                if orelse is not None:
                    self._block(orelse)
            case ast.NumericFor(_, _, _, _, _, body):
                (var,) = self.for_vars(s)
                self._note(var, ast.Number(s.line, 0))
                self._block(body)
            case ast.GenericFor(_, _, _, body):
                for var in self.for_vars(s):
                    self._note(var, None)
                self._block(body)

    @staticmethod
    def _source(values, i: int, ntargets: int) -> Optional[ast.Expr]:
        # past the listed values a target gets nil or a trailing call's extra results, unknown either way
        if i >= len(values):
            return None
        # a trailing call that fills several targets is spread over them, and its first result may be nil too
        # (peek4(a, 0) returns nothing), so it isn't the single number its builtin's type says
        spread = i == len(values) - 1 and ntargets > len(values)
        if spread and isinstance(values[i], (ast.Call, ast.MethodCall, ast.Vararg)):
            return None
        return values[i]


def _own_calls_and_returns(body: ast.Block) -> tuple[list[ast.Call], list[ast.Return]]:
    """The calls and returns of this function's own body; nested functions have theirs."""
    calls: list[ast.Call] = []
    returns: list[ast.Return] = []

    def walk(node):
        if isinstance(node, ast.Function):
            return
        if isinstance(node, (list, tuple)):
            for x in node:
                walk(x)
            return
        if isinstance(node, ast.Call):
            calls.append(node)
        if isinstance(node, ast.Return):
            returns.append(node)
        if hasattr(node, "__dataclass_fields__"):
            for f in node.__dataclass_fields__:
                walk(getattr(node, f))

    walk(body.stmts)
    return calls, returns


def _own_global_assignments(res: Resolution, body: ast.Block) -> list[tuple[str, Optional[ast.Expr]]]:
    """(global name, what's assigned) for each assignment to a global in this function's own body; None is a
    value that can't be told from here: a call or `...` spread over several targets."""
    found: list[tuple[str, Optional[ast.Expr]]] = []

    def walk(node):
        if isinstance(node, ast.Function):
            return
        if isinstance(node, (list, tuple)):
            for x in node:
                walk(x)
            return
        if isinstance(node, ast.Assign):
            for i, t in enumerate(node.targets):
                if isinstance(t, ast.Name) and isinstance(res.binding(t), GlobalRef):
                    spread = i >= len(node.values) - 1 and len(node.values) > 0 and \
                        isinstance(node.values[-1], (ast.Call, ast.MethodCall, ast.Vararg)) and len(node.targets) > len(node.values)
                    found.append((t.name, None if spread else node.values[i] if i < len(node.values) else ast.Nil(t.line)))
        if isinstance(node, ast.CompoundAssign) and isinstance(node.target, ast.Name) \
                and isinstance(res.binding(node.target), GlobalRef):
            found.append((node.target.name, ast.BinOp(node.line, node.op, node.target, node.value)))
        if hasattr(node, "__dataclass_fields__"):
            for f in node.__dataclass_fields__:
                walk(getattr(node, f))

    walk(body.stmts)
    return found


# builtins that can run the cart's own code, through the functions they're given
_CALLING_BUILTINS = {"foreach", "coresume", "load", "run", "menuitem", "sort"}


def _field_name(key: ast.Expr) -> Optional[str]:
    return key.value.decode("latin1") if isinstance(key, ast.String) else None


def _own_field_writes(res: Resolution, body: ast.Block, is_builtin: Callable[[str], bool]):
    """What this function's own body writes to tables: (field name, value) for writes with a constant key,
    and (key, value) for writes with a computed one, whose key's type decides whether it could hit a field.
    A value of None is one that can't be told from here."""
    named: list[tuple[str, Optional[ast.Expr]]] = []
    computed: list[tuple[ast.Expr, Optional[ast.Expr]]] = []
    # loops over pairs(), next or ipairs: id -> (key var, value var)
    copying: list[tuple] = []

    def preserves_names(key: ast.Expr, value: Optional[ast.Expr]) -> bool:
        """`dst[k] = v` with k and v straight from an enclosing `for k, v in pairs(src)`: field k gets what
        field k held, so no field gets anything new."""
        if not (isinstance(key, ast.Name) and isinstance(value, ast.Name)):
            return False
        kb, vb = res.bindings.get(id(key)), res.bindings.get(id(value))
        if not (isinstance(kb, LocalRef) and isinstance(vb, LocalRef)):
            return False
        return any(kb.var is k and vb.var is v and not k.reassigned and not v.reassigned for k, v in copying)

    def value_of(node: ast.Assign, i: int) -> Optional[ast.Expr]:
        spread = len(node.targets) > len(node.values) and i >= len(node.values) - 1 and node.values and \
            isinstance(node.values[-1], (ast.Call, ast.MethodCall, ast.Vararg))
        return None if spread else node.values[i] if i < len(node.values) else ast.Nil(node.line)

    def target(t: ast.Expr, value: Optional[ast.Expr]):
        if isinstance(t, ast.Index):
            name = _field_name(t.key)
            if name is not None:
                named.append((name, value))
            elif not preserves_names(t.key, value):
                computed.append((t.key, value))
        elif isinstance(t, ast.Name) and isinstance(res.binding(t), EnvRef):
            named.append((t.name, value))

    def walk(node):
        if isinstance(node, ast.Function):
            return
        if isinstance(node, (list, tuple)):
            for x in node:
                walk(x)
            return
        if isinstance(node, ast.GenericFor) and len(node.names) >= 2 and node.exprs:
            first = node.exprs[0]
            if isinstance(first, ast.Call) and isinstance(first.func, ast.Name) \
                    and isinstance(res.binding(first.func), GlobalRef) and first.func.name in ("pairs", "ipairs") \
                    and is_builtin(first.func.name) \
                    or isinstance(first, ast.Name) and first.name == "next" and is_builtin("next"):
                k, v = res.declarations[id(node)][:2]
                copying.append((k, v))
                walk(node.body)
                copying.pop()
                return
        if isinstance(node, ast.Assign):
            for i, t in enumerate(node.targets):
                target(t, value_of(node, i))
        if isinstance(node, ast.CompoundAssign):
            target(node.target, ast.BinOp(node.line, node.op, node.target, node.value))
        if isinstance(node, ast.Table):
            for f in node.fields:
                if f.key is None:
                    continue
                name = _field_name(f.key)
                if name is not None:
                    named.append((name, f.value))
                else:
                    computed.append((f.key, f.value))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) \
                and isinstance(res.binding(node.func), GlobalRef) and is_builtin(node.func.name):
            if node.func.name == "rawset" and len(node.args) >= 2:
                name = _field_name(node.args[1])
                value = node.args[2] if len(node.args) > 2 else ast.Nil(node.line)
                if name is not None:
                    named.append((name, value))
                else:
                    computed.append((node.args[1], value))
            if node.func.name == "pack":
                named.append(("n", ast.Number(node.line, 0)))
        if hasattr(node, "__dataclass_fields__"):
            for f in node.__dataclass_fields__:
                walk(getattr(node, f))

    walk(body.stmts)
    return named, computed


def initialized_at_start(res: Resolution, chunk: ast.Block, is_builtin: Callable[[str], bool]) -> set[str]:
    """Globals the main chunk assigns before anything can read them: in the straight-line statements at its
    top, up to the first one that could run the cart's own code. A global that isn't in here can be read while
    it's still nil."""
    done: set[str] = set()

    def runs_cart_code(node) -> bool:
        # a function's body doesn't run where it's defined
        if isinstance(node, ast.Function):
            return False
        if isinstance(node, (list, tuple)):
            return any(runs_cart_code(x) for x in node)
        if isinstance(node, ast.MethodCall):
            return True
        if isinstance(node, ast.Call):
            f = node.func
            builtin = isinstance(f, ast.Name) and isinstance(res.binding(f), GlobalRef) and is_builtin(f.name)
            if not builtin or f.name in _CALLING_BUILTINS:
                return True
        # reading a table, arithmetic, comparing, concatenating or taking a length can reach a metamethod
        if isinstance(node, ast.Index):
            return True
        if isinstance(node, ast.BinOp) and node.op not in ("and", "or"):
            return True
        if isinstance(node, ast.UnOp) and node.op != "not":
            return True
        if hasattr(node, "__dataclass_fields__"):
            return any(runs_cart_code(getattr(node, f)) for f in node.__dataclass_fields__)
        return False

    # read before it's assigned, even in these statements, a global is still nil there
    read: set[str] = set()

    def note_reads(node):
        if isinstance(node, ast.Function):
            return
        if isinstance(node, (list, tuple)):
            for x in node:
                note_reads(x)
            return
        if isinstance(node, ast.Name) and isinstance(res.bindings.get(id(node)), GlobalRef):
            read.add(node.name)
        if hasattr(node, "__dataclass_fields__"):
            for f in node.__dataclass_fields__:
                note_reads(getattr(node, f))

    for stmt in chunk.stmts:
        if not isinstance(stmt, (ast.Assign, ast.Local, ast.LocalFunction)) or runs_cart_code(stmt):
            break
        note_reads(stmt.values if isinstance(stmt, (ast.Assign, ast.Local)) else [])
        if isinstance(stmt, ast.Assign):
            for i, t in enumerate(stmt.targets):
                if isinstance(t, ast.Name) and isinstance(res.binding(t), GlobalRef) and i < len(stmt.values) \
                        and t.name not in read:
                    done.add(t.name)
    return done


def escaping_functions(res: Resolution, chunk: ast.Block, known_globals: dict[str, FunctionInfo],
                       entry_points: tuple[str, ...], uses_env: bool) -> set[str]:
    """Known global functions that can be called other than directly: named anywhere but as a call's function,
    called by the engine, or reachable through the global _ENV."""
    if uses_env:
        return set(known_globals)
    escaping = {name for name in entry_points if name in known_globals}
    called: set[int] = set()

    def walk(node):
        if isinstance(node, (list, tuple)):
            for x in node:
                walk(x)
            return
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            called.add(id(node.func))
        # a known global's one assignment is its definition, not a use
        if isinstance(node, ast.Assign):
            called.update(id(t) for t in node.targets if isinstance(t, ast.Name))
        if isinstance(node, ast.Name) and node.name in known_globals and id(node) not in called \
                and isinstance(res.bindings.get(id(node)), GlobalRef):
            escaping.add(node.name)
        if hasattr(node, "__dataclass_fields__"):
            for f in node.__dataclass_fields__:
                walk(getattr(node, f))

    walk(chunk.stmts)
    return escaping


def argument_types(analysis: "TypeAnalysis", call: ast.Call, nparams: int,
                   result_count: Callable[[ast.Expr], int]) -> list[int]:
    """The type each of nparams parameters gets from this call. A trailing call whose results are counted
    gives its first result's type and then its other results', which aren't known; past them, or past a short
    argument list, a parameter gets nil. An uncounted trailing call or `...` could put anything there."""
    args = call.args
    spread = bool(args) and isinstance(args[-1], (ast.Call, ast.MethodCall, ast.Vararg))
    fixed = len(args) - 1 if spread else len(args)
    count = result_count(args[-1]) if spread else 0
    types = []
    for i in range(nparams):
        if i < fixed:
            types.append(analysis.type_of(args[i]))
        elif spread and count < 0:
            types.append(ANY)
        elif i < fixed + count:
            types.append(analysis.type_of(args[-1]) if i == fixed else ANY)
        else:
            types.append(NIL)
    return types


def infer_summaries(res: Resolution, functions: list[tuple[FunctionInfo, ast.Block]],
                    known_globals: dict[str, FunctionInfo], is_builtin: Callable[[str], bool],
                    escaping: set[str], result_count: Callable[[ast.Expr], int],
                    chunk: Optional[ast.Block] = None, uses_env: bool = False) -> TypeSummaries:
    """Each directly called function's result type and, for those only ever called directly, its parameters'
    types: what its calls pass. A fixed point over the whole cart, since what a function gets decides what it
    passes on and returns; everything starts as nothing seen and only grows."""
    direct_only = {id(info) for name, info in known_globals.items() if name not in escaping}
    infos = {id(info): info for info in known_globals.values()}
    # the cart's own globals: everything assigned that isn't one of its functions. Through the global _ENV any
    # name can be written with anything, so then none is tracked.
    assigned = [_own_global_assignments(res, body) for _, body in functions]
    tracked = set() if uses_env else {name for found in assigned for name, _ in found} - set(known_globals)
    # until it's first assigned, a global reads as nil
    start = initialized_at_start(res, chunk, is_builtin) if chunk is not None else set()
    current = TypeSummaries(
        params={fid: [NONE] * len(infos[fid].params) for fid in direct_only},
        results={fid: NONE for fid in infos},
        globals={name: NONE if name in start else NIL for name in tracked})
    for_vars = lambda stmt: res.declarations[id(stmt)]
    parts = [(info, body, *_own_calls_and_returns(body), found, *_own_field_writes(res, body, is_builtin))
             for (info, body), found in zip(functions, assigned)]
    # through the global _ENV a missing field can come from any global, which aren't tracked as fields
    if uses_env:
        current.fields = None
    while True:
        params = {fid: list(types) for fid, types in current.params.items()}
        results = dict(current.results)
        globals_ = dict(current.globals)
        fields = None if current.fields is None else dict(current.fields)
        any_field = current.any_field
        for info, body, calls, returns, found, named, computed in parts:
            analysis = TypeAnalysis(res, is_builtin, current, known_globals).analyze(
                body, for_vars, info.params, current.params.get(id(info)))
            for name, value in found:
                if name in globals_:
                    globals_[name] |= ANY if value is None else analysis.type_of(value)
            if fields is not None:
                for name, value in named:
                    fields[name] = fields.get(name, NIL) | (ANY if value is None else analysis.type_of(value))
                # a computed key that could be a string could put its value in any field
                for key, value in computed:
                    if analysis.type_of(key) & STR:
                        any_field |= ANY if value is None else analysis.type_of(value)
            for call in calls:
                callee = direct_callee(res, call, known_globals)
                if callee is None or id(callee) not in params:
                    continue
                for i, t in enumerate(argument_types(analysis, call, len(callee.params), result_count)):
                    params[id(callee)][i] |= t
            if id(info) in results:
                for r in returns:
                    results[id(info)] |= analysis.type_of(r.values[0]) if r.values else NIL
                body_falls = not body.stmts or not isinstance(body.stmts[-1], ast.Return)
                if body_falls:
                    results[id(info)] |= NIL
        # an __index function can answer for any missing field with anything
        if fields is not None and (fields.get("__index", NIL) | any_field) & FUN:
            fields = None
        # the metamethods named anywhere; a computed write that could store a function might define any
        metamethods = frozenset() if fields is None else \
            frozenset(n for n in fields if n in METAMETHODS) | (frozenset(METAMETHODS) if any_field & (FUN | TAB) else frozenset())
        if params == current.params and results == current.results and globals_ == current.globals \
                and fields == current.fields and any_field == current.any_field and metamethods == current.metamethods:
            break
        current = TypeSummaries(params, results, globals_, fields, any_field, metamethods)
    # nothing seen means never called or never returning: nothing to rely on
    return TypeSummaries(
        params={fid: [t or ANY for t in types] for fid, types in current.params.items()},
        results={fid: t or ANY for fid, t in current.results.items()},
        globals={name: t or ANY for name, t in current.globals.items()},
        fields=current.fields, any_field=current.any_field, metamethods=current.metamethods)
