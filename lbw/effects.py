from dataclasses import dataclass, replace
from typing import Callable

from . import ast
from .resolve import EnvRef, FunctionInfo, GlobalRef, LocalRef, Resolution, UpvalueRef, Var
from .summaries import direct_callee
from .types import TypeAnalysis, TypeSummaries


@dataclass(frozen=True)
class Parameter:
    index: int


@dataclass(frozen=True)
class GlobalTable:
    binding: GlobalRef


@dataclass(frozen=True)
class CapturedTable:
    var: Var


@dataclass(frozen=True)
class FreshTable:
    site: int


@dataclass(frozen=True)
class UnknownTable:
    pass


TableOrigin = Parameter | GlobalTable | CapturedTable | FreshTable | UnknownTable
Origins = frozenset[TableOrigin]
UNKNOWN_TABLE = UnknownTable()


@dataclass(frozen=True)
class Effects:
    global_reads: frozenset[GlobalRef] = frozenset()
    global_writes: frozenset[GlobalRef] = frozenset()
    captured_reads: frozenset[Var] = frozenset()
    captured_writes: frozenset[Var] = frozenset()
    table_reads: Origins = frozenset()
    table_writes: Origins = frozenset()
    callbacks: bool = False
    suspends: bool = False
    unknown: bool = False
    external: bool = False
    allocates: bool = False
    may_error: bool = False

    @property
    def invalidates_all_bindings(self) -> bool:
        return self.callbacks or self.suspends or self.unknown

    @property
    def preserves_values(self) -> bool:
        return not (self.invalidates_all_bindings or self.global_writes or self.captured_writes
                    or any(not isinstance(origin, FreshTable) for origin in self.table_writes))

    def join(self, other: "Effects") -> "Effects":
        return Effects(
            global_reads=self.global_reads | other.global_reads, global_writes=self.global_writes | other.global_writes,
            captured_reads=self.captured_reads | other.captured_reads,
            captured_writes=self.captured_writes | other.captured_writes,
            table_reads=self.table_reads | other.table_reads, table_writes=self.table_writes | other.table_writes,
            callbacks=self.callbacks or other.callbacks, suspends=self.suspends or other.suspends,
            unknown=self.unknown or other.unknown, external=self.external or other.external,
            allocates=self.allocates or other.allocates, may_error=self.may_error or other.may_error)


VALUE_BUILTINS = frozenset({
    "flr", "ceil", "abs", "sgn", "min", "max", "mid", "sqrt", "sin", "cos", "atan2",
    "band", "bor", "bxor", "bnot", "shl", "shr", "lshr", "rotl", "rotr",
    "tonum", "type", "assert", "rawequal", "select", "__internal_debug_assert_eq",
})
READ_BUILTINS = frozenset({"count", "next", "rawget", "rawlen", "getmetatable", "unpack", "inext"})
ALLOCATING_BUILTINS = frozenset({"tostring", "tostr", "sub", "chr", "ord", "split", "pack", "cocreate",
                                "all", "pairs", "ipairs"})
EXTERNAL_BUILTINS = frozenset({
    "printh", "srand", "rnd", "costatus", "__internal_debug_tables_used", "__internal_debug_str_used",
    "btn", "btnp", "camera", "cartdata", "circ", "circfill", "clip", "cls", "color", "cstore", "cursor",
    "dget", "dset", "fget", "fillp", "fset", "line", "ls", "map", "memcpy", "memset", "mget", "mset",
    "music", "oval", "ovalfill", "pal", "palt", "peek", "peek2", "peek4", "pget", "poke", "poke2",
    "poke4", "print", "pset", "rect", "rectfill", "reload", "rrect", "rrectfill", "sfx", "sget",
    "spr", "sset", "sspr", "stat", "tline", "t", "time",
})


