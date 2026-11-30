from dataclasses import dataclass, field
from typing import Callable, Optional

from . import ast
from .resolve import GlobalRef, LocalRef, Resolution
from .summaries import direct_callee


@dataclass(frozen=True)
class Parameter:
    index: int


@dataclass(frozen=True)
class Allocation:
    site: int
    path: tuple[int, ...] = ()


@dataclass(frozen=True)
class External:
    pass


@dataclass(frozen=True)
class Variadic:
    pass


@dataclass(frozen=True)
class Projection:
    owner: "Origin"
    key: Optional[bytes | int]


Origin = Parameter | Allocation | External | Projection | Variadic
Origins = frozenset[Origin]
EXTERNAL = External()
VARIADIC = Variadic()
EMPTY: Origins = frozenset()
FOREIGN: Origins = frozenset({EXTERNAL})


@dataclass(frozen=True)
class Object:
    expression: int
    region: tuple[int, ...]
    fields: int


@dataclass
class FunctionStorage:
    objects: dict[Allocation, Object] = field(default_factory=dict)
    contents: dict[Origin, dict[Optional[bytes | int], Origins]] = field(default_factory=dict)
    results: Origins = EMPTY
    retained: Origins = FOREIGN
    local: dict[int, int] = field(default_factory=dict)
    returned: frozenset[int] = frozenset()
    result_fields: int = 0
    disabled: bool = False

    def reach(self, roots: Origins) -> Origins:
        seen = set(roots)
        pending = list(roots)
        while pending:
            for values in self.contents.get(pending.pop(), {}).values():
                for value in values - seen:
                    seen.add(value)
                    pending.append(value)
        return frozenset(seen)


SAFE_BUILTINS = frozenset({
    "print", "printh", "tostr", "tonum", "type", "rawequal", "rawlen",
    "flr", "ceil", "abs", "sgn", "min", "max", "mid", "sqrt", "sin", "cos", "atan2",
    "band", "bor", "bxor", "bnot", "shl", "shr", "lshr", "rotl", "rotr",
})


def key_of(e: ast.Expr) -> Optional[bytes | int]:
    if isinstance(e, ast.String):
        return e.value
    if isinstance(e, ast.Number):
        return e.bits
    return None


class StorageAnalysis:
    def __init__(self, res: Resolution, functions, known_globals, is_builtin: Callable[[str], bool], resumable):
        self.res = res
        self.bodies = {id(info): (info, body) for info, body in functions}
        self.known_globals = known_globals
        self.is_builtin = is_builtin
        self.resumable = resumable
        self.summaries: dict[int, FunctionStorage] = {}
        self.active: list[int] = []
        self.recursive: set[int] = set()

    def function(self, info) -> FunctionStorage:
        ident = id(info)
        if ident in self.active:
            self.recursive.update(self.active[self.active.index(ident):])
            retained = frozenset(Parameter(i) for i in range(len(info.params)))
            if info.node is not None and info.node.is_vararg:
                retained |= frozenset({VARIADIC})
            return FunctionStorage(results=FOREIGN, retained=retained)
        if ident in self.summaries:
            return self.summaries[ident]
        self.active.append(ident)
        result = _Function(self, info).analyze(self.bodies[ident][1])
        self.active.pop()
        if ident in self.recursive:
            result.disabled = True
            result.local.clear()
            result.result_fields = 0
        self.summaries[ident] = result
        return result


