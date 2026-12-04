"""C code generation.

The cart as a whole: its constants, globals, constructor layouts, native entries and entry points. Each
function's body comes from its lowered IR (lbw/backend.py): every function gets a fixed array of owned value
slots `r[]`, zeroed (nil) on entry; values are borrowed where they are read unless something could free them
first, and slots are released once nothing reads them again, with the epilogue releasing whatever is still
held, so every exit path is leak-free by construction.

Parameters that are never assigned are read straight from `args` (borrowed, never released), and numeric for
loops count with raw fixed-point integers.
"""
from dataclasses import dataclass, replace
from enum import Enum
from fractions import Fraction
from pathlib import Path
from typing import Optional

from . import ast, ir
from .allocation import plan_allocations
from .fix32 import decimal_bits
from .builtin_facts import BUILTINS, NUMERIC, Builtin, rnd_picks
from .c import KindChecks, closure_signature
from .api import Identifier, Invocation, Number, ParseError, flags, identifier, natural, read_macro
from .summaries import direct_callee, result_counts, fixed_builtin_results
from .lattice import ANY, BOOL, NIL, NONE, NUM, SCALAR, STR, TAB, Body, FunctionRecord, TypeSummaries, only
from .types import FunctionAnalyses, argument_types, escaping_functions, grown_keys, own_calls
from .fields import forward_fields
from .controlflow import executable
from .refinement import Refinement
from .table_writes import TableWrites
from .effects import borrowed_loops, infer_effects
from .storage import StorageAnalysis
from .ir import lower as lower_functions
from . import valueflow
from .backend import FunctionEmitter
from .layout import layout
from .resumable import resumable_functions
from .results import ResultCount, VARYING
from .resolve import FunctionInfo, GlobalRef, Resolution


class CodegenError(Exception):
    def __init__(self, message: str, line: int):
        super().__init__(f"line {line}: {message}")
        self.line = line


RT_DIR = Path(__file__).resolve().parent.parent / "rt"


def builtin_names(header: Path, macro: str) -> list[str]:
    """Names in an `#define MACRO(X) X(a) X(b) ...` list; the C headers are the single source of truth."""
    names = []
    for entry in read_macro(header, macro):
        if len(entry.arguments) != 1:
            raise ParseError(f"{header}: {macro} expects one name per entry")
        names.append(identifier(entry.arguments[0]))
    return names


API_KINDS = {"NUMBER": NUM, "BOOLEAN": BOOL, "STRING": STR, "TABLE": TAB}


def api_functions(header: Path, macro: str) -> dict[str, Builtin]:
    """The entries of an `#define MACRO(X) X(name, results, kinds) ...` list: what each function gives, as facts
    about its results, the rest of which are those of a console function."""
    found = {}
    for entry in read_macro(header, macro):
        if len(entry.arguments) != 3:
            raise ParseError(f"{header}: {macro} entries are X(name, results, kinds)")
        name_arg, results_arg, kinds_arg = entry.arguments
        name = identifier(name_arg)
        results = VARYING if results_arg == Identifier("VARIES") else ResultCount(natural(results_arg))
        kinds = flags(kinds_arg)
        if kinds == ("NONE",):
            if results != ResultCount(0):
                raise ParseError(f"{header}: {name} gives values of no kind")
            t = NONE
        elif any(kind not in API_KINDS for kind in kinds):
            raise ParseError(f"{header}: {name} has an unknown kind among {kinds}")
        else:
            t = 0
            for kind in kinds:
                t |= API_KINDS[kind]
        if name in found:
            raise ParseError(f"{header}: {macro} lists {name} twice")
        known = BUILTINS.get(name, Builtin(external=True))
        # the header alone says what an engine function gives
        if known.results != VARYING or known.type != ANY:
            raise ValueError(f"builtin_facts also describes the results of {name}")
        # a value past those a call gives is nil, so a count that varies can mean nil
        found[name] = replace(known, results=results, type=t | NIL if results == VARYING else t)
    return found


ENTRY_POINTS = ("_init", "_update", "_update60", "_draw")
# the closure entry of every function no call reaches
UNREACHABLE = "cart_unreachable"
MAX_INLINE_ARGS = 32
MAX_NATIVE_ARG_WORDS = 6
# the storage a caller passes for a function to build its returned table in
STORAGE_PARAMETER = ("rt_table_storage* table_storage",)


class ReturnKind(Enum):
    NONE = ("void", "direct", NIL)
    NUMBER = ("int32_t", "num", NUM)
    BOOLEAN = ("bool", "boolean", BOOL)
    SCALAR = ("rt_value", "scalar", SCALAR)
    VALUE = ("rt_value", "value", ANY)

    @property
    def type(self) -> int:
        return self.value[2]