def builtin_effects(name: str, summaries: TypeSummaries) -> Effects:
    if name in VALUE_BUILTINS:
        return Effects(may_error=True)
    if name in READ_BUILTINS:
        # count compares with ==, which can call __eq
        return Effects(table_reads=frozenset({Parameter(0)}), may_error=True,
                       callbacks=name == "inext" and summaries.fields is None
                       or name == "count" and summaries.may_define("__eq"))
    if name in ALLOCATING_BUILTINS:
        return Effects(table_reads=frozenset({Parameter(0)}), allocates=True, may_error=True)
    if name in EXTERNAL_BUILTINS:
        return Effects(external=True, may_error=True,
                       table_reads=frozenset({Parameter(0)}) if name == "rnd" else frozenset())
    if name in ("add", "del", "deli", "rawset", "setmetatable"):
        return Effects(table_reads=frozenset({Parameter(0)}), table_writes=frozenset({Parameter(0)}),
                       callbacks=name == "del" and summaries.may_define("__eq"), may_error=True)
    if name == "yield":
        return Effects(suspends=True, may_error=True)
    if name in ("foreach", "coresume", "menuitem", "load", "run", "flip", "extcmd"):
        return Effects(callbacks=True, suspends=name in ("coresume", "flip"), external=True, may_error=True)
    return Effects(unknown=True, may_error=True)


@dataclass(frozen=True)
class EffectSummaries:
    functions: dict[int, Effects]

    def call(self, e: ast.Call, res: Resolution, known_globals: dict[str, FunctionInfo],
             is_builtin: Callable[[str], bool], summaries: TypeSummaries) -> Effects:
        callee = direct_callee(res, e, known_globals)
        if callee is not None:
            return self.functions[id(callee)]
        if isinstance(e.func, ast.Name) and isinstance(res.binding(e.func), GlobalRef) and is_builtin(e.func.name):
            return builtin_effects(e.func.name, summaries)
        return Effects(unknown=True, may_error=True)