class _Function:
    def __init__(self, analysis: StorageAnalysis, info):
        self.analysis = analysis
        self.res = analysis.res
        self.info = info
        self.result = FunctionStorage(disabled=id(info) in analysis.resumable)
        self.env = {id(var): frozenset({Parameter(i)}) for i, var in enumerate(info.params)}
        self.regions = {id(var): () for var in info.params}
        self.region: tuple[int, ...] = ()
        self.repeated_condition = False
        self.tail_sites: set[int] = set()

    def analyze(self, body: ast.Block) -> FunctionStorage:
        previous = None
        while previous != (self.env, self.result.contents, self.result.results, self.result.retained):
            previous = (dict(self.env), {k: dict(v) for k, v in self.result.contents.items()},
                        self.result.results, self.result.retained)
            self.block(body)
        cyclic = set()
        for origin in self.result.objects:
            children = frozenset(v for values in self.result.contents.get(origin, {}).values() for v in values)
            if origin in self.result.reach(children):
                cyclic.add(origin)
        self.result.retained |= self.result.reach(frozenset(cyclic))
        retained = self.result.reach(self.result.retained)
        self.result.retained = retained
        outward = self.result.reach(self.result.results | frozenset(Parameter(i) for i in range(len(self.info.params))) | frozenset({VARIADIC}))
        for origin, obj in self.result.objects.items():
            if origin not in retained and origin not in outward and obj.fields and not self.result.disabled:
                self.result.local[obj.expression] = max(self.result.local.get(obj.expression, 0), obj.fields)
        fresh = [o for o in self.result.results if isinstance(o, Allocation)]
        sites = {self.result.objects[o].expression for o in fresh}
        one_result_storage = len(sites) == 1 or sites <= self.tail_sites
        if fresh and one_result_storage and not self.result.disabled and all(
                o not in retained and not self.result.objects[o].region and self.result.objects[o].fields
                for o in fresh):
            self.result.result_fields = max(self.result.objects[o].fields for o in fresh)
            self.result.returned = frozenset(self.result.objects[o].expression for o in fresh)
        return self.result

    def read(self, owners: Origins, key) -> Origins:
        values = EMPTY
        for owner in owners:
            fields = self.result.contents.get(owner, {})
            if key is None:
                values |= frozenset(v for items in fields.values() for v in items)
            else:
                values |= fields.get(key, EMPTY) | fields.get(None, EMPTY)
            if not isinstance(owner, Allocation):
                depth, parent = 0, owner
                while isinstance(parent, Projection):
                    depth += 1
                    parent = parent.owner
                if depth >= 3:
                    # Widening a recursive field path must not hide aliases into the source object.
                    self.result.retained |= frozenset({parent})
                projected = FOREIGN if owner == EXTERNAL or depth >= 3 else frozenset({Projection(owner, key)})
                values |= projected
                if owner != EXTERNAL:
                    contents = self.result.contents.setdefault(owner, {})
                    contents[key] = contents.get(key, EMPTY) | projected
        return values

    def write(self, owners: Origins, key, values: Origins):
        for owner in owners:
            fields = self.result.contents.setdefault(owner, {})
            fields[key] = fields.get(key, EMPTY) | values
            if owner == EXTERNAL:
                self.result.retained |= values
            parent_region = self.result.objects[owner].region if isinstance(owner, Allocation) else ()
            for value in values:
                if isinstance(value, Allocation):
                    region = self.result.objects[value].region
                    if region and parent_region[:len(region)] != region:
                        self.result.retained |= frozenset({value})

    def bind(self, var, values: Origins):
        ident = id(var)
        self.env[ident] = self.env.get(ident, EMPTY) | values
        for value in values:
            if isinstance(value, Allocation):
                region = self.result.objects[value].region
                if region and self.regions.get(ident, ())[:len(region)] != region:
                    self.result.retained |= frozenset({value})
        if var.captured:
            self.result.retained |= values

    def expr(self, e: ast.Expr) -> Origins:
        match e:
            case ast.Name():
                binding = self.res.binding(e)
                return self.env.get(id(binding.var), FOREIGN) if isinstance(binding, LocalRef) else FOREIGN
            case ast.Paren(_, inner):
                return self.expr(inner)
            case ast.Table(_, fields):
                origin = Allocation(id(e))
                keys = [f.key.value for f in fields if isinstance(f.key, ast.String)]
                count = len(keys) if keys and len(keys) == len(fields) and len(set(keys)) == len(keys) and len(keys) <= 192 else 0
                self.result.objects[origin] = Object(id(e), self.region, count)
                if self.repeated_condition:
                    self.result.retained |= frozenset({origin})
                for i, item in enumerate(fields):
                    key = key_of(item.key) if item.key is not None else (i + 1) << 16
                    if item.key is None and i == len(fields) - 1 and isinstance(item.value, (ast.Call, ast.MethodCall, ast.Vararg)):
                        key = None
                    if item.key is not None:
                        self.write(frozenset({origin}), None, self.expr(item.key))
                    self.write(frozenset({origin}), key, self.expr(item.value))
                return frozenset({origin})
            case ast.Index(_, obj, key):
                owners = self.expr(obj)
                self.expr(key)
                return self.read(owners, key_of(key))
            case ast.Function():
                for var in self.res.function(e).upvalues:
                    self.result.retained |= self.env.get(id(var), FOREIGN)
                return FOREIGN
            case ast.Call():
                return self.call(e)
            case ast.MethodCall(_, obj, _, args):
                self.result.retained |= self.expr(obj)
                for arg in args:
                    self.result.retained |= self.expr(arg)
                return FOREIGN
            case ast.BinOp(_, op, left, right):
                values = self.expr(left) | self.expr(right)
                if op in ("and", "or"):
                    return values
                self.result.retained |= values
                return EMPTY
            case ast.UnOp(_, _, operand):
                self.expr(operand)
                return EMPTY
            case ast.Vararg():
                return frozenset({VARIADIC})
        return EMPTY

    def call(self, e: ast.Call) -> Origins:
        args = [self.expr(arg) for arg in e.args]

        def argument(index):
            if index < len(args):
                return args[index]
            return args[-1] | FOREIGN if args and isinstance(e.args[-1], (ast.Call, ast.MethodCall, ast.Vararg)) else EMPTY

        callee = direct_callee(self.res, e, self.analysis.known_globals)
        if callee is not None:
            summary = self.analysis.function(callee)
            visible = summary.reach(summary.results | frozenset(Parameter(i) for i in range(len(callee.params))))
            imported = {}
            for origin in visible:
                if isinstance(origin, Allocation):
                    new = Allocation(origin.site, (id(e),) + origin.path)
                    imported[origin] = new
                    obj = summary.objects[origin]
                    self.result.objects[new] = Object(id(e), self.region, obj.fields)

            def substitute(origin):
                if isinstance(origin, Parameter):
                    return argument(origin.index)
                if isinstance(origin, Variadic):
                    tail = frozenset(v for values in args[len(callee.params):] for v in values)
                    if args and isinstance(e.args[-1], (ast.Call, ast.MethodCall, ast.Vararg)):
                        tail |= args[-1]
                    return tail
                if isinstance(origin, Allocation):
                    return frozenset({imported[origin]}) if origin in imported else FOREIGN
                if isinstance(origin, Projection):
                    return self.read(substitute(origin.owner), origin.key)
                return FOREIGN

            for owner in visible:
                for key, values in summary.contents.get(owner, {}).items():
                    self.write(substitute(owner), key, frozenset(v for value in values for v in substitute(value)))
            for origin in summary.retained:
                self.result.retained |= substitute(origin)
            result = frozenset(v for origin in summary.results for v in substitute(origin))
            if self.repeated_condition:
                self.result.retained |= result
            return result
        if isinstance(e.func, ast.Name) and isinstance(self.res.binding(e.func), GlobalRef):
            name = e.func.name
            if self.analysis.is_builtin(name) or name.startswith("__internal_debug_assert"):
                if name in SAFE_BUILTINS:
                    return EMPTY
                if name == "rawget":
                    return self.read(args[0], key_of(e.args[1])) if len(args) > 1 else EMPTY
                if name in ("add", "rawset"):
                    if len(args) > 1:
                        value = argument(1 if name == "add" else 2)
                        key = None if name == "add" else key_of(e.args[1])
                        self.write(args[0], key, value)
                        return value if name == "add" else args[0]
                    return EMPTY
                if name == "rnd":
                    return self.read(args[0], None) if args else EMPTY
                if name == "setmetatable":
                    for arg in args:
                        self.result.retained |= arg
                    return args[0] if args else EMPTY
        self.expr(e.func)
        for arg in args:
            self.result.retained |= arg
        return FOREIGN

    def target(self, target, values):
        if isinstance(target, ast.Name):
            binding = self.res.binding(target)
            if isinstance(binding, LocalRef):
                self.bind(binding.var, values)
            else:
                self.result.retained |= values
        else:
            owners = self.expr(target.obj)
            keys = self.expr(target.key)
            self.write(owners, key_of(target.key), values)
            self.write(owners, None, keys)

    def block(self, body: ast.Block):
        for stmt in body.stmts:
            match stmt:
                case ast.Local(_, _, values):
                    origins = [self.expr(value) for value in values]
                    for i, var in enumerate(self.res.declarations[id(stmt)]):
                        self.regions[id(var)] = self.region
                        self.bind(var, origins[i] if i < len(origins) else origins[-1] | FOREIGN if values and isinstance(values[-1], (ast.Call, ast.MethodCall, ast.Vararg)) else EMPTY)
                case ast.LocalFunction(_, _, func):
                    self.expr(func)
                case ast.Assign(_, targets, values):
                    origins = [self.expr(value) for value in values]
                    for i, target in enumerate(targets):
                        self.target(target, origins[i] if i < len(origins) else origins[-1] | FOREIGN if values and isinstance(values[-1], (ast.Call, ast.MethodCall, ast.Vararg)) else EMPTY)
                case ast.CompoundAssign(_, target, _, value):
                    self.expr(target)
                    self.result.retained |= self.expr(value)
                case ast.Return(_, values):
                    for value in values:
                        tail = value
                        while isinstance(tail, ast.Paren):
                            tail = tail.expr
                        if len(values) == 1:
                            self.tail_sites.add(id(tail))
                        self.result.results |= self.expr(value)
                case ast.CallStmt(_, call):
                    self.expr(call)
                case ast.Do(_, nested):
                    self.block(nested)
                case ast.If(_, clauses, other):
                    for cond, nested in clauses:
                        self.expr(cond)
                        self.block(nested)
                    if other is not None:
                        self.block(other)
                case ast.While(_, cond, nested):
                    self.repeated_condition = True
                    self.expr(cond)
                    self.repeated_condition = False
                    region = self.region
                    self.region += (id(stmt),)
                    self.block(nested)
                    self.region = region
                case ast.Repeat(_, nested, cond):
                    region = self.region
                    self.region += (id(stmt),)
                    self.block(nested)
                    self.expr(cond)
                    self.region = region
                case ast.NumericFor(_, _, start, stop, step, nested):
                    self.expr(start)
                    self.expr(stop)
                    if step is not None:
                        self.expr(step)
                    region = self.region
                    self.region += (id(stmt),)
                    self.block(nested)
                    self.region = region
                case ast.GenericFor(_, _, exprs, nested):
                    values = FOREIGN
                    if len(exprs) == 1 and isinstance(exprs[0], ast.Call) and isinstance(exprs[0].func, ast.Name) and isinstance(self.res.binding(exprs[0].func), GlobalRef) and exprs[0].func.name in ("all", "pairs", "ipairs") and self.analysis.is_builtin(exprs[0].func.name):
                        args = [self.expr(arg) for arg in exprs[0].args]
                        values = self.read(args[0], None) if args else EMPTY
                    else:
                        for expr in exprs:
                            self.expr(expr)
                    region = self.region
                    self.region += (id(stmt),)
                    for var in self.res.declarations[id(stmt)]:
                        self.regions[id(var)] = self.region
                        self.bind(var, values)
                    self.block(nested)
                    self.region = region
                case ast.Goto():
                    self.result.disabled = True
