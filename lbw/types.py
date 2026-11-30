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
from typing import TYPE_CHECKING, Callable, Optional

from . import ast
from .resolve import EnvRef, FunctionInfo, GlobalRef, LocalRef, Resolution, Var, is_constant_glyph
from .summaries import UNKNOWN, ZERO_RESULT_BUILTINS, argument_count, direct_callee, fixed_builtin_results

if TYPE_CHECKING:
    from .effects import EffectSummaries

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
PURE_MATH_BUILTINS = {
    "flr", "ceil", "abs", "sgn", "min", "max", "mid", "sqrt", "sin", "cos", "atan2",
    "band", "bor", "bxor", "bnot", "shl", "shr", "lshr", "rotl", "rotr",
}
ARITHMETIC = {"+", "-", "*", "/", "%", "\\", "^"}
ARITHMETIC_METAMETHODS = ("__add", "__sub", "__mul", "__div", "__mod", "__pow", "__idiv", "__unm")
# what each operator can call, for telling whether code can run the cart's own code
OPERATOR_METAMETHODS = {
    "+": ("__add",), "-": ("__sub",), "*": ("__mul",), "/": ("__div",), "%": ("__mod",), "^": ("__pow",),
    "\\": ("__idiv",), "..": ("__concat",), "==": ("__eq",), "~=": ("__eq",), "!=": ("__eq",),
    "<": ("__lt",), ">": ("__lt",), "<=": ("__le",), ">=": ("__le",),
    "&": ("__band",), "|": ("__bor",), "^^": ("__bxor",), "<<": ("__shl",), ">>": ("__shr",),
    ">>>": ("__lshr",), "<<>": ("__rotl",), ">><": ("__rotr",),
}
UNARY_METAMETHODS = {"-": ("__unm",), "#": ("__len",), "~": ("__bnot",)}
METAMETHODS = {m for ms in OPERATOR_METAMETHODS.values() for m in ms} | {m for ms in UNARY_METAMETHODS.values() for m in ms} \
    | {"__newindex", "__pairs"}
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
    effects: Optional["EffectSummaries"] = None
    call_counts: dict[int, int] = field(default_factory=dict)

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
        self.read_types: dict[int, int] = {}

    def analyze(self, body: ast.Block, for_vars: Callable[[ast.Stmt], list[Var]],
                params: list[Var] = (), param_types: Optional[list[int]] = None) -> "TypeAnalysis":
        """Types for the function's parameters and the locals declared directly in its body (not nested
        functions). Without param_types, a parameter is whatever a caller could pass."""
        self.for_vars = for_vars
        self.read_types = {}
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
        initial = {LocalRef(p): param_types[i] if param_types is not None else ANY
                   for i, p in enumerate(params) if not p.boxed}
        _ReadTypes(self).block(body, initial)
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

    def operator_runs_code(self, e: ast.BinOp | ast.UnOp) -> bool:
        if isinstance(e, ast.BinOp):
            if e.op in ("and", "or") or e.op in BITWISE:
                return False
            operands = self.type_of(e.left) | self.type_of(e.right)
            names = OPERATOR_METAMETHODS[e.op]
        else:
            if e.op == "not" or e.op in ("~", "@", "%", "$"):
                return False
            operands = self.type_of(e.operand)
            names = UNARY_METAMETHODS[e.op]
        return not only(operands, SCALAR | STR) and self.summaries.may_define(*names)

    def preserves_values(self, e: ast.Expr) -> bool:
        match e:
            case ast.Nil() | ast.Bool() | ast.Number() | ast.String() | ast.Vararg() | ast.Function():
                return True
            case ast.Name():
                return not isinstance(self.res.binding(e), EnvRef) or self.summaries.fields is not None
            case ast.Paren(_, inner):
                return self.preserves_values(inner)
            case ast.Index(_, obj, key):
                return self.summaries.fields is not None and self.preserves_values(obj) and self.preserves_values(key)
            case ast.Call(_, func, args):
                if self.summaries.effects is not None:
                    effect = self.summaries.effects.call(e, self.res, self.known_globals, self.is_builtin, self.summaries)
                    return effect.preserves_values and self.preserves_values(func) \
                        and all(self.preserves_values(a) for a in args)
                return isinstance(func, ast.Name) and isinstance(self.res.binding(func), GlobalRef) \
                    and func.name in PURE_MATH_BUILTINS and self.is_builtin(func.name) \
                    and all(self.preserves_values(a) for a in args)
            case ast.BinOp(_, op, left, right):
                if not self.preserves_values(left) or not self.preserves_values(right):
                    return False
                if op in ("and", "or"):
                    return True
                return not self.operator_runs_code(e)
            case ast.UnOp(_, op, operand):
                if not self.preserves_values(operand):
                    return False
                if op == "not":
                    return True
                if op not in UNARY_METAMETHODS:
                    return False
                return not self.operator_runs_code(e)
        return False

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
                if id(e) in self.read_types:
                    return self.read_types[id(e)]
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
                    if isinstance(binding, GlobalRef) and self.is_builtin(binding.name):
                        if binding.name in ZERO_RESULT_BUILTINS:
                            return NIL
                        if binding.name == "all":
                            return FUN
                        if binding.name in ("btn", "btnp"):
                            count = argument_count(args, self.result_count)
                            return NUM | BOOL if count == UNKNOWN else NUM if count == 0 else BOOL
                        if binding.name == "rnd":
                            # a random number below its argument, unless that's a table to pick an element from
                            first = argument_types(self, e, 1, self.result_count)[0]
                            return ANY if first & TAB else NUM
                        if binding.name == "add":
                            return argument_types(self, e, 2, self.result_count)[1]
                        if binding.name == "print":
                            count = argument_count(args, self.result_count)
                            return NUM | NIL if count == UNKNOWN else NUM if count >= 3 else NIL
                callee = direct_callee(self.res, e, self.known_globals)
                if callee is not None and id(callee) in self.summaries.results:
                    return self.summaries.results[id(callee)]
                return ANY
        return ANY

    def result_count(self, e: ast.Expr) -> int:
        if id(e) in self.summaries.call_counts:
            return self.summaries.call_counts[id(e)]
        return fixed_builtin_results(self.res, e, self.is_builtin)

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