class _FunctionEffects:
    def __init__(self, info: FunctionInfo, body: ast.Block, analysis: TypeAnalysis):
        self.info = info
        self.analysis = analysis
        self.res = analysis.res
        self.aliases: dict[Var, Origins] = {var: frozenset({Parameter(i)}) for i, var in enumerate(info.params)}
        sources: list[tuple[Var, ast.Expr | None]] = []

        def collect(node):
            if isinstance(node, ast.Function):
                return
            if isinstance(node, (list, tuple)):
                for item in node:
                    collect(item)
                return
            if isinstance(node, ast.Local):
                for i, var in enumerate(self.res.declarations[id(node)]):
                    value = node.values[i] if i < len(node.values) else None
                    sources.append((var, value))
            if isinstance(node, ast.LocalFunction):
                (var,) = self.res.declarations[id(node)]
                sources.append((var, node.func))
            if isinstance(node, ast.Assign):
                for i, target in enumerate(node.targets):
                    if isinstance(target, ast.Name):
                        binding = self.res.binding(target)
                        if isinstance(binding, LocalRef):
                            sources.append((binding.var, node.values[i] if i < len(node.values) else None))
            if isinstance(node, ast.CompoundAssign) and isinstance(node.target, ast.Name):
                binding = self.res.binding(node.target)
                if isinstance(binding, LocalRef):
                    sources.append((binding.var, None))
            if isinstance(node, ast.GenericFor):
                sources.extend((var, None) for var in self.res.declarations[id(node)])
            if isinstance(node, ast.NumericFor):
                sources.extend((var, ast.Number(node.line, 0)) for var in self.res.declarations[id(node)])
            if hasattr(node, "__dataclass_fields__"):
                for field in node.__dataclass_fields__:
                    collect(getattr(node, field))

        collect(body.stmts)
        for var, _ in sources:
            self.aliases.setdefault(var, frozenset())
        while True:
            aliases = dict(self.aliases)
            for var, value in sources:
                aliases[var] |= self.origins(value) if value is not None else frozenset({UNKNOWN_TABLE})
            if aliases == self.aliases:
                break
            self.aliases = aliases
        self.calls: dict[int, ast.Call] = {}
        self.local = self.node(body)

    def origins(self, e: ast.Expr) -> Origins:
        if isinstance(e, ast.Paren):
            return self.origins(e.expr)
        if isinstance(e, ast.Table):
            return frozenset({FreshTable(id(e))})
        if isinstance(e, (ast.Nil, ast.Bool, ast.Number, ast.String, ast.Function)):
            return frozenset()
        if isinstance(e, ast.Name):
            binding = self.res.binding(e)
            if isinstance(binding, GlobalRef):
                return frozenset({GlobalTable(binding)})
            if isinstance(binding, UpvalueRef):
                return frozenset({CapturedTable(binding.var)})
            if isinstance(binding, LocalRef):
                return self.aliases[binding.var]
            assert isinstance(binding, EnvRef)
            return frozenset({UNKNOWN_TABLE})
        if isinstance(e, ast.Index):
            return frozenset(UNKNOWN_TABLE if isinstance(origin, FreshTable) else origin
                             for origin in self.origins(e.obj))
        if isinstance(e, (ast.Call, ast.MethodCall, ast.Vararg, ast.BinOp, ast.UnOp)):
            return frozenset({UNKNOWN_TABLE})
        raise AssertionError(f"unhandled origin {e!r}")

    def instantiate(self, effects: Effects, args: tuple[ast.Expr, ...]) -> Effects:
        spread = bool(args) and isinstance(args[-1], (ast.Call, ast.MethodCall, ast.Vararg))
        fixed = len(args) - 1 if spread else len(args)

        def roots(origins: Origins) -> Origins:
            result: set[TableOrigin] = set()
            for origin in origins:
                if not isinstance(origin, Parameter):
                    result.add(origin)
                elif origin.index < fixed:
                    result.update(self.origins(args[origin.index]))
                elif spread:
                    result.add(UNKNOWN_TABLE)
            return frozenset(result)

        return replace(effects, table_reads=roots(effects.table_reads), table_writes=roots(effects.table_writes))

    def assignment(self, target: ast.Expr) -> Effects:
        if isinstance(target, ast.Name):
            binding = self.res.binding(target)
            if isinstance(binding, GlobalRef):
                return Effects(global_writes=frozenset({binding}))
            if isinstance(binding, UpvalueRef):
                return Effects(captured_writes=frozenset({binding.var}))
            if isinstance(binding, LocalRef):
                return Effects(captured_writes=frozenset({binding.var})) if binding.var.boxed else Effects()
            return Effects(table_writes=frozenset({UNKNOWN_TABLE}),
                           callbacks=self.analysis.summaries.may_define("__newindex"), may_error=True)
        assert isinstance(target, ast.Index)
        return self.node(target.obj).join(self.node(target.key)).join(
            Effects(table_writes=self.origins(target.obj),
                    callbacks=self.analysis.summaries.may_define("__newindex"), may_error=True))

    def node(self, node) -> Effects:
        if isinstance(node, (list, tuple)):
            result = Effects()
            for item in node:
                result = result.join(self.node(item))
            return result
        if isinstance(node, ast.Function):
            return Effects(allocates=True, may_error=True)
        if isinstance(node, ast.Name):
            binding = self.res.binding(node)
            if isinstance(binding, GlobalRef):
                return Effects(global_reads=frozenset({binding}))
            if isinstance(binding, UpvalueRef):
                return Effects(captured_reads=frozenset({binding.var}))
            if isinstance(binding, EnvRef):
                return Effects(table_reads=frozenset({UNKNOWN_TABLE}),
                               callbacks=self.analysis.summaries.fields is None, may_error=True)
            return Effects()
        if isinstance(node, (ast.Assign, ast.CompoundAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else (node.target,)
            result = Effects()
            for target in targets:
                result = result.join(self.assignment(target))
            if isinstance(node, ast.CompoundAssign):
                value = ast.BinOp(node.line, node.op, node.target, node.value)
                return result.join(self.node(value))
            return result.join(self.node(node.values))
        if isinstance(node, ast.Call):
            callee = direct_callee(self.res, node, self.analysis.known_globals)
            if callee is not None:
                self.calls[id(node)] = node
                own = Effects()
            elif isinstance(node.func, ast.Name) and isinstance(self.res.binding(node.func), GlobalRef) \
                    and self.analysis.is_builtin(node.func.name):
                own = builtin_effects(node.func.name, self.analysis.summaries)
            else:
                own = Effects(unknown=True, may_error=True)
            return self.node(node.func).join(self.node(node.args)).join(
                self.instantiate(own, node.args)).join(Effects(may_error=True))
        if isinstance(node, ast.MethodCall):
            return self.node(node.obj).join(self.node(node.args)).join(
                Effects(unknown=True, callbacks=True, may_error=True))
        if isinstance(node, ast.Index):
            return self.node(node.obj).join(self.node(node.key)).join(
                Effects(table_reads=self.origins(node.obj), callbacks=self.analysis.summaries.fields is None,
                        may_error=True))
        if isinstance(node, (ast.BinOp, ast.UnOp)):
            children = (node.left, node.right) if isinstance(node, ast.BinOp) else (node.operand,)
            return self.node(children).join(Effects(
                callbacks=self.analysis.operator_runs_code(node), may_error=True,
                external=isinstance(node, ast.UnOp) and node.op in ("@", "%", "$")))
        if isinstance(node, ast.GenericFor):
            iterator = node.exprs[0]
            func = iterator.func if isinstance(iterator, ast.Call) else iterator
            raw_iterator = isinstance(func, ast.Name) and isinstance(self.res.binding(func), GlobalRef) \
                and self.analysis.is_builtin(func.name) and func.name in ("all", "pairs", "ipairs", "next", "inext")
            return self.node(node.exprs).join(self.node(node.body)).join(
                Effects(unknown=not raw_iterator,
                        callbacks=raw_iterator and func.name in ("ipairs", "inext") and self.analysis.summaries.fields is None,
                        may_error=True))
        containers = (ast.Block, ast.TableField, ast.Table, ast.Paren, ast.Local, ast.LocalFunction, ast.CallStmt,
                      ast.Do, ast.While, ast.Repeat, ast.If, ast.NumericFor, ast.Return)
        if isinstance(node, containers):
            result = Effects(allocates=isinstance(node, ast.Table),
                             may_error=isinstance(node, (ast.Table, ast.NumericFor)))
            for field in node.__dataclass_fields__:
                result = result.join(self.node(getattr(node, field)))
            return result
        if isinstance(node, (ast.Nil, ast.Bool, ast.Number, ast.String, ast.Vararg, ast.Break, ast.Goto, ast.Label,
                             str, bytes, int, type(None))):
            return Effects()
        raise AssertionError(f"unhandled effects {node!r}")


def infer_effects(res: Resolution, functions: list[tuple[FunctionInfo, ast.Block]],
                  known_globals: dict[str, FunctionInfo], is_builtin: Callable[[str], bool],
                  types: TypeSummaries) -> EffectSummaries:
    types = replace(types, effects=None)
    scans = []
    for info, body in functions:
        analysis = TypeAnalysis(res, is_builtin, types, known_globals).analyze(
            body, lambda stmt: res.declarations[id(stmt)], info.params, types.params.get(id(info)))
        scans.append(_FunctionEffects(info, body, analysis))
    current = EffectSummaries({id(info): Effects() for info, _ in functions})
    while True:
        found = {}
        for scan in scans:
            effect = scan.local
            for call in scan.calls.values():
                callee = direct_callee(res, call, known_globals)
                assert callee is not None
                effect = effect.join(scan.instantiate(current.functions[id(callee)], call.args))
            found[id(scan.info)] = effect
        if found == current.functions:
            return current
        current = EffectSummaries(found)