class ArgumentLayout(Enum):
    POSITIONAL = "positional"
    PACKED = "packed"


@dataclass(frozen=True)
class NativeEntry:
    result: ReturnKind
    params: tuple[int, ...]
    captures: bool = False
    vararg: bool = False
    layout: ArgumentLayout = ArgumentLayout.POSITIONAL
    defaults: tuple[int, ...] = ()

    def signature(self, name: str, extra: tuple[str, ...] = ()) -> str:
        args = list(extra) + (["rt_closure* self"] if self.captures else [])
        if self.layout == ArgumentLayout.PACKED:
            args += ["const rt_value* args", "uint16_t nargs"]
        else:
            args += [f"{'int32_t' if t == NUM else 'rt_value'} a{i}" for i, t in enumerate(self.params)]
            if self.vararg:
                args += ["const rt_value* varargs", "uint16_t nvarargs"]
        return f"static {self.result.value[0]} {name}_{self.result.value[1]}({', '.join(args) or 'void'})"


NATIVE_BUILTINS = {
    "all": NativeEntry(ReturnKind.VALUE, (ANY,)),
    "pack": NativeEntry(ReturnKind.VALUE, (), vararg=True),
    "getmetatable": NativeEntry(ReturnKind.VALUE, (ANY,)),
    "rawequal": NativeEntry(ReturnKind.SCALAR, (ANY, ANY)),
    "rawlen": NativeEntry(ReturnKind.NUMBER, (ANY,)),
}

NATIVE_BUILTINS.update({name: NativeEntry(ReturnKind.NUMBER, (ANY,) * builtin.arity) for name, builtin in NUMERIC.items()})


@dataclass(frozen=True)
class DirectCall:
    """An engine function that calls to a builtin can reach in place of its generic entry: an entry in an API's
    direct list (see CONSOLE_DIRECT_API in picopico's console_api.h for the format)."""
    symbol: str
    fewest: int
    most: Optional[int]     # None: any number of arguments
    entry: NativeEntry

    def fits(self, arity: ResultCount, types: list[int]) -> bool:
        """Whether a call passing `arity` arguments, of these types, can call it."""
        if not arity.fits(self.fewest, self.most):
            return False
        if arity.value is None:
            return NUM not in self.entry.params
        return all(types[i] == NUM for i, t in enumerate(self.entry.params[:arity.value]) if t == NUM)


@dataclass(frozen=True)
class Builtins:
    symbols: dict[str, str]                         # pico-8 name -> C symbol of its generic entry
    direct: dict[str, tuple[DirectCall, ...]]       # pico-8 name -> its direct entries, in order of preference
    facts: dict[str, Builtin]                       # pico-8 name -> what calling it does and gives


DIRECT_RESULTS = {"NONE": ReturnKind.NONE, "NUMBER": ReturnKind.NUMBER, "BOOLEAN": ReturnKind.BOOLEAN,
                  "SCALAR": ReturnKind.SCALAR}


def native_layout(info: FunctionInfo, params: tuple[int, ...], extra: tuple[str, ...]) -> ArgumentLayout:
    words = sum(1 if t == NUM else 2 for t in params) + bool(info.upvalues) + 2 * info.node.is_vararg + len(extra)
    return ArgumentLayout.PACKED if words > MAX_NATIVE_ARG_WORDS else ArgumentLayout.POSITIONAL


def direct_calls(header: Path, macro: str) -> dict[str, tuple[DirectCall, ...]]:
    """The entries of an `#define MACRO(X) X(name, function, result, fewest, most, parameters...) ...` list."""
    calls: dict[str, list[DirectCall]] = {}
    for item in read_macro(header, macro):
        if len(item.arguments) < 5:
            raise ParseError(f"{header}: {macro} entry needs at least five arguments")
        name_arg, symbol_arg, result_arg, fewest_arg, most_arg, *params = item.arguments
        name, symbol, result = identifier(name_arg), identifier(symbol_arg), identifier(result_arg)
        fewest = natural(fewest_arg)
        most = None if most_arg == Identifier("MANY") else natural(most_arg)
        if most is not None and fewest > most:
            raise ParseError(f"{header}: {symbol} has an empty argument-count range")
        if result not in DIRECT_RESULTS:
            raise ValueError(f"{header}: {symbol} has an unknown result {result}")
        if params == [Identifier("ARGS")]:
            entry = NativeEntry(DIRECT_RESULTS[result], (), layout=ArgumentLayout.PACKED)
        else:
            types, defaults = [], []
            for param in params:
                if isinstance(param, Invocation) and param.name == "NUM" and len(param.arguments) == 1 and isinstance(param.arguments[0], Number):
                    bits = decimal_bits(Fraction(param.arguments[0].value))
                    if not -(1 << 31) <= bits < (1 << 31):
                        raise ParseError(f"{header}: {symbol} has an out-of-range numeric default")
                    types.append(NUM)
                    defaults.append(bits)
                elif param == Identifier("VALUE") and not defaults:
                    types.append(ANY)
                else:
                    # defaults are kept for the trailing parameters, so a VALUE can't follow a NUM
                    raise ValueError(f"{header}: {symbol} has an unsupported parameter {param}")
            entry = NativeEntry(DIRECT_RESULTS[result], tuple(types), defaults=tuple(defaults))
        call = DirectCall(symbol, fewest, most, entry)
        calls.setdefault(name, []).append(call)
    return {name: tuple(entries) for name, entries in calls.items()}