_Facts = dict[LocalRef | GlobalRef, int]


class _ReadTypes:
    def __init__(self, analysis: TypeAnalysis):
        self.analysis = analysis
        self.res = analysis.res

    def baseline(self, binding: LocalRef | GlobalRef) -> int:
        if isinstance(binding, LocalRef):
            return self.analysis.var_types.get(id(binding.var), ANY)
        if is_constant_glyph(self.res, binding.name):
            return NUM
        return self.analysis.summaries.globals.get(binding.name, ANY)

    def target(self, e: ast.Expr | LocalRef) -> Optional[LocalRef | GlobalRef]:
        if isinstance(e, LocalRef):
            return e if not e.var.boxed else None
        if not isinstance(e, ast.Name):
            return None
        binding = self.res.binding(e)
        if isinstance(binding, GlobalRef) or isinstance(binding, LocalRef) and not binding.var.boxed:
            return binding
        return None

    def merge(self, paths: list[_Facts]) -> _Facts:
        assert paths
        keys = set().union(*(p.keys() for p in paths))
        return {key: self.union(p.get(key, self.baseline(key)) for p in paths) for key in keys}

    @staticmethod
    def union(types) -> int:
        result = NONE
        for t in types:
            result |= t
        return result

    def invalidate_globals(self, facts: _Facts) -> _Facts:
        return {key: t for key, t in facts.items() if isinstance(key, LocalRef)}

    def expr(self, e: ast.Expr, facts: _Facts) -> _Facts:
        match e:
            case ast.Name():
                binding = self.target(e)
                if binding is not None:
                    self.analysis.read_types[id(e)] = facts.get(binding, self.baseline(binding))
                elif isinstance(self.res.binding(e), EnvRef) and self.analysis.summaries.fields is None:
                    return self.invalidate_globals(facts)
            case ast.Paren(_, inner):
                return self.expr(inner, facts)
            case ast.BinOp(_, op, left, right):
                facts = self.expr(left, facts)
                if op in ("and", "or"):
                    other = self.expr(right, self.refine(left, facts, op == "and"))
                    return self.merge([facts, other])
                facts = self.expr(right, facts)
                if self.analysis.operator_runs_code(e):
                    return self.invalidate_globals(facts)
            case ast.UnOp(_, _, operand):
                facts = self.expr(operand, facts)
                if self.analysis.operator_runs_code(e):
                    return self.invalidate_globals(facts)
            case ast.Index(_, obj, key):
                facts = self.expr(key, self.expr(obj, facts))
                if self.analysis.summaries.fields is None:
                    return self.invalidate_globals(facts)
            case ast.Call(_, func, args):
                facts = self.expr(func, facts)
                for arg in args:
                    facts = self.expr(arg, facts)
                if self.analysis.summaries.effects is not None:
                    effect = self.analysis.summaries.effects.call(
                        e, self.res, self.analysis.known_globals, self.analysis.is_builtin, self.analysis.summaries)
                    if effect.invalidates_all_bindings:
                        return self.invalidate_globals(facts)
                    return {key: t for key, t in facts.items() if key not in effect.global_writes}
                if not self.analysis.preserves_values(e):
                    return self.invalidate_globals(facts)
            case ast.MethodCall(_, obj, _, args):
                facts = self.expr(obj, facts)
                for arg in args:
                    facts = self.expr(arg, facts)
                return self.invalidate_globals(facts)
            case ast.Table(_, fields):
                for field in fields:
                    if field.key is not None:
                        facts = self.expr(field.key, facts)
                    facts = self.expr(field.value, facts)
            case ast.Nil() | ast.Bool() | ast.Number() | ast.String() | ast.Vararg() | ast.Function():
                pass
            case _:
                raise AssertionError(f"unhandled expression {e!r}")
        return facts

    def refine(self, e: ast.Expr, facts: _Facts, truth: bool) -> _Facts:
        if isinstance(e, ast.Paren):
            return self.refine(e.expr, facts, truth)
        if isinstance(e, ast.UnOp) and e.op == "not":
            return self.refine(e.operand, facts, not truth)
        binding = self.target(e)
        if binding is not None:
            mask = ~FALSY if truth else FALSY
            return {**facts, binding: facts.get(binding, self.baseline(binding)) & mask}
        if not isinstance(e, ast.BinOp):
            return facts
        if e.op in ("and", "or") and self.analysis.preserves_values(e):
            if truth == (e.op == "and"):
                return self.refine(e.right, self.refine(e.left, facts, truth), truth)
            return facts
        if e.op not in ("==", "~=", "!="):
            return facts
        equal = truth == (e.op == "==")
        for value, literal in ((e.left, e.right), (e.right, e.left)):
            if isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.name == "type" \
                    and isinstance(self.res.binding(value.func), GlobalRef) and self.analysis.is_builtin("type") \
                    and len(value.args) == 1 and isinstance(literal, ast.String):
                binding = self.target(value.args[0])
                tags = {b"nil": NIL, b"boolean": BOOL, b"number": NUM, b"string": STR,
                        b"table": TAB, b"function": FUN, b"thread": THREAD}
                tag = tags.get(literal.value)
            elif isinstance(literal, (ast.Nil, ast.Bool, ast.Number, ast.String)) \
                    and self.analysis.preserves_values(e):
                binding = self.target(value)
                tag = self.analysis.type_of(literal) if equal or isinstance(literal, (ast.Nil, ast.Bool)) else None
            else:
                continue
            if binding is not None and tag is not None:
                mask = tag if equal else ~tag
                return {**facts, binding: facts.get(binding, self.baseline(binding)) & mask}
        return facts

    def assign(self, targets, values, facts: _Facts) -> _Facts:
        for target in targets:
            if isinstance(target, ast.Index):
                facts = self.expr(target, facts)
        types = []
        for value in values:
            facts = self.expr(value, facts)
            types.append(self.analysis.type_of(value))
        spread = bool(values) and isinstance(values[-1], (ast.Call, ast.MethodCall, ast.Vararg))
        for i, target in enumerate(targets):
            binding = self.target(target)
            if binding is not None:
                t = types[i] if i < len(types) else ANY if spread else NIL
                facts = {**facts, binding: t}
            elif self.analysis.summaries.may_define("__newindex"):
                facts = self.invalidate_globals(facts)
        return facts

    def block(self, body: ast.Block, facts: _Facts) -> Optional[_Facts]:
        for stmt in body.stmts:
            match stmt:
                case ast.Local(_, _, values):
                    variables = self.res.declarations[id(stmt)]
                    facts = self.assign([LocalRef(v) for v in variables], values, facts)
                case ast.LocalFunction():
                    (var,) = self.res.declarations[id(stmt)]
                    if not var.boxed:
                        facts = {**facts, LocalRef(var): FUN}
                case ast.Assign(_, targets, values):
                    facts = self.assign(targets, values, facts)
                case ast.CompoundAssign(_, target, op, value):
                    facts = self.assign([target], [ast.BinOp(stmt.line, op, target, value)], facts)
                case ast.CallStmt(_, call):
                    facts = self.expr(call, facts)
                case ast.If(_, clauses, orelse):
                    paths = []
                    for cond, branch in clauses:
                        facts = self.expr(cond, facts)
                        result = self.block(branch, self.refine(cond, facts, True))
                        if result is not None:
                            paths.append(result)
                        facts = self.refine(cond, facts, False)
                    result = self.block(orelse, facts) if orelse is not None else facts
                    if result is not None:
                        paths.append(result)
                    if not paths:
                        return None
                    facts = self.merge(paths)
                case ast.Do(_, nested):
                    result = self.block(nested, facts)
                    if result is None:
                        return None
                    facts = result
                case ast.Return(_, values):
                    for value in values:
                        facts = self.expr(value, facts)
                    return None
                case ast.While(_, cond, nested):
                    loop = self.expr(cond, {})
                    self.block(nested, self.refine(cond, loop, True))
                    facts = {}
                case ast.Repeat(_, nested, cond):
                    loop = self.block(nested, {})
                    self.expr(cond, {} if loop is None else loop)
                    facts = {}
                case ast.NumericFor(_, _, start, stop, step, nested):
                    for value in (start, stop, step):
                        if value is not None:
                            facts = self.expr(value, facts)
                    (var,) = self.res.declarations[id(stmt)]
                    self.block(nested, {LocalRef(var): NUM} if not var.boxed else {})
                    facts = {}
                case ast.GenericFor(_, _, values, nested):
                    for value in values:
                        facts = self.expr(value, facts)
                    self.block(nested, {})
                    facts = {}
                case ast.Goto() | ast.Label() | ast.Break():
                    facts = {}
                case _:
                    raise AssertionError(f"unhandled statement {stmt!r}")
        return facts


def _own_calls_and_returns(body: ast.Block) -> tuple[list[ast.Call | ast.MethodCall], list[ast.Return]]:
    """The calls and returns of this function's own body; nested functions have theirs."""
    calls: list[ast.Call | ast.MethodCall] = []
    returns: list[ast.Return] = []

    def walk(node):
        if isinstance(node, ast.Function):
            return
        if isinstance(node, (list, tuple)):
            for x in node:
                walk(x)
            return
        if isinstance(node, (ast.Call, ast.MethodCall)):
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


# builtins that run the cart's own code before they return, through the functions they're given. menuitem
# only keeps its callback for the pause menu, which can't open before _init.
_CALLING_BUILTINS = {"foreach", "coresume", "load", "run", "sort"}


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


class _CantFollow(Exception):
    """Code that could run something the walk can't see: a call through a value or a method, a builtin that calls
    what it's given, or a metamethod."""


# builtins that loop over a table without calling anything of the cart's own (but for __pairs)
_ITERATOR_BUILTINS = {"all", "pairs", "ipairs", "next", "inext"}


class _StartOrder:
    """Follows what runs before the first frame, in order: the cart's top-level code, then _init. Which globals
    are assigned before anything could read them: those never read as nil."""

    def __init__(self, res: Resolution, is_builtin: Callable[[str], bool], summaries: TypeSummaries,
                 known_globals: dict[str, FunctionInfo], bodies: dict[int, ast.Block]):
        self.res = res
        self.is_builtin = is_builtin
        self.summaries = summaries
        self.known_globals = known_globals
        self.bodies = bodies
        # assigned on every way here
        self.done: set[str] = set()
        # possibly read before being assigned
        self.read: set[str] = set()
        # functions being followed, which a recursive call can't be followed into again
        self.active: set[int] = set()
        self.local_effects: dict[int, tuple[set[str], list[FunctionInfo]]] = {}

    def initialized(self, chunk: ast.Block, init: Optional[FunctionInfo]) -> set[str]:
        try:
            self.block(chunk.stmts, definite=True)
            if init is not None:
                self.call(init)
        except _CantFollow:
            # anything could run from here on, and read whatever isn't assigned yet
            pass
        return self.done - self.read

    def builtin(self, f: ast.Expr) -> bool:
        return isinstance(f, ast.Name) and isinstance(self.res.binding(f), GlobalRef) and self.is_builtin(f.name)

    def effects(self, node) -> tuple[set[str], list[FunctionInfo]]:
        """The globals that running node reads itself, and the cart functions it calls directly."""
        reads: set[str] = set()
        callees: list[FunctionInfo] = []
        may = self.summaries.may_define

        def walk(node):
            # a function's body doesn't run where it's defined
            if isinstance(node, ast.Function):
                return
            if isinstance(node, (list, tuple)):
                for x in node:
                    walk(x)
                return
            if isinstance(node, ast.Name) and isinstance(self.res.bindings.get(id(node)), GlobalRef):
                # through the global _ENV any global could be read or written
                if node.name == "_ENV":
                    raise _CantFollow
                reads.add(node.name)
                return
            if isinstance(node, ast.MethodCall):
                raise _CantFollow
            if isinstance(node, ast.Call):
                callee = direct_callee(self.res, node, self.known_globals)
                if callee is not None:
                    callees.append(callee)
                elif not self.builtin(node.func) or node.func.name in _CALLING_BUILTINS:
                    raise _CantFollow
                # they compare with ==, which can call __eq
                elif node.func.name in ("count", "del") and may("__eq"):
                    raise _CantFollow
            if isinstance(node, ast.GenericFor):
                first = node.exprs[0]
                iterator = first.func if isinstance(first, ast.Call) else first
                if not (self.builtin(iterator) and iterator.name in _ITERATOR_BUILTINS) or may("__pairs"):
                    raise _CantFollow
            # only an __index function runs code on a read, and those leave every field unknown
            if isinstance(node, ast.Index) and self.summaries.fields is None:
                raise _CantFollow
            if isinstance(node, (ast.Assign, ast.CompoundAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else (node.target,)
                if any(isinstance(t, ast.Index) for t in targets) and may("__newindex"):
                    raise _CantFollow
            if isinstance(node, (ast.BinOp, ast.CompoundAssign)) and may(*OPERATOR_METAMETHODS.get(node.op, ())):
                raise _CantFollow
            if isinstance(node, ast.UnOp) and may(*UNARY_METAMETHODS.get(node.op, ())):
                raise _CantFollow
            if isinstance(node, ast.Assign):
                # assigning a global doesn't read it
                walk([t for t in node.targets if not self.global_target(t)])
                walk(node.values)
                return
            if hasattr(node, "__dataclass_fields__"):
                for f in node.__dataclass_fields__:
                    walk(getattr(node, f))

        walk(node)
        return reads, callees

    def global_target(self, t: ast.Expr) -> bool:
        return isinstance(t, ast.Name) and isinstance(self.res.binding(t), GlobalRef)

    def reads_of(self, callee: FunctionInfo) -> set[str]:
        """Every global a call to callee could read, through whatever it calls in turn."""
        reads: set[str] = set()
        pending = [callee]
        seen = {id(callee)}
        while pending:
            info = pending.pop()
            if id(info) not in self.local_effects:
                self.local_effects[id(info)] = self.effects(self.bodies[id(info)].stmts)
            own, callees = self.local_effects[id(info)]
            reads |= own
            for c in callees:
                if id(c) not in seen:
                    seen.add(id(c))
                    pending.append(c)
        return reads

    def maybe(self, node):
        """node runs, or might: whatever it reads before it's assigned can be nil there."""
        reads, callees = self.effects(node)
        for c in callees:
            reads |= self.reads_of(c)
        self.read |= reads - self.done

    def call(self, callee: FunctionInfo):
        """A call that runs for sure: its body's straight-line statements assign for sure too."""
        if id(callee) in self.active:
            self.maybe(self.bodies[id(callee)].stmts)
            return
        self.active.add(id(callee))
        self.block(self.bodies[id(callee)].stmts, definite=True)
        self.active.discard(id(callee))

    def block(self, stmts, definite: bool):
        for stmt in stmts:
            if isinstance(stmt, (ast.Return, ast.Break, ast.Goto)):
                self.maybe(stmt)
                return
            if not definite:
                self.maybe(stmt)
                continue
            match stmt:
                case ast.Assign(_, targets, values):
                    self.maybe([[t for t in targets if not self.global_target(t)], values])
                    self.done |= {t.name for t in targets if self.global_target(t)}
                case ast.CallStmt(_, ast.Call(_, _, args) as call) if direct_callee(self.res, call, self.known_globals):
                    self.maybe(args)
                    self.call(direct_callee(self.res, call, self.known_globals))
                case ast.Do(_, body):
                    self.block(body.stmts, definite=True)
                case _:
                    # branches and loops may not run, or not all the way
                    self.maybe(stmt)
            # past a return or jump that may be taken, what follows may not run
            if _jumps(stmt):
                definite = False


def _jumps(node) -> bool:
    """Whether node holds a return, break or goto of its own function's."""
    if isinstance(node, ast.Function):
        return False
    if isinstance(node, (ast.Return, ast.Break, ast.Goto)):
        return True
    if isinstance(node, (list, tuple)):
        return any(_jumps(x) for x in node)
    if hasattr(node, "__dataclass_fields__"):
        return any(_jumps(getattr(node, f)) for f in node.__dataclass_fields__)
    return False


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
                    chunk: Optional[ast.Block] = None, uses_env: bool = False,
                    init: Optional[FunctionInfo] = None) -> TypeSummaries:
    """Each directly called function's result type and, for those only ever called directly, its parameters'
    types: what its calls pass. A fixed point over the whole cart, since what a function gets decides what it
    passes on and returns; everything starts as nothing seen and only grows."""
    direct_only = {id(info) for name, info in known_globals.items() if name not in escaping}
    infos = {id(info): info for info in known_globals.values()}
    # the cart's own globals: everything assigned that isn't one of its functions. Through the global _ENV any
    # name can be written with anything, so then none is tracked.
    assigned = [_own_global_assignments(res, body) for _, body in functions]
    tracked = set() if uses_env else {name for found in assigned for name, _ in found} - set(known_globals)
    bodies = {id(info): body for info, body in functions}
    # through the global _ENV the cart could replace _init itself
    if uses_env:
        init = None
    current = TypeSummaries(
        params={fid: [NONE] * len(infos[fid].params) for fid in direct_only},
        results={fid: NONE for fid in infos},
        globals={name: NONE for name in tracked})
    for_vars = lambda stmt: res.declarations[id(stmt)]
    parts = [(info, body, *_own_calls_and_returns(body), found, *_own_field_writes(res, body, is_builtin))
             for (info, body), found in zip(functions, assigned)]
    call_counts = {id(call): result_count(call) for _, _, calls, *_ in parts for call in calls}
    # through the global _ENV a missing field can come from any global, which aren't tracked as fields
    if uses_env:
        current.fields = None
    while True:
        current.call_counts = call_counts
        params = {fid: list(types) for fid, types in current.params.items()}
        results = dict(current.results)
        globals_ = dict(current.globals)
        # until it's first assigned, a global reads as nil. What can run cart code depends on what the summaries
        # know so far, so this only shrinks as they grow.
        start = _StartOrder(res, is_builtin, current, known_globals, bodies).initialized(chunk, init) \
            if chunk is not None else set()
        for name in globals_:
            if name not in start:
                globals_[name] |= NIL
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
        fields=current.fields, any_field=current.any_field, metamethods=current.metamethods, call_counts=call_counts)