class CartGen:
    def __init__(self, chunk: ast.Block, res: Resolution, builtins: Builtins, extra_headers: list[str],
                 source_name: str, test_hooks: bool, kind_checks: KindChecks = KindChecks.TRUSTED):
        self.chunk = chunk
        self.test_hooks = test_hooks
        self.kind_checks = kind_checks
        self.source_name = source_name
        self.extra_headers = extra_headers
        self.res = res
        self.builtins = builtins.symbols    # pico-8 name -> C symbol
        self.direct = builtins.direct
        self.facts = builtins.facts
        self.consts: dict[bytes, int] = {}
        self.globals: dict[str, int] = {}
        self.function_names: dict[int, str] = {}
        self.used_wrappers: set[str] = set()
        self.site_keys: list[int] = []      # access sites with a constant string key: each one's key, by site
        self.layouts: list[str] = []        # file-scope definitions of constructor layouts
        self.shapes: dict[tuple[int, ...], int] = {}
        self.constructor_refs: dict[tuple[int, ...], int] = {}
        self.functions_out: list[list[str]] = []
        defined = self.defined_once()
        self.known_globals = self.find_known_globals(defined)
        self.analysis_registry = FunctionAnalyses(res)
        # the global _ENV is a table only for carts that name it
        self.uses_env = any(isinstance(b, GlobalRef) and b.name == "_ENV" for b in res.bindings.values())
        self.constant_functions = {} if self.uses_env else defined
        self.resumable = resumable_functions(res, self.function_bodies(), self.known_globals, self.is_builtin)
        builtin_counts: dict[int, ResultCount] = {}
        self.type_summaries = TypeSummaries(functions={fid: FunctionRecord(result_count=count) for fid, count in
                                           result_counts(res, self.function_bodies(), self.known_globals, self.is_builtin, builtins.facts).items()})
        # tests call main() by name, so with test hooks it's one more way in from outside
        entry_points = ENTRY_POINTS + ("main",) if test_hooks else ENTRY_POINTS
        escaping = escaping_functions(res, chunk, self.known_globals, entry_points, self.uses_env)
        self.escaping = escaping
        grown: dict[int, tuple[bytes, ...]] = {}
        lowered_versions: dict[int, list[ir.Function]] = {}
        while True:
            lowered = lower_functions(self.res, self.function_bodies(), self.known_globals, self.is_builtin, grown=grown)
            self.lowered_functions = {}
            for fid, function in lowered.items():
                versions = lowered_versions.setdefault(fid, [])
                original = next((previous for previous in versions if previous == function), None)
                if original is None:
                    versions.append(function)
                    original = function
                self.lowered_functions[fid] = original
            flow = valueflow.solve(res, self.lowered_functions, self.is_builtin, self.direct, self.facts, entry_points,
                                   defined.get("_init"))
            self.lowered_functions = {fid: executable(function, flow) for fid, function in self.lowered_functions.items()}
            generation = object()
            call_counts = {id(call): self.call_result_count(call, id(info)) for info, body in self.function_bodies()
                           for call in own_calls(body)}
            self.type_summaries = valueflow.type_summaries(flow, res, self.lowered_functions, call_counts,
                                                          self.direct, self.facts, self.type_summaries.functions)
            self.analysis_registry.update(generation, self.type_summaries)
            self.analyses = self.analysis_registry
            refinement = Refinement(self.lowered_functions, self.analyses)
            while True:
                self.type_summaries = refinement.run()
                counts = self.refine_builtin_counts()
                if counts == builtin_counts:
                    break
                # knowing more counts only narrows types, which only adds counts: a growing set of calls ends
                assert builtin_counts.items() <= counts.items()
                builtin_counts = counts
                results = result_counts(res, self.function_bodies(), self.known_globals, self.is_builtin,
                                        builtins.facts, counts)
                records = {fid: replace(record, result_count=results[fid],
                                        counts=tuple((source, counts.get(source, count))
                                                     for source, count in record.counts))
                           for fid, record in self.type_summaries.functions.items()}
                self.type_summaries = replace(self.type_summaries, functions=records)
                updated = {id(call): self.call_result_count(call, id(info)) for info, body in self.function_bodies()
                           for call in own_calls(body)}
                records = {fid: replace(record, counts=tuple((source, updated[source]) for source in self.lowered_functions[fid].calls))
                           for fid, record in records.items()}
                changed = {refinement.sources[source] for source, count in updated.items() if call_counts.get(source) != count}
                call_counts = updated
                self.type_summaries = replace(self.type_summaries, functions=records)
                self.analyses.update(generation, self.type_summaries)
                refinement.enqueue(changed)
            # a constructor that gains keys is lowered again with them; its keys only grow, so this ends
            more = grown_keys(self.lowered_functions, self.analyses)
            if not more:
                break
            grown = {site: tuple(sorted(set(grown.get(site, ())) | more.get(site, set()))) for site in grown.keys() | more.keys()}
        # functions no call reaches keep only their closures, which can still be stored, compared and printed
        self.unreached = frozenset(fid for fid in self.lowered_functions if fid != id(res.main) and fid not in flow.invoked)
        while True:
            previous = self.type_summaries.functions
            records, self.effects = infer_effects(self.lowered_functions, self.analyses)
            # what a call can't write stays as it was across it, which narrows what later calls pass
            self.type_summaries = replace(self.type_summaries, functions=records, effect_scans=self.effects)
            self.analyses.update(generation, self.type_summaries)
            refinement.enqueue(caller for fid, record in records.items() if record.effect != previous[fid].effect
                               for caller in refinement.callers[fid])
            self.type_summaries = refinement.run()
            if self.type_summaries.functions == previous:
                break
        # the result counts came from flows that didn't know the effects yet; a call that knowing them narrowed
        # onto another direct entry would give a count the code above didn't plan for
        assert self.refine_builtin_counts() == builtin_counts
        self.table_writes = TableWrites(self.lowered_functions, self.effects, flow)
        if not self.uses_env:
            self.lowered_functions = forward_fields(self.lowered_functions, self.table_writes, flow)
        self.native_functions: dict[int, NativeEntry] = {}
        # functions that can also be called through a value, but whose direct calls pass more than anything: they
        # get a second body for those calls, typed by what they pass
        self.specialized: set[int] = set()
        for info, _ in self.function_bodies():
            record = self.type_summaries.functions[id(info)]
            count = record.result_count.value
            if info.node is None or id(info) in self.resumable or count not in (0, 1):
                continue
            direct = record.parameters(Body.DIRECT)
            specialize = record.indirect and direct is not None and direct.precise()
            params = self.entry_params(info, Body.DIRECT if specialize else Body.GENERIC)
            argument_layout = native_layout(info, params, ())
            result = ReturnKind.NONE if count == 0 else ReturnKind.VALUE
            if count == 1 and record.result.types == NUM:
                result = ReturnKind.NUMBER
            elif count == 1 and only(record.result.types, SCALAR):
                result = ReturnKind.SCALAR
            if argument_layout == ArgumentLayout.PACKED and result == ReturnKind.VALUE:
                continue
            self.native_functions[id(info)] = NativeEntry(result, params, bool(info.upvalues), info.node.is_vararg, argument_layout)
            if specialize:
                self.specialized.add(id(info))
        invocations = {fid: self.analyses.analyze(
            function, self.type_summaries.functions[fid].parameters(Body.GENERIC))
            for fid, function in self.lowered_functions.items()}
        self.storage = StorageAnalysis(self.lowered_functions, self.resumable, invocations,
                                       {fid: scan.callees for fid, scan in self.effects.scans.items()})
        self.borrowed_loops = frozenset().union(*(
            borrowed_loops(self.table_writes, function)
            for fid, function in self.lowered_functions.items()))
        self.storage_entries: dict[int, NativeEntry] = {}
        self.used_storage_entries: set[int] = set()
        for info, _ in self.function_bodies():
            summary = self.storage.function_id(id(info))
            if info.node is None or not summary.result_fields or self.type_summaries.functions[id(info)].result_count != ResultCount(1):
                continue
            params = self.entry_params(info, self.direct_body(id(info)))
            layout = native_layout(info, params, STORAGE_PARAMETER)
            self.storage_entries[id(info)] = NativeEntry(ReturnKind.VALUE, params, bool(info.upvalues), info.node.is_vararg, layout)
        summaries = {fid: self.storage.function_id(fid) for fid in self.lowered_functions}
        self.allocations = plan_allocations(self.lowered_functions, summaries, frozenset(self.storage_entries))
        self.function_infos = {id(info): info for info, _ in self.function_bodies()}
        self.captured_functions = frozenset(fid for fid, info in self.function_infos.items() if info.upvalues)
        self.function_globals = {id(info): name for name, info in self.known_globals.items()}

    def entry_params(self, info: FunctionInfo, body: Body) -> tuple[int, ...]:
        parameters = self.type_summaries.functions[id(info)].parameters(body)
        return parameters.types if parameters is not None else (ANY,) * len(info.params)

    def direct_body(self, function: int) -> Body:
        return Body.DIRECT if function in self.specialized else Body.GENERIC

    def refine_builtin_counts(self) -> dict[int, ResultCount]:
        counts = {}
        for info, body in self.function_bodies():
            calls = own_calls(body)
            # a builtin whose count varies gives what the direct entry a call takes gives; one with a fixed count gives
            # it whatever entry it takes, as a direct entry only stands in for calls wanting at most its first result
            varying = {name for name in self.direct if self.facts[name].results == VARYING}
            relevant = [call for call in calls if isinstance(call, ast.Call)
                        and self.res.builtin_name(call.func, self.is_builtin) in {"rnd", *varying}]
            if not relevant:
                continue
            # call counts hold for both bodies, so they come from the generic one
            analysis = self.analyses.analyze(
                self.lowered_functions[id(info)], self.type_summaries.functions[id(info)].parameters(Body.GENERIC))
            for call in relevant:
                if id(call) not in analysis.function.calls:
                    continue
                if call.func.name == "rnd":
                    if not rnd_picks(argument_types(analysis, call, 1)[0]):
                        counts[id(call)] = ResultCount(1)
                else:
                    direct = analysis.direct_entry(call.func.name, analysis.function.calls[id(call)].arguments)
                    if direct is not None:
                        counts[id(call)] = ResultCount(int(direct.entry.result != ReturnKind.NONE))
        return counts

    def defined_once(self) -> dict[str, FunctionInfo]:
        """Globals whose only assignment is a top-level `function name()`: they always hold that function, once
        it's defined."""
        assignments: dict[str, int] = {}

        for node in ast.nodes(self.chunk.stmts):
            if isinstance(node, (ast.Assign, ast.CompoundAssign)):
                for t in (node.targets if isinstance(node, ast.Assign) else (node.target,)):
                    if isinstance(t, ast.Name) and isinstance(self.res.binding(t), GlobalRef):
                        assignments[t.name] = assignments.get(t.name, 0) + 1
        defined = {}
        for stmt in self.chunk.stmts:
            if not (isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and len(stmt.values) == 1):
                continue
            target, value = stmt.targets[0], stmt.values[0]
            if isinstance(target, ast.Name) and isinstance(value, ast.Function) \
                    and assignments.get(target.name) == 1 and target.name not in self.builtins:
                defined[target.name] = self.res.function(value)
        return defined

    def find_known_globals(self, defined: dict[str, FunctionInfo]) -> dict[str, FunctionInfo]:
        """The functions defined once (defined_once) that the cart calls directly by name.

        A call that runs before the definition would find nil in pico-8; calling the function directly instead
        only differs for carts that error."""
        # only functions something calls directly gain from a direct entry; others would just carry a wrapper
        direct_calls = {node.func.name for node in ast.nodes(self.chunk.stmts)
                        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                        and isinstance(self.res.binding(node.func), GlobalRef)}
        return {name: info for name, info in defined.items() if name in direct_calls}

    def layout_number(self, keys: list[bytes], line: int) -> int:
        kidx = [self.const_str(k) for k in keys]
        shape = tuple(kidx)
        if shape not in self.shapes:
            n = len(self.shapes)
            if n >= 0x7fff:
                raise CodegenError("too many table shapes", line)
            self.shapes[shape] = n
            cap, slots = layout(kidx)
            index = [0] * cap
            for i, slot in enumerate(slots):
                index[slot] = i + 1
            self.layouts += [
                f"static const uint16_t LK{n}[] = {{{', '.join(map(str, kidx))}}};",
                f"static const uint8_t LI{n}[] = {{{', '.join(map(str, index))}}};",
                f"static const rt_layout LAYOUT{n} = {{{cap}, {0x8001 + n}, {len(keys)}, LK{n}, LI{n}}};",
            ]
        return self.shapes[shape]

    def const_str(self, value: bytes) -> int:
        if value not in self.consts:
            self.consts[value] = len(self.consts)
        return self.consts[value]

    def global_index(self, name: str) -> int:
        if name not in self.globals:
            self.globals[name] = len(self.globals)
        return self.globals[name]

    def call_result_count(self, e: ast.Expr, function: int) -> ResultCount:
        """How many values a call always gives, or a varying count."""
        callee = direct_callee(self.res, e, self.known_globals)
        if callee is not None:
            return self.type_summaries.functions[id(callee)].result_count
        counts = dict(self.type_summaries.functions[function].counts)
        if id(e) in counts:
            return counts[id(e)]
        return fixed_builtin_results(self.res, e, self.is_builtin, self.facts)

    def is_builtin(self, name: str) -> bool:
        # a cart may define its own function under a builtin's name
        return name in self.builtins and name not in self.res.assigned_globals

    def builtin_symbol(self, name: str) -> str:
        return self.builtins[name]

    def builtin_wrapper(self, name: str) -> str:
        self.used_wrappers.add(name)
        return f"bw_{self.global_safe(name)}"

    @staticmethod
    def global_safe(name: str) -> str:
        return "".join(c if c.isalnum() or c == "_" else f"_{ord(c):x}" for c in name)

    def function_bodies(self) -> list[tuple[FunctionInfo, ast.Block]]:
        bodies = []
        pending = [self.res.main]
        while pending:
            info = pending.pop()
            bodies.append((info, info.node.body if info.node is not None else self.chunk))
            pending.extend(info.children)
        return bodies

    def function_name(self, info: FunctionInfo) -> str:
        key = id(info)
        if key not in self.function_names:
            base = info.node.name if info.node is not None and info.node.name else "anon"
            self.function_names[key] = f"f{len(self.function_names)}_{self.global_safe(base.replace('.', '_').replace(':', '_'))}"
        return self.function_names[key]

    def generate(self, entry_c_name: str) -> str:
        bodies = []
        pending = [self.res.main]
        main_name = "cart_main"
        self.function_names[id(self.res.main)] = main_name
        while pending:
            info = pending.pop()
            if id(info) in self.unreached:
                # what it nests is only created by its body, so nothing reaches that either
                assert all(id(child) in self.unreached for child in info.children)
                continue
            function = self.allocations[id(info)].normal
            bodies.append(FunctionEmitter(self, info, self.function_name(info), function, Body.GENERIC).generate())
            if id(info) in self.specialized:
                bodies.append(FunctionEmitter(self, info, self.function_name(info), function, Body.DIRECT).generate())
            pending.extend(info.children)
        completed = set()
        # in the cart's function order, not by id(): addresses differ between runs and would reorder the output
        while self.used_storage_entries - completed:
            for info, _ in self.function_bodies():
                if id(info) not in self.used_storage_entries or id(info) in completed:
                    continue
                function = self.allocations[id(info)].caller
                assert function is not None
                gen = FunctionEmitter(self, info, self.function_name(info) + "_local", function, self.direct_body(id(info)))
                bodies.append(gen.generate())
                completed.add(id(info))
        # before the constants are counted: the _ENV table names every global by a cart string
        env_lines = self.env_support() if self.uses_env else []
        # before the declarations are written: the entry code may need builtin wrappers too
        entry_lines = self.entry_points(entry_c_name, len(self.consts))

        out = ["// generated by lbw; do not edit", "#include <string.h>", "#include \"rt.h\"", "#include \"builtins.h\""] + [f"#include \"{h}\"" for h in self.extra_headers] + [""]
        consts = sorted(self.consts.items(), key=lambda kv: kv[1])
        out.append(f"static uint16_t K[{max(len(consts), 1)}];")
        out.append(f"static rt_value G[{max(len(self.globals), 1)}];")
        if self.uses_env:
            # the global _ENV as a table, and the globals only ever named through it
            out.append("static rt_value ENV, ENV_REST;")
        out.append(f"static rt_icache IC[{max(len(self.site_keys), 1)}] = {{{', '.join(f'{{.key = {k}}}' for k in self.site_keys) or '{0}'}}};")
        out += self.layouts
        out.append(f"static const rt_const_str K_SRC[{max(len(consts), 1)}] = {{")
        for value, _ in consts:
            out.append(f"    {{{self.c_string(value)}, {len(value)}}},")
        if not consts:
            out.append("    {\"\", 0},")
        out.append("};")
        for info_id, name in self.function_names.items():
            out.append(f"static uint32_t {name}_cache;")
            if info_id in self.unreached:
                continue
            out.append(closure_signature(name) + ";")
            if info_id in self.native_functions:
                out.append(self.native_functions[info_id].signature(name) + ";")
            if info_id in self.used_storage_entries:
                out.append(self.storage_entries[info_id].signature(name + "_local", STORAGE_PARAMETER) + ";")
        if self.unreached & self.function_names.keys():
            out.append(closure_signature(UNREACHABLE)
                       + ' { (void)self; (void)out; (void)nout; (void)args; (void)nargs; rt_error("called a function proven never called"); }')
        for name in sorted(self.used_wrappers):
            w = self.builtin_wrapper(name)
            out.append(f"static uint32_t {w}_cache;")
            out.append(closure_signature(w) + f" {{ (void)self; {self.builtins[name]}(out, nout, args, nargs); }}")
        out.append("")
        for body in bodies:
            out.extend(body)
            out.append("")
        out.extend(env_lines)
        out.extend(entry_lines)
        return "\n".join(out) + "\n"

    def env_support(self) -> list[str]:
        """The global _ENV: a table whose metamethods reach the globals' slots by name.

        The compiler resolved globals to slots, so _ENV maps each cart string that names one to its slot.
        Builtins the cart calls directly and global functions it calls without a lookup can be read but not
        replaced, since those calls wouldn't see the new value; names the cart never uses as globals live in
        a table of their own."""
        for name in list(self.globals):
            self.const_str(name.encode())
        index_key = self.const_str(b"__index")
        newindex_key = self.const_str(b"__newindex")
        entries = {}
        for name, gi in self.globals.items():
            kind = "ENV_FIXED" if name in self.known_globals else "ENV_SLOT"
            entries[self.consts[name.encode()]] = f"{{{kind}, {gi}}}"
        # names can be built at runtime (forlorn splits them out of strings), so every builtin is reachable
        builtins = sorted(n for n in self.builtins if n not in self.globals and self.is_builtin(n))
        for name in builtins:
            self.const_str(name.encode())
        for i, name in enumerate(builtins):
            entries[self.consts[name.encode()]] = f"{{ENV_BUILTIN, {i}}}"
        wrappers = [self.builtin_wrapper(n) for n in builtins]
        lines = [
            "enum { ENV_NONE, ENV_SLOT, ENV_FIXED, ENV_BUILTIN };",
            "typedef struct { uint8_t kind; uint16_t index; } env_name;",
            f"static const env_name ENV_NAMES[{len(self.consts)}] = {{",
        ] + [f"    [{k}] = {v}," for k, v in sorted(entries.items())] + [
            "};",
            f"static const rt_fn ENV_BUILTIN_FN[{max(len(wrappers), 1)}] = {{{', '.join(wrappers) or 'NULL'}}};",
            f"static uint32_t* const ENV_BUILTIN_CACHE[{max(len(wrappers), 1)}] = {{{', '.join(f'&{w}_cache' for w in wrappers) or 'NULL'}}};",
            "static uint32_t env_index_cache, env_newindex_cache;",
            "",
            "// cart strings are handles 0..K-1, so a key's handle finds its entry",
            "static env_name env_name_of(rt_value key) {",
            "    if (key.tag != RT_STR || key.idx >= sizeof(ENV_NAMES) / sizeof(ENV_NAMES[0])) return (env_name){ENV_NONE, 0};",
            "    return ENV_NAMES[key.idx];",
            "}",
            "",
            closure_signature("env_index") + " {",
            "    env_name n = env_name_of(args[1]);",
            "    if (n.kind == ENV_SLOT || n.kind == ENV_FIXED) {",
            "        rt_return(out, nout, &G[n.index], 1);",
            "        return;",
            "    }",
            "    rt_value v = RT_NIL_V;",
            "    if (n.kind == ENV_BUILTIN) {",
            "        rt_closure_static(&v, ENV_BUILTIN_FN[n.index], ENV_BUILTIN_CACHE[n.index]);",
            "    } else {",
            "        rt_rawget(&v, ENV_REST, args[1]);",
            "    }",
            "    rt_return(out, nout, &v, 1);",
            "    rt_release(&v);",
            "}",
            "",
            closure_signature("env_newindex") + " {",
            "    env_name n = env_name_of(args[1]);",
            "    if (n.kind == ENV_FIXED || n.kind == ENV_BUILTIN) {",
            '        rt_error("_ENV: %.*s is called directly by the compiled cart and can\'t be replaced", rt_str_len(args[1]), rt_str_data(args[1]));',
            "    }",
            "    if (n.kind == ENV_SLOT) {",
            "        rt_store(&G[n.index], args[2]);",
            "    } else {",
            "        rt_rawset(ENV_REST, args[1], args[2]);",
            "    }",
            "    rt_return(out, nout, NULL, 0);",
            "}",
            "",
            "// after a restart the runtime is fresh, so the old tables are already gone",
            "static void env_init(void) {",
            "    ENV_REST = rt_table_new(0, 0);",
            "    ENV = rt_table_new(0, 0);",
            "    rt_value meta = rt_table_new(0, 2);",
            "    rt_value f = RT_NIL_V;",
            "    rt_closure_static(&f, env_index, &env_index_cache);",
            f"    rt_rawset(meta, RT_STR_V({index_key}), f);",
            "    rt_closure_static(&f, env_newindex, &env_newindex_cache);",
            f"    rt_rawset(meta, RT_STR_V({newindex_key}), f);",
            "    rt_release(&f);",
            "    rt_setmetatable(ENV, meta);",
            "    rt_release(&meta);",
            "}",
            "",
        ]
        return lines

    def entry_points(self, entry_c_name: str, nconsts: int) -> list[str]:
        # a cart that redefines a builtin reads the original first (`_pal = pal`), so the global starts as it;
        # built first, since naming a wrapper is what makes it one the reset below must clear
        seeding = [
            f"    rt_closure_static(&G[{gi}], {self.builtin_wrapper(name)}, &{self.builtin_wrapper(name)}_cache);"
            for name, gi in sorted(self.globals.items(), key=lambda kv: kv[1]) if name in self.builtins
        ]
        lines = [
            "static void run_main(void) {",
            # a restarted cart runs again from nothing: the runtime was reset, so these point at freed objects
            "    memset(G, 0, sizeof(G));",
            # the sites keep their keys; only what they found is forgotten
            f"    for (uint16_t i = 0; i < {max(len(self.site_keys), 1)}; i++) IC[i].cap = 0;",
        ] + [f"    {name}_cache = 0;" for name in self.function_names.values()
        ] + [f"    {w}_cache = 0;" for w in sorted(self.builtin_wrapper(n) for n in self.used_wrappers)
        ] + (["    env_index_cache = 0;", "    env_newindex_cache = 0;"] if self.uses_env else []) + [
            f"    rt_register_cart_strs(K_SRC, {nconsts}, K);",
            "    rt_register_sites(IC);",
        ] + (["    env_init();"] if self.uses_env else []) + seeding + [
            "    cart_main(NULL, NULL, 0, NULL, 0);",
            "}",
            "",
            "// the engine calls these by index: 0=_init 1=_update 2=_update60 3=_draw",
            "static rt_value* entry_global(uint8_t entry) {",
            "    switch (entry) {",
        ]
        for i, name in enumerate(ENTRY_POINTS):
            if name in self.globals:
                lines.append(f"        case {i}: return &G[{self.globals[name]}];")
        lines += [
            "    }",
            "    return NULL;",
            "}",
            "",
            "static bool has_entry(uint8_t entry) {",
            "    rt_value* g = entry_global(entry);",
            "    return g != NULL && g->tag != RT_NIL;",
            "}",
            "",
            "static void call_entry(uint8_t entry) {",
            "    rt_value* g = entry_global(entry);",
            "    rt_value f = RT_NIL_V;",
            "    // the cart may replace the function while it runs",
            "    rt_store(&f, *g);",
            "    rt_call(NULL, 0, f, NULL, 0);",
            "    rt_release(&f);",
            "}",
            "",
        ]
        if self.test_hooks:
            # tests call main() by name; carts on the console only need the entry points
            lines.append("static void call_global(const char* name) {")
            for name, gi in sorted(self.globals.items(), key=lambda kv: kv[1]):
                # a function only called directly may take typed arguments that a call by name can't give
                if name.isidentifier() and (name not in self.known_globals or name in self.escaping):
                    lines.append(f"    if (strcmp(name, \"{name}\") == 0) {{ rt_value f = RT_NIL_V; rt_store(&f, G[{gi}]); rt_call(NULL, 0, f, NULL, 0); rt_release(&f); return; }}")
            lines += ["    rt_error(\"no global function '%s'\", name);", "}", ""]
        lines += [
            "#include \"cart.h\"",
            f"const rt_cart* {entry_c_name}(void) {{",
            f"    static const rt_cart cart = {{run_main, has_entry, call_entry, {'call_global' if self.test_hooks else 'NULL'}}};",
            "    return &cart;",
            "}",
        ]
        return lines

    @staticmethod
    def c_string(value: bytes) -> str:
        out = '"'
        for b in value:
            if b == ord('"'):
                out += '\\"'
            elif b == ord("\\"):
                out += "\\\\"
            elif 32 <= b < 127 and b != ord("?"):
                out += chr(b)
            else:
                # octal escapes, which unlike \x stop after three digits
                out += f"\\{b:03o}"
        return out + '"'


def generate(chunk: ast.Block, res: Resolution, builtins: Builtins, extra_headers: list[str],
             entry_c_name: str = "cart_exports", source_name: str = "cart.lua", test_hooks: bool = False,
             kind_checks: KindChecks = KindChecks.TRUSTED) -> str:
    return CartGen(chunk, res, builtins, extra_headers, source_name, test_hooks, kind_checks).generate(entry_c_name)
