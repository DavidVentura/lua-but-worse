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
from typing import Callable, Iterable, Optional, Sequence

from . import ast, ir, p8scii
from .allocation import plan_allocations
from .fix32 import decimal_bits
from .builtin_facts import BUILTINS, NUMERIC, TOSTR_CONVERTING, Builtin, Calls, Retains
from .evaluate import Evaluation, Evaluator, Folded
from .folding import Folder
from .cartfold import CartFolder, Effects, Folding, definitions, foldable_builtin, foldable_functions, \
    invariant_candidates, invariant_values, pure_functions, recorded_console, start_functions
from .startfold import Start, StartFold, engine_runs_init_once, ordered_seeds, start_folds, start_reached, start_seeds
from .ownership import immortal
from .pinning import pinned_sites
from .c import KindChecks, closure_signature
from .api import Identifier, Invocation, Number, ParseError, flags, identifier, natural, read_macro
from .lattice import ANY, BOOL, NIL, NONE, NUM, SCALAR, STR, TAB, Body, only, operator_metamethods
from .types import FunctionAnalyses, constructor_keys, escaping_functions, grow_constructors, grown_keys, named_accesses
from .forwarding import Forwarding
from .controlflow import executable
from .table_writes import TableWrites, operation_effects
from .effects import borrowed_loops, infer_effects
from .presize import presized_loops
from .flow_facts import FunctionFacts
from .calls import known_passed
from .storage import StorageAnalysis
from .ir import lower as lower_functions
from . import valueflow
from .backend import FunctionEmitter
from .layout import CHAR_STRS, layout
from .access import Fixed, Metatables, Tables, merged_keys, read as planned_read
from .fieldcode import FieldCode, HeldTables
from .ownership import Lifetimes
from .frame_tables import (FrameTable, calling_into_arena, frame_table, lendable, own_frame_sites,
                           written_after_building)
from .slots import Counts, Elements, Held, Kept, Layout, SlotKind, arrangements, element_kind, joined, stored
from .resumable import resumable_functions
from .results import ResultCount, VARYING
from .resolve import HEADER_LOCALS, EnvRef, FunctionInfo, GlobalRef, Resolution, Var, resolve
from .lexer import GLYPH_GLOBALS


def boxed_words(upvalues: Sequence[Var]) -> list[str]:
    """A closure's boxed mask, as rt_closure reads it: bit i % 32 of word i / 32 set when upvalue i is a box."""
    words = [0] * ((len(upvalues) + 31) // 32)
    for i, var in enumerate(upvalues):
        if var.boxed:
            words[i // 32] |= 1 << (i % 32)
    return [f"0x{word:x}u" for word in words]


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


API_KINDS = {"NUMBER": NUM, "BOOLEAN": BOOL, "STRING": STR, "TABLE": TAB, "NIL": NIL}
API_EFFECTS = frozenset({"RETAINS", "READS", "CALLS", "SUSPENDS", "ALLOCATES"})


def api_functions(header: Path, macro: str) -> dict[str, Builtin]:
    """The entries of an `#define MACRO(X) X(name, results, kinds, effects) ...` list: what calling each function
    does and gives."""
    found = {}
    for entry in read_macro(header, macro):
        if len(entry.arguments) != 4:
            raise ParseError(f"{header}: {macro} entries are X(name, results, kinds, effects)")
        name_arg, results_arg, kinds_arg, effects_arg = entry.arguments
        name = identifier(name_arg)
        fewer: tuple[ResultCount, ...] = ()
        if results_arg == Identifier("VARIES"):
            results = VARYING
        elif isinstance(results_arg, Invocation) and results_arg.name == "BY_COUNT":
            if not results_arg.arguments:
                raise ParseError(f"{header}: {name}'s BY_COUNT lists no counts")
            *fewer_counts, last = (ResultCount(natural(count)) for count in results_arg.arguments)
            fewer, results = tuple(fewer_counts), last
        else:
            results = ResultCount(natural(results_arg))
        kinds = flags(kinds_arg)
        if kinds == ("NONE",):
            if results != ResultCount(0) or any(count != ResultCount(0) for count in fewer):
                raise ParseError(f"{header}: {name} gives values of no kind")
            t = NONE
        elif any(kind not in API_KINDS for kind in kinds):
            raise ParseError(f"{header}: {name} has an unknown kind among {kinds}")
        else:
            t = 0
            for kind in kinds:
                t |= API_KINDS[kind]
        effects = flags(effects_arg)
        if effects == ("NONE",):
            effects = ()
        elif any(effect not in API_EFFECTS for effect in effects):
            raise ParseError(f"{header}: {name} has an unknown effect among {effects}")
        if len(set(effects)) != len(effects):
            raise ParseError(f"{header}: {name} lists an effect twice")
        if name in found:
            raise ParseError(f"{header}: {macro} lists {name} twice")
        # the header's contract for every engine function: it talks to the console, and never writes the contents of
        # a table it is passed; the header says nothing of what arguments it refuses
        found[name] = Builtin(
            # a value past those a call gives is nil, so a count that varies with the arguments' values can mean
            # nil; one that varies with how many a call passes is known wherever that is (Builtin.results_for)
            results=results, fewer=fewer, type=t | NIL if results == VARYING else t,
            retains=Retains.EVERYTHING if "RETAINS" in effects else Retains.NOTHING,
            reads="READS" in effects, writes=False, array_writes=False, allocates="ALLOCATES" in effects, external=True,
            suspends="SUSPENDS" in effects, calls=Calls.ALWAYS if "CALLS" in effects
            else Calls.TOSTR if name in TOSTR_CONVERTING else Calls.NEVER, numeric=None,
            fails=True)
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


# a call reaching more functions than these goes through the closure's own entry: the identity tests that pick one
# run one after another
MAX_DISPATCHED = 16


@dataclass(frozen=True)
class Dispatch:
    """How a call through a value, or an operator calling its metamethod, reaches what it can call: each of targets
    straight through its native entry, a cart function by FunctionInfo.index or a builtin by name, told apart by the
    closure's identity when there are several, and the dynamic call, or the runtime's operator, for anything else
    the value can be when guarded."""
    targets: tuple[int | str, ...]
    guarded: bool
    # the value is nothing else than one of targets or nil, which calling errors for
    nil_otherwise: bool = False
    # an operator's operand whose metatable holds its one target, which it calls when that operand is a table
    handler_of: Optional[ir.Value] = None

    @property
    def tested(self) -> bool:
        return self.guarded or len(self.targets) > 1


@dataclass(frozen=True)
class NativeEntry:
    result: ReturnKind
    params: tuple[int, ...]
    captures: bool = False
    vararg: bool = False
    layout: ArgumentLayout = ArgumentLayout.POSITIONAL
    defaults: tuple[int, ...] = ()
    # its result is built in storage the caller passes first, or on the heap when that is NULL
    storage: bool = False
    # the arguments past its parameters, as fix32 words each read the way rt_num_value reads a number with this
    # default; None: it takes no such words
    words: Optional[int] = None
    # the generic entry gives one value, never nil, or none, which this entry gives as nil: so a call whose results
    # are expanded passes on one value or none by its nil
    nil_for_none: bool = False
    # it takes last how many arguments the call passes, as a builtin that reads an argument a call doesn't pass
    # otherwise than the nil it would read for it needs to know
    counted: bool = False

    def signature(self, name: str) -> str:
        args = list(STORAGE_PARAMETER if self.storage else ()) + (["rt_closure* self"] if self.captures else [])
        if self.layout == ArgumentLayout.PACKED:
            args += ["const rt_value* args", "uint16_t nargs"]
        else:
            args += [f"{'int32_t' if t == NUM else 'rt_value'} a{i}" for i, t in enumerate(self.params)]
            if self.vararg:
                args += ["const rt_value* varargs", "uint16_t nvarargs"]
        return f"static {self.result.value[0]} {name}_{self.result.value[1]}({', '.join(args) or 'void'})"


@dataclass(frozen=True)
class DirectCall:
    """An engine function that calls to a builtin can reach in place of its generic entry: an entry in an API's
    direct list (see CONSOLE_DIRECT_API in picopico's console_api.h for the format)."""
    symbol: str
    fewest: int
    most: Optional[int]     # None: any number of arguments
    entry: NativeEntry

    def fits(self, arity: ResultCount, types: list[int], constant: list[bool]) -> bool:
        """Whether a call passing `arity` arguments, of these types, which of them constants, can call it."""
        if not arity.fits(self.fewest, self.most):
            return False
        if arity.value is None:
            return NUM not in self.entry.params and self.entry.words is None
        if not all(types[i] == NUM for i, t in enumerate(self.entry.params[:arity.value]) if t == NUM):
            return False
        # a constant is read as a number when the cart is compiled, as the runtime would read it
        return self.entry.words is None or all(types[i] == NUM or constant[i]
                                               for i in range(len(self.entry.params), arity.value))


def native_builtin(name: str, entry: NativeEntry, fewest: int = 0, most: Optional[int] = None) -> tuple[DirectCall]:
    return (DirectCall("rt_std_" + name, fewest, most, entry),)


# the runtime's entries for builtins that give a call wanting at most one result the generic entry's first, by name
NATIVE_BUILTINS: dict[str, tuple[DirectCall, ...]] = {
    "all": native_builtin("all", NativeEntry(ReturnKind.VALUE, (ANY,))),
    "pack": native_builtin("pack", NativeEntry(ReturnKind.VALUE, (), vararg=True)),
    # Lua's raw functions fail for an argument the call doesn't pass, which the generic entries see
    "getmetatable": native_builtin("getmetatable", NativeEntry(ReturnKind.VALUE, (ANY,)), fewest=1),
    "rawequal": native_builtin("rawequal", NativeEntry(ReturnKind.SCALAR, (ANY, ANY)), fewest=2),
    "rawlen": native_builtin("rawlen", NativeEntry(ReturnKind.NUMBER, (ANY,))),
    # a missing position or end reads as nil does
    "sub": native_builtin("sub", NativeEntry(ReturnKind.VALUE, (ANY, ANY, ANY), nil_for_none=True)),
    "tonum": native_builtin("tonum", NativeEntry(ReturnKind.SCALAR, (ANY,), nil_for_none=True), most=1),
    # chr of several codes joins them
    "chr": native_builtin("chr", NativeEntry(ReturnKind.VALUE, (ANY,)), fewest=1, most=1),
    # a missing position or count is 1, where nil, which a number parameter never is, is 0
    "ord": native_builtin("ord", NativeEntry(ReturnKind.SCALAR, (ANY, NUM, NUM), defaults=(1 << 16, 1 << 16))),
}

NATIVE_BUILTINS.update({name: native_builtin(name, NativeEntry(ReturnKind.NUMBER, (ANY,) * builtin.arity))
                        for name, builtin in NUMERIC.items()})


@dataclass(frozen=True)
class BuiltinFunction:
    symbol: str                                     # C symbol of its generic entry
    facts: Builtin                                  # what calling it does and gives


@dataclass(frozen=True)
class Builtins:
    functions: dict[str, BuiltinFunction]           # pico-8 name -> its generic entry and facts
    direct: dict[str, tuple[DirectCall, ...]]       # pico-8 name -> its direct entries, in order of preference
    evaluator: Evaluator                            # the runtime's builtins, run at compile time


# a direct entry's result as the header names it, and whether its nil stands for no result (NativeEntry.nil_for_none)
DIRECT_RESULTS = {"NONE": (ReturnKind.NONE, False), "NUMBER": (ReturnKind.NUMBER, False),
                  "BOOLEAN": (ReturnKind.BOOLEAN, False), "SCALAR": (ReturnKind.SCALAR, False),
                  "OPTIONAL": (ReturnKind.SCALAR, True)}


def native_layout(info: FunctionInfo, params: tuple[int, ...], extra: tuple[str, ...]) -> ArgumentLayout:
    words = sum(1 if t == NUM else 2 for t in params) + bool(info.upvalues) + 2 * info.definition.is_vararg + len(extra)
    return ArgumentLayout.PACKED if words > MAX_NATIVE_ARG_WORDS else ArgumentLayout.POSITIONAL


def numeric_default(header: Path, symbol: str, param: Invocation) -> int:
    """The fix32 bits of NUM(default) or NUMS(default)."""
    if len(param.arguments) != 1 or not isinstance(param.arguments[0], Number):
        raise ParseError(f"{header}: {symbol}'s {param.name} takes one number")
    bits = decimal_bits(Fraction(param.arguments[0].value))
    if not -(1 << 31) <= bits < (1 << 31):
        raise ParseError(f"{header}: {symbol} has an out-of-range numeric default")
    return bits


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
        counted = bool(params) and params[-1] == Identifier("COUNT")
        if counted:
            params = params[:-1]
        if counted and params and (params == [Identifier("ARGS")]
                                   or isinstance(params[-1], Invocation) and params[-1].name == "NUMS"):
            raise ParseError(f"{header}: {symbol} takes arguments as an array, which comes with its count")
        kind, nil_for_none = DIRECT_RESULTS[result]
        if params == [Identifier("ARGS")]:
            entry = NativeEntry(kind, (), layout=ArgumentLayout.PACKED, nil_for_none=nil_for_none)
        else:
            types, defaults, words = [], [], None
            if params and isinstance(params[-1], Invocation) and params[-1].name == "NUMS":
                words = numeric_default(header, symbol, params[-1])
                params = params[:-1]
                if most is not None:
                    raise ParseError(f"{header}: {symbol} takes words past its parameters, so its most is MANY")
            for param in params:
                if isinstance(param, Invocation) and param.name == "NUM":
                    types.append(NUM)
                    defaults.append(numeric_default(header, symbol, param))
                elif param == Identifier("VALUE") and not defaults:
                    types.append(ANY)
                else:
                    # defaults are kept for the trailing parameters, so a VALUE can't follow a NUM
                    raise ValueError(f"{header}: {symbol} has an unsupported parameter {param}")
            entry = NativeEntry(kind, tuple(types), defaults=tuple(defaults), words=words, counted=counted,
                                nil_for_none=nil_for_none)
        call = DirectCall(symbol, fewest, most, entry)
        calls.setdefault(name, []).append(call)
    return {name: tuple(entries) for name, entries in calls.items()}


def site_tables(flow: valueflow.ValueFlow, shape_keys: dict[int, tuple[bytes, ...]], constructed: frozenset[int],
                globals_by_slot: bool) -> Tables:
    """What the value flow found of each constructor site's tables, as planning their accesses asks it;
    globals_by_slot when every global the cart names has a slot of its own that the global table reads."""
    def held(site: int, key: bytes) -> bool:
        return bool(flow.string_writes(site)) or any(value != valueflow.Primitive.NIL for value in flow.field(site, key))

    def tables_of(values: frozenset[valueflow.AbstractValue]) -> Optional[frozenset[int]]:
        if any(not isinstance(value, valueflow.Table) and value != valueflow.Primitive.NIL for value in values):
            return None
        return frozenset(value.site for value in values if isinstance(value, valueflow.Table))

    def fixed(sites: frozenset[int]) -> Optional[Fixed]:
        found = flow.fixed_handlers(sites, b"__index")
        if found is None or not all(isinstance(value, valueflow.Table) for value in found[0]):
            return None
        return Fixed(frozenset(value.site for value in found[0]), Metatables.ALWAYS if found[1] else Metatables.MAYBE)

    return Tables({site: keys for site, keys in shape_keys.items() if keys}, constructed, held,
                  lambda site: tables_of(flow.metatable(site)),
                  lambda sites, name: tables_of(flow.handlers(sites, (name.decode('latin1'),))),
                  fixed, valueflow.GLOBALS if globals_by_slot else None)


def frame_built(functions: Iterable[tuple[int, ir.Function[ir.Lowered]]],
                direct_calls: dict[int, dict[ir.Value, int]]) -> frozenset[int]:
    """The constructor sites whose tables can be built in a frame's storage: those whose own frame keeps them, and
    those built where the caller says when some call, or operator calling its metamethod, passes a frame's."""
    functions = list(functions)
    framing = {op.target.function if isinstance(op, ir.Call) and isinstance(op.target, ir.Direct)
               else direct_calls[fid][op.result]
               for fid, function in functions for block in function.blocks for op in block.operations
               if isinstance(op, (ir.Call, ir.Compute)) and not isinstance(op.result_storage, ir.HeapStorage)}
    return frozenset(op.source.expression for fid, function in functions for block in function.blocks
                     for op in block.operations
                     if isinstance(op, ir.Allocate) and (isinstance(op.storage, (ir.FrameStorage, ir.ArenaStorage))
                                                         or isinstance(op.storage, ir.CallerStorage) and fid in framing))


def constant_texts(functions: Iterable[ir.Function[ir.Lowered]]) -> frozenset[bytes]:
    """The texts the functions hold as constants, in their code or in the tables folds gave."""
    found: set[bytes] = set()
    for function in functions:
        for block in function.blocks:
            for op in block.operations:
                if isinstance(op, ir.Constant) and isinstance(op.value, bytes):
                    found.add(op.value)
                elif isinstance(op, ir.FoldedAllocate):
                    found.update(part for entry in op.contents.entries() for part in entry if isinstance(part, bytes))
    return frozenset(found)


@dataclass(frozen=True)
class Hosted:
    """How the compiler's evaluator runs a cart of a cart's functions to fold calls of them: it calls `functions`
    with any scalars, and the cart's _ENV gives only the `readable` names, failing the call on any other."""
    functions: tuple[str, ...]
    readable: frozenset[str]


class CartGen:
    def __init__(self, chunk: ast.Block, res: Resolution, builtins: Builtins, extra_headers: list[str],
                 source_name: str, test_hooks: bool, kind_checks: KindChecks = KindChecks.TRUSTED,
                 folding: Folding = Folding.BUILTINS_AND_FUNCTIONS, hosted: Optional[Hosted] = None,
                 order: valueflow.WorklistOrder = valueflow.Worklist.QUEUED):
        self.hosted = hosted
        host_calls = hosted.functions if hosted is not None else ()
        self.chunk = chunk
        self.test_hooks = test_hooks
        self.kind_checks = kind_checks
        self.source_name = source_name
        self.extra_headers = extra_headers
        self.res = res
        self.builtins = {name: function.symbol for name, function in builtins.functions.items()}    # pico-8 name -> C symbol
        self.direct = builtins.direct
        self.facts = {name: function.facts for name, function in builtins.functions.items()}
        # the cart's constant strings of other lengths than one, by handle: a one-byte string's handle is its byte
        self.consts: dict[bytes, int] = {}
        self.globals: dict[str, int] = {}
        self.function_names: dict[int, str] = {}
        self.used_wrappers: set[str] = set()
        self.layouts: list[str] = []        # file-scope definitions of constructor layouts
        self.evaluator = builtins.evaluator
        # file-scope constant arrays by type and contents, each defined once however many places use it
        self.data: dict[tuple[str, tuple[str, ...]], str] = {}
        self.shapes: dict[frozenset[bytes], int] = {}
        self.constructor_refs: dict[tuple[int, ...], int] = {}
        self.frame_tables: dict[tuple[int, Optional[frozenset[bytes]], frozenset[bytes]], FrameTable] = {}
        # worked out once a constructor in a frame's storage asks
        self.functions_out: list[list[str]] = []
        defined = self.defined_once()
        self.init = defined.get("_init")
        self.init_runs_once = self.init is not None and engine_runs_init_once(chunk, res, self.init)
        self.known_globals = self.find_known_globals(defined)
        # the global _ENV is a table only for carts that name it
        self.uses_env = any(isinstance(b, GlobalRef) and b.name == "_ENV" for b in res.bindings.values())
        if res.chunk_env is not None:
            # free names reach the globals through the chunk's _ENV, which the _ENV table keeps in their slots
            for binding in res.bindings.values():
                if isinstance(binding, EnvRef) and binding.env.var is res.chunk_env:
                    self.global_index(binding.name)
        self.constant_functions = {} if self.uses_env else defined
        # tests call main() by name, so with test hooks it's one more way in from outside
        entry_points = ENTRY_POINTS + ("main",) if test_hooks else ENTRY_POINTS
        escaping = escaping_functions(res, chunk, self.known_globals, entry_points + host_calls, self.uses_env)
        self.escaping = escaping
        # only the runtime's own builtins are in the evaluator; the engine's aren't
        runtime = {name: function for name, function in builtins.functions.items() if name in BUILTINS}
        builtin_folder = Folder(builtins.evaluator,
                                {name: (function.symbol, function.facts) for name, function in runtime.items()})
        functions: Optional[CartFolder] = None
        starts: dict[int, StartFold] = {}
        if folding == Folding.BUILTINS_AND_FUNCTIONS:
            functions, starts = self.function_folder(builtins, runtime, builtin_folder, defined)
        folder = replace(builtin_folder, functions=functions, starts=starts)
        try:
            solved = lower_functions(self.res, self.function_bodies(), self.known_globals, self.is_builtin, folder)
        finally:
            if functions is not None:
                functions.close()
        # with _ENV a cart's globals are a table's fields, which it can read and write by a name it computes
        flow = valueflow.solve(res, solved, self.is_builtin, self.direct, self.facts, builtin_folder, entry_points,
                               defined.get("_init"), host_calls, order,
                               Forwarding.NONE if self.uses_env else Forwarding.FIELDS)
        # a cart that can replace the global tostr has print, printh and stop call it, which only their generic entries
        # do here
        self.tostr_replaced = flow.tostr_replaced()
        if self.tostr_replaced:
            self.direct = {name: entries for name, entries in self.direct.items() if name not in TOSTR_CONVERTING}
        self.converting: set[str] = set()
        executables = {fid: executable(function, flow, self.facts) for fid, function in solved.items()}
        del solved
        self.lowered_functions = {fid: code.function for fid, code in executables.items()}
        self.reach = {fid: code.reach for fid, code in executables.items()}
        self.type_summaries = valueflow.type_summaries(flow, res, self.lowered_functions, self.direct, self.facts)
        self.analyses = FunctionAnalyses(res, self.lowered_functions, self.type_summaries, self.reach)
        self.flow = flow
        # a grown key starts nil, as an absent one reads, so growing changes no value the flow found and growing
        # again would find nothing more
        grown = grown_keys(self.lowered_functions, self.analyses)
        own = {site: frozenset(keys) | grown.get(site, set()) for site, keys in self.type_summaries.shape_keys.items()}
        for site, keys in merged_keys(named_accesses(self.lowered_functions, self.analyses), own).items():
            grown[site] = grown.get(site, set()) | keys
        # a key written after construction is a new key to Lua, taking a node, which a slot it always had isn't
        grown = {site: keys for site, keys in grown.items() if not self.keeps_sizes(site)}
        if grown:
            self.lowered_functions = grow_constructors(self.lowered_functions, grown)
            self.type_summaries = replace(self.type_summaries, shape_keys=constructor_keys(self.lowered_functions))
            self.analyses.grown(self.lowered_functions, self.type_summaries)
        # a folding cart has only some of the cart's globals, so reading the others takes the _ENV table's lookup
        self.tables = site_tables(flow, self.type_summaries.shape_keys, frozenset(
            op.source.expression for function in self.lowered_functions.values()
            for block in function.blocks + function.unreachable for op in block.operations if isinstance(op, ir.Allocate)),
            self.uses_env and self.hosted is None)
        self.slot_contents = valueflow.slot_contents(flow, self.type_summaries.shape_keys)
        # functions no call reaches keep only their closures, which can still be stored, compared and printed
        self.unreached = frozenset(fid for fid in self.lowered_functions if fid != res.main.index and fid not in flow.invoked)
        records, self.effects = infer_effects(self.lowered_functions, self.analyses)
        # an operator's metamethod runs through the runtime's call, which can't suspend
        self.resumable = resumable_functions(self.lowered_functions, self.reach, flow)
        self.coroutine_bodies = flow.coroutine_bodies()
        self.in_coroutines = flow.coroutine_functions()
        self.type_summaries = replace(self.type_summaries, functions=records)
        self.table_writes = TableWrites(self.lowered_functions, self.effects, flow)
        indexes = {fid: self.analyses.index(fid) for fid in self.lowered_functions}
        self.operation_effects = operation_effects(indexes, self.effects, self.table_writes)
        self.written_after_building = written_after_building(indexes, self.operation_effects)
        self.native_functions: dict[int, NativeEntry] = {}
        # functions that can also be called through a value, but whose direct calls pass more than anything: they
        # get a second body for those calls, typed by what they pass
        self.specialized: set[int] = set()
        for info, _ in self.function_bodies():
            record = self.type_summaries.functions[info.index]
            count = record.result_count.value if record.result_count is not None else None
            if info.node is None or info.index in self.resumable or count not in (0, 1):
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
            self.native_functions[info.index] = NativeEntry(result, params, bool(info.upvalues), info.node.is_vararg, argument_layout)
            if specialize:
                self.specialized.add(info.index)
        invocations = {fid: self.analyses.body(fid) for fid in self.lowered_functions}
        self.source_order = {info.index: position for position, (info, _) in enumerate(self.function_bodies())}
        # what a call through a value or an operator's metamethod can reach, where the flow knows it, is called
        # straight through native entries
        self.dispatches = {fid: {op.result: dispatch for op in index.operations if isinstance(op, (ir.Call, ir.Compute))
                                 and (dispatch := self.call_dispatch(fid, invocations[fid], op)) is not None}
                           for fid, index in indexes.items()}
        # a call or operator surely reaching one cart function is a call of it to the storage analysis, so the table
        # that builds can take storage from the frame like any direct call's
        self.direct_calls = {fid: {result: dispatch.targets[0] for result, dispatch in dispatches.items()
                                   if not dispatch.tested and isinstance(dispatch.targets[0], int)}
                             for fid, dispatches in self.dispatches.items()}
        self.storage = StorageAnalysis(self.lowered_functions, self.resumable, invocations,
                                       {fid: scan.callees for fid, scan in self.effects.scans.items()}, self.facts,
                                       self.direct_calls, self.flow, self.reach)
        self.borrowed_loops = frozenset().union(*(
            borrowed_loops(self.table_writes, self.operation_effects[fid], index) for fid, index in indexes.items()))
        self.presized = {fid: presized_loops(self.analyses.body(fid), self.table_writes, self.operation_effects[fid])
                         for fid in self.lowered_functions}
        # a function whose one result is always a table it builds takes storage for it from each direct call,
        # which passes its own frame's or none, so one body serves both
        for info, _ in self.function_bodies():
            summary = self.storage.function_id(info.index)
            if info.node is None or not summary.result_fields or self.type_summaries.functions[info.index].result_count != ResultCount(1):
                continue
            params = self.entry_params(info, self.direct_body(info.index))
            layout = native_layout(info, params, STORAGE_PARAMETER)
            assert info.index not in self.native_functions or self.native_functions[info.index].result == ReturnKind.VALUE
            self.native_functions[info.index] = NativeEntry(ReturnKind.VALUE, params, bool(info.upvalues), info.node.is_vararg,
                                                          layout, storage=True)
        summaries = {fid: self.storage.function_id(fid) for fid in self.lowered_functions}
        self.allocations = plan_allocations(self.lowered_functions, summaries, frozenset(
            fid for fid, entry in self.native_functions.items() if entry.storage), self.direct_calls)
        # a table that holds one built in a frame doesn't outlive it, so only the tables some function keeps to itself
        # can, and only their slots and elements need to keep those as values
        self.frame_holders = self.storage.frame_holders
        self.function_infos = {info.index: info for info, _ in self.function_bodies()}
        self.captured_functions = frozenset(fid for fid, info in self.function_infos.items() if info.upvalues)
        self.function_globals = {info.index: name for name, info in self.known_globals.items()}
        self.unread_globals = self.find_unread_globals(escaping)

    def find_unread_globals(self, escaping: set[str]) -> frozenset[str]:
        """Known global functions nothing reads as a value: direct calls go straight to them, so the closure their
        definition would store is never looked at, nor the generic body behind it."""
        if self.uses_env or self.res.chunk_env is not None or self.hosted is not None:
            return frozenset()
        loaded = set()
        for function in self.lowered_functions.values():
            blocks = function.blocks + function.unreachable
            # a direct call still loads its callee, but leaves the load unused, which writes no code
            used = {value for block in blocks for item in [*block.operations, block.end] for value in ir.operands(item)}
            loaded |= {op.binding.name for block in blocks for op in block.operations
                       if isinstance(op, ir.Load) and isinstance(op.binding, GlobalRef) and op.result in used}
        # one with upvalues is called through its closure, which the global holds
        return frozenset(name for name, info in self.known_globals.items()
                         if name not in escaping and name not in loaded and not info.upvalues)

    def call_dispatch(self, function: int, facts: FunctionFacts,
                      op: ir.Call[ir.Lowered] | ir.Compute[ir.Lowered]) -> Optional[Dispatch]:
        """How a call through a value, a method call or an operator that may run a metamethod reaches what the flow
        shows it can call, when some of that can be called straight through a native entry: a resumable function's
        calls stay the runtime's, which can resume them."""
        if function in self.resumable or function in self.unreached:
            return None
        handler_of = None
        values: frozenset[valueflow.AbstractValue]
        equality = False
        match op:
            case ir.Compute():
                handler_of = self.handler_operand(facts, op)
                if handler_of is None:
                    return None
                equality = op.operator in (ir.Operator.EQUAL, ir.Operator.NOT_EQUAL)
                name = operator_metamethods(op.operator.value, len(op.inputs))[0].encode("latin1")
                handler = self.flow.metamethod(facts.shape(handler_of).sites, name)
                if handler is None:
                    return None
                # the handler is read from the operand's metatable, which gives no closure to read captures from
                values, closure, arguments = frozenset({valueflow.Fn(handler)}), False, known_passed(op)
            case ir.Call(_, ir.Indirect(value), arguments):
                values, closure = self.flow.value(function, value), True
            case ir.Call(result, ir.Method(name), arguments):
                receiver = arguments.prefix[0]
                shapes = facts.shape(receiver)
                # the closure is what the planned read of the method gives
                closure = not shapes.unknown and bool(facts.get(receiver) & TAB) \
                    and planned_read(shapes.sites, name, self.tables) is not None
                values = self.flow.method(function, result)
            case _:
                return None
        if not values:
            return None
        # in the order the functions are in the source, as ids would differ from one compile to the next
        targets = sorted((target for value in values
                          if (target := self.direct_target(value, arguments, facts, closure)) is not None),
                         key=lambda target: (0, self.source_order[target], "") if isinstance(target, int)
                         else (1, 0, target))
        if not targets or len(targets) > MAX_DISPATCHED:
            return None
        if len(targets) < len(values) or len(targets) > 1:
            # a builtin's generic entry is what the dynamic call reaches anyway, which a test of the value would
            # only add to: only its typed entries are worth telling it apart for
            targets = [target for target in targets if isinstance(target, int) or self.native_builtin(target, arguments, facts)]
            if not targets:
                return None
        if handler_of is not None:
            # every table the operand can be holds the target there, so the operand being a table tells it apart,
            # and the runtime's operator takes the rest; equal tables are equal without asking __eq
            guarded = facts.get(handler_of) != TAB or equality
            return Dispatch(tuple(targets), guarded, handler_of=handler_of)
        others = len(values) - len(targets)
        dispatch = Dispatch(tuple(targets), others > 0, others == 1 and valueflow.Primitive.NIL in values)
        # the branches telling targets apart each pass the arguments, which a trailing call's values can't be twice
        if dispatch.tested and (not closure or arguments.tail is not None):
            return None
        # a method found by the runtime's lookup, which an __index function can take, is still looked up
        if isinstance(op, ir.Call) and isinstance(op.target, ir.Method) and not closure \
                and facts.operation_facts[op.result].lookup:
            return None
        return dispatch

    @staticmethod
    def handler_operand(facts: FunctionFacts, op: ir.Compute[ir.Lowered]) -> Optional[ir.Value]:
        """The operand whose metatable an operator that may run a metamethod takes it from, when every table it can
        be is one the flow knows: the runtime takes the first's, as handler_arguments orders them, and the second's
        when the first isn't a table."""
        arguments = op.handler_arguments()
        if arguments is None or not facts.operation_facts[op.result].invokes:
            return None
        first, second = arguments.prefix[0], arguments.prefix[-1]
        operand = first if facts.get(first) & TAB else second if facts.get(second) & TAB else None
        if operand is None or facts.shape(operand).unknown:
            return None
        return operand

    def direct_target(self, value: valueflow.AbstractValue, arguments: ir.Arguments, facts: FunctionFacts,
                      closure: bool) -> Optional[int | str]:
        """What a call through value calls directly: a cart function by its native entry, when the arguments fit it
        and its captures can be read from the closure, or a builtin."""
        match value:
            case valueflow.Native(name) if name != "yield" and name in self.builtins:
                return name
            case valueflow.Fn(function):
                entry = self.native_functions.get(function)
                if entry is None or function in self.specialized or function in self.resumable \
                        or entry.captures and not closure or not self.numbers_fit(entry, arguments, facts):
                    return None
                return function
        return None

    def native_builtin(self, name: str, arguments: ir.Arguments, facts: FunctionFacts) -> bool:
        """Whether a call of the builtin with these arguments has an entry of its own, rather than the generic one."""
        if name in self.direct:
            return facts.direct_entry(name, arguments) is not None
        return name in NATIVE_BUILTINS and facts.fitting_entry(NATIVE_BUILTINS[name], arguments) is not None

    @staticmethod
    def numbers_fit(entry: "NativeEntry", arguments: ir.Arguments, facts: FunctionFacts) -> bool:
        """Whether every numeric parameter of a positional entry surely gets a number or its default."""
        if entry.layout != ArgumentLayout.POSITIONAL:
            return True
        count = facts.count(arguments.tail) if arguments.tail is not None else ResultCount(0)
        known = len(arguments.prefix) + (count.value or 0)
        types = facts.arguments(arguments, max(len(entry.params), len(arguments.prefix)))
        for i, t in enumerate(entry.params):
            if t != NUM:
                continue
            missing = i >= known if count.value is not None else i >= len(arguments.prefix)
            if missing and i < len(entry.params) - len(entry.defaults) or not missing and types[i] != NUM:
                return False
        return True

    def read_sites(self, sites: frozenset[int], chain: valueflow.AccessChain) -> Optional[frozenset[int]]:
        """The sites of the tables a read of these sites' tables can find its value in, theirs and those its chains of
        __index tables take it to, with their metatables, whose __index can send it elsewhere. None when one of those
        metatables can be what isn't a constructor's table, or an __index function gives what no table holds."""
        if chain.invokes:
            return None
        tables = sites | chain.redirected
        metatables = frozenset().union(*(self.flow.metatable(site) for site in tables)) - valueflow.NIL_VALUE
        if not all(isinstance(meta, valueflow.Table) for meta in metatables):
            return None
        return tables | frozenset(meta.site for meta in metatables if isinstance(meta, valueflow.Table))

    def entry_params(self, info: FunctionInfo, body: Body) -> tuple[int, ...]:
        parameters = self.type_summaries.functions[info.index].parameters(body)
        return parameters.types if parameters is not None else (ANY,) * len(info.params)

    def direct_body(self, function: int) -> Body:
        return Body.DIRECT if function in self.specialized else Body.GENERIC

    def defined_once(self) -> dict[str, FunctionInfo]:
        """Globals whose only assignment is a top-level `function name()`: they always hold that function, once
        it's defined."""
        assignments: dict[str, int] = {}

        for node in self.res.syntax.order:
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
        direct_calls = {node.func.name for node in self.res.syntax.order
                        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                        and isinstance(self.res.binding(node.func), GlobalRef)}
        return {name: info for name, info in defined.items() if name in direct_calls}

    def layout(self, keys: tuple[bytes, ...]) -> tuple[int, Layout]:
        """The number of the layout of tables built with these constructor keys, and where it keeps each key: one for
        every constructor of the same keys, in whatever order it names them."""
        arranged = self.arranged[keys]
        names = frozenset(keys)
        if names not in self.shapes:
            n = len(self.shapes)
            if n >= 0x7fff:
                raise CodegenError("too many table shapes", 0)
            self.shapes[names] = n
            kidx = [self.const_str(k) for k in arranged.keys]
            cap, slots = layout(kidx)
            index = [0] * cap
            for i, slot in enumerate(slots):
                index[slot] = i + 1
            self.layouts += [
                f"static const uint16_t LK{n}[] = {{{', '.join(map(str, kidx))}}};",
                f"static const uint8_t LI{n}[] = {{{', '.join(map(str, index))}}};",
                f"static const rt_layout LAYOUT{n} = {{{cap}, {n + 1}, {len(keys)}, {arranged.references()}, "
                f"{stored(arranged.elements).kind.c}, {stored(arranged.elements).counting.c}, "
                f"{{{', '.join(str(arranged.count(kind)) for kind in SlotKind)}}}, "
                f"{{{', '.join(str(arranged.uncounted(kind)) for kind in SlotKind)}}}, "
                f"{arranged.size_c()}, {arranged.handles_c()}, LK{n}, LI{n}}};",
            ]
        return self.shapes[names], arranged

    def elements_of(self, site: int) -> Elements:
        """What the array part of the tables a site builds keeps its elements as, in the lattice reads join: a keyed
        constructor's layout says, another constructor's own kind, and a table the runtime builds keeps values."""
        # a constructor without keys builds a table of no layout, so the keys it shares with every other says nothing
        keys = self.type_summaries.shape_keys.get(site, ())
        if keys:
            return self.arranged[keys].elements
        return self.element_kinds.get(site, Kept.of(SlotKind.BOXED))

    def elements_read(self, sites: frozenset[int]) -> Elements:
        """What a read of the array parts of the tables these sites build reads them as (slots.joined)."""
        found = self.sites_elements.get(sites)
        if found is None:
            found = self.sites_elements[sites] = joined([self.elements_of(site) for site in sites])
        return found

    def keeps_sizes(self, site: int) -> bool:
        """Whether the tables a constructor site builds keep the sizes Lua gives their parts (rt_keep_sizes). A
        folding cart's all do, as what it gives the compiler can become any site's tables."""
        return self.hosted is not None or self.flow.keeps_sizes(site)

    def array_kind(self, site: int) -> Kept:
        """What the array part of the tables a site builds keeps its elements as in memory (slots.stored)."""
        return stored(self.elements_of(site))

    def const_str(self, value: bytes) -> int:
        if len(value) == 1:
            return value[0]
        if value not in self.consts:
            self.consts[value] = CHAR_STRS + len(self.consts)
        return self.consts[value]

    def static_data(self, ctype: str, items: tuple[str, ...]) -> str:
        """The name of a file-scope constant array of `ctype` holding these C constant expressions."""
        return self.data.setdefault((ctype, items), f"D{len(self.data)}")

    def global_index(self, name: str) -> int:
        if name not in self.globals:
            self.globals[name] = len(self.globals)
        return self.globals[name]

    def global_of(self, key: bytes) -> int:
        """The index in G of the global a key of the global table names: a slot the _ENV table then reads it in too
        (env_support), which starts as the builtin or the glyph's value a name without one gives."""
        named = (name for name in (*self.globals, *GLYPH_GLOBALS) if p8scii.encode(name) == key)
        return self.global_index(next(named, ''.join(p8scii.CHARS[byte] for byte in key)))

    def global_written(self, name: str) -> bool:
        """Whether the cart can store into the global of a name: through _ENV by its own name, or by a key it
        computes."""
        return bool(self.flow.field(valueflow.GLOBALS, p8scii.encode(name)) | self.flow.string_writes(valueflow.GLOBALS))

    def is_builtin(self, name: str) -> bool:
        # a cart may define its own function under a builtin's name
        return name in self.builtins and name not in self.res.assigned_globals

    def builtin_symbol(self, name: str) -> str:
        if self.tostr_replaced and name in TOSTR_CONVERTING:
            self.converting.add(name)
            return f"tostr_{self.builtins[name]}"
        return self.builtins[name]

    def converting_definition(self, name: str) -> str:
        """The entry of a builtin that turns its first argument into text with the global tostr, which the cart
        can replace through _ENV."""
        symbol = self.builtins[name]
        assert "tostr" in self.globals, "the global tostr is replaced only through _ENV, which keeps it in a slot"
        return "\n".join([
            f"static void tostr_{symbol}(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {{",
            f"    if (nargs == 0) {{ {symbol}(out, nout, args, nargs); return; }}",
            "    rt_value passed[nargs];",
            "    memcpy(passed, args, nargs * sizeof(rt_value));",
            "    rt_value tostr = RT_NIL_V, text = RT_NIL_V;",
            f"    rt_store(&tostr, G[{self.globals['tostr']}]);",
            "    rt_call(&text, 1, tostr, args, 1);",
            "    rt_release(&tostr);",
            "    passed[0] = text;",
            f"    {symbol}(out, nout, passed, nargs);",
            "    rt_release(&text);",
            "}",
        ])

    @staticmethod
    def closure_handle(name: str) -> str:
        """The handle of the one closure of a function without upvalues, by the function's C name."""
        return f"CL_{name}"

    def frame_table(self, site: int, layout_keys: Optional[frozenset[bytes]], lent: frozenset[bytes]) -> FrameTable:
        """How a table of site counts references when built in a frame's storage."""
        key = (site, layout_keys, lent)
        found = self.frame_tables.get(key)
        if found is not None:
            return found
        # a table that comes to hold itself, through others or not, is taken to count until it's worked out
        self.frame_tables[key] = FrameTable.COUNTED
        found = self.frame_tables[key] = frame_table(self.flow, site, layout_keys, lent, self.releases_nothing,
                                                         self.keeps_sizes(site))
        return found

    def releases_nothing(self, value: valueflow.AbstractValue) -> bool:
        """Whether releasing a value does nothing: one never counted, or a table only ever built in its own frame's
        storage that holds nothing to release, whose tag has no counted bit."""
        if immortal(value, self.captured_functions, self.pinned, self.counted_texts):
            return True
        if not isinstance(value, valueflow.Table) or value.site not in self.own_frame_sites:
            return False
        allocate = self.own_frame_sites[value.site]
        keys = None if allocate.positional else frozenset(allocate.keys + allocate.grown)
        return self.frame_table(value.site, keys, frozenset()) == FrameTable.PLAIN

    def lendable(self, site: int, key: bytes) -> bool:
        """Whether a constructor of site can lend key a value something else keeps alive for the table's life."""
        return lendable(self.written_after_building, site, key)

    def builtin_wrapper(self, name: str) -> str:
        self.used_wrappers.add(name)
        return f"bw_{self.global_safe(name)}"

    @staticmethod
    def global_safe(name: str) -> str:
        return "".join(c if c.isalnum() or c == "_" else f"_{ord(c):x}" for c in name)

    def held(self, values: frozenset[valueflow.AbstractValue]) -> Held:
        """What a slot or an array part holding these values holds, its counting as the values' ownership says."""
        return Held(valueflow.kinds(values), self.slot_lifetimes.counts(values))

    def slot_tables(self, sites: frozenset[int], key: bytes) -> HeldTables:
        values = frozenset().union(*(self.flow.field(site, key) | self.flow.string_writes(site) for site in sites))
        return HeldTables.PINNABLE if Counts.UNCOUNTED in self.held(values).counts else HeldTables.COUNTED

    def function_bodies(self) -> list[tuple[FunctionInfo, ast.Block]]:
        bodies = []
        pending = [self.res.main]
        while pending:
            info = pending.pop()
            bodies.append((info, info.node.body if info.node is not None else self.chunk))
            pending.extend(info.children)
        return bodies

    def function_name(self, info: FunctionInfo) -> str:
        key = info.index
        if key not in self.function_names:
            base = info.node.name if info.node is not None and info.node.name else "anon"
            self.function_names[key] = f"f{len(self.function_names)}_{self.global_safe(base.replace('.', '_').replace(':', '_'))}"
        return self.function_names[key]

    def emitted_bodies(self) -> list[tuple[FunctionInfo, ir.Function[ir.Lowered], Body]]:
        emitted = []
        pending = [self.res.main]
        while pending:
            info = pending.pop()
            if info.index in self.unreached:
                # what it nests is only created by its body, so nothing reaches that either
                assert all(child.index in self.unreached for child in info.children)
                continue
            plan = self.allocations[info.index]
            # the native entry's body builds its result where the caller says; a specialized function's closure
            # entry has a body of its own, which builds it on the heap
            native = plan.caller or plan.normal
            if info.index in self.specialized:
                emitted += [(info, plan.normal, Body.GENERIC), (info, native, Body.DIRECT)]
            else:
                emitted.append((info, native, Body.GENERIC))
            pending.extend(info.children)
        return emitted

    def generate(self, entry_c_name: str) -> str:
        main_name = "cart_main"
        self.function_names[self.res.main.index] = main_name
        emitted = self.emitted_bodies()
        # a table built in a frame's storage is a pointer, which a table handle can't hold
        framed = frame_built(((info.index, function) for info, function, _ in emitted), self.direct_calls)
        self.framed = framed
        # the evaluator calls a folding cart's functions as it folds them, rather than the engine calling _init once
        once = [self.res.main.index] + ([self.init.index] if self.init is not None and self.hosted is None
                                        and self.init_runs_once else [])
        pinned = pinned_sites(self.lowered_functions, once, self.flow, framed)
        self.pinned = {site: handle for handle, site in enumerate(pinned)}
        # a string the cart makes as it runs with the text of one of its constants is that constant, which the runtime
        # pins, as it does every one-byte string (rt.c str_intern): only a made text no constant has is counted
        constants = constant_texts(function for _, function, _ in emitted)
        pinned_texts = sorted(text for text in self.flow.made_texts if len(text) != 1 and text in constants)
        self.counted_texts = frozenset(text for text in self.flow.made_texts if len(text) != 1 and text not in constants)
        self.lifetimes = Lifetimes(self.captured_functions, framed, self.pinned, self.counted_texts)
        # a table's site can build some in a frame's storage, but those never reach a table's slot or element but
        # in a frame holder, whose slots keep them boxed (codegen.frame_built)
        self.slot_lifetimes = Lifetimes(self.captured_functions, frozenset(), self.pinned, self.counted_texts)
        plans: dict[int, list[ir.Function[ir.Lowered]]] = {}
        for info, function, _ in emitted:
            plans.setdefault(info.index, []).append(function)
        self.own_frame_sites = own_frame_sites(plans)
        self.calling_into_arena = calling_into_arena(plans, self.effects.scans)
        shape_keys = self.type_summaries.shape_keys
        boxed = frozenset((site, name) for site, keys in shape_keys.items() if site in self.frame_holders for name in keys
                          if any(isinstance(value, valueflow.Table) and value.site in framed
                                 for value in self.flow.field(site, name) | self.flow.string_writes(site)))
        elements = {site: self.held(values) for site, values in valueflow.element_contents(self.flow).items()}
        # a table built in a frame's storage has no handle, so an array that may hold one keeps it as a value
        boxed_elements = frozenset(site for site in elements if site in self.frame_holders
                                   and any(isinstance(value, valueflow.Table) and value.site in framed
                                           for value in self.flow.elements(site)))
        contents = {site: tuple(map(self.held, values)) for site, values in self.slot_contents.items()}
        self.arranged = arrangements(shape_keys, contents, boxed, elements, boxed_elements)
        self.fields = FieldCode(self.layout, self.arranged.__getitem__, shape_keys, self.const_str, framed, self.kind_checks, self.global_of,
                                self.slot_tables)
        # only the tables compiled constructors build keep elements unboxed: the runtime builds its own boxed
        built = {op.source.expression for _, function, _ in emitted for block in function.blocks
                 for op in block.operations if isinstance(op, ir.Allocate)}
        self.element_kinds = {site: Kept.of(SlotKind.BOXED) if site in boxed_elements
                              else element_kind(elements.get(site, self.held(frozenset())))
                              for site in built}
        # every read of an element through a value of the same sites joins the same array parts
        self.sites_elements: dict[frozenset[int], Elements] = {}
        bodies = [FunctionEmitter(self, info, self.function_name(info), function, role).generate()
                  for info, function, role in emitted]
        # registered whether or not the code still loads them, as their strings were owned as pinned
        for text in pinned_texts:
            self.const_str(text)
        # before the constants are counted: the _ENV table names every global by a cart string
        env_lines = self.env_support() if self.uses_env else []
        # before the declarations are written: the entry code may need builtin wrappers too
        entry_lines = self.entry_points(entry_c_name, len(self.consts))

        out = ["// generated by lbw; do not edit", "#include <string.h>", "#include \"rt.h\"", "#include \"builtins.h\""] + [f"#include \"{h}\"" for h in self.extra_headers] + [""]
        consts = sorted(self.consts.items(), key=lambda kv: kv[1])
        out.append(f"static uint16_t K[{max(len(consts), 1)}];")
        out.append(f"static rt_value G[{max(len(self.globals), 1)}];")
        out.append("static rt_arena ARENA;")
        if self.in_coroutines:
            out.append("static rt_unwind** UNWIND;")
        if self.uses_env:
            # the global _ENV as a table, and the globals only ever named through it
            out.append("static rt_value ENV, ENV_REST;")
        out += self.layouts
        # by id, the tables of no layout taking id 0
        out.append(f"static const rt_layout* const LAYOUTS[] = {{{', '.join(['NULL'] + [f'&LAYOUT{n}' for n in range(len(self.shapes))])}}};")
        out += self.fields.declarations()
        out += [f"static const {ctype} D{i}[{len(items)}] = {{{', '.join(items)}}};"
                for i, ((ctype, items), _) in enumerate(self.data.items())]
        offsets = [0]
        for value, _ in consts:
            offsets.append(offsets[-1] + len(value))
        if offsets[-1] > 0xFFFF:
            raise CodegenError(f"the cart's strings take {offsets[-1]} bytes, more than K_OFFSETS can reach", 0)
        # one literal of every constant back to back, cut at each string only to read
        out.append("static const char K_BYTES[] =")
        out += [f"    {self.c_string(value)}" for value, _ in consts] or ['    ""']
        out[-1] += ";"
        out.append(f"static const uint16_t K_OFFSETS[{len(offsets)}] = {{{', '.join(map(str, offsets))}}};")
        # each pinned closure has its handle from when the cart starts, after the runtime's own
        closures = [*self.function_names.values(), *sorted(self.builtin_wrapper(n) for n in self.used_wrappers)] \
            + (["env_index", "env_newindex"] if self.uses_env else [])
        handles = [f"{self.closure_handle(name)} = RT_RUNTIME_CLOSURES" if i == 0 else self.closure_handle(name)
                   for i, name in enumerate(closures)]
        out.append(f"enum {{ {''.join(h + ', ' for h in handles)}CLOSURES_END }};")
        for info_id, name in self.function_names.items():
            if info_id in self.unreached:
                continue
            upvalues = self.function_infos[info_id].upvalues
            if upvalues:
                out.append(f"static const uint32_t {name}_boxed[] = {{{', '.join(boxed_words(upvalues))}}};")
            out.append(closure_signature(name) + ";")
            if info_id in self.native_functions:
                out.append(self.native_functions[info_id].signature(name) + ";")
        if self.unreached & self.function_names.keys():
            out.append(closure_signature(UNREACHABLE)
                       + ' { (void)self; (void)out; (void)nout; (void)args; (void)nargs; rt_error("called a function proven never called"); }')
        wrappers = [closure_signature(self.builtin_wrapper(name))
                    + f" {{ (void)self; {self.builtin_symbol(name)}(out, nout, args, nargs); }}"
                    for name in sorted(self.used_wrappers)]
        out += [self.converting_definition(name) for name in sorted(self.converting)]
        out += wrappers
        out.append("")
        for body in bodies:
            out.extend(body)
            out.append("")
        out.extend(env_lines)
        out.extend(entry_lines)
        return "\n".join(out) + "\n"

    def function_folder(self, builtins: Builtins, runtime: dict[str, BuiltinFunction], builtin_folder: Folder,
                        defined: dict[str, FunctionInfo]) -> tuple[CartFolder, dict[int, StartFold]]:
        """What folds calls of the cart's functions: those reading only their arguments, and those reading the
        globals the start of the cart gives constants for good too, or making console calls; and the calls at the
        start of _init worked out from what the globals hold there."""
        evaluator = builtins.evaluator
        # console calls are recorded in the evaluator, and made where the folded call was
        console = tuple(sorted(name for name in builtins.functions if recorded_console(name)))
        hosting = Builtins(runtime | {name: BuiltinFunction(f"lbw_console_{name}", builtins.functions[name].facts)
                                      for name in console}, {}, evaluator)
        folding_builtins = frozenset(name for name in runtime if foldable_builtin(name)) | frozenset(console)

        def folder(names: frozenset[str], anywhere: frozenset[str], seeds: tuple[tuple[str, Folded], ...]) -> CartFolder:
            readable = anywhere | frozenset(name for name, _ in seeds) | folding_builtins
            return CartFolder(evaluator, definitions(self.chunk, self.res, {n: defined[n] for n in names}),
                              lambda chunk: folding_cart(chunk, hosting, readable, console), seeds, console, anywhere)

        def constant(functions: CartFolder) -> Callable[[str, tuple[Folded, ...]], Optional[Evaluation]]:
            return lambda name, args: builtin_folder.fold(name, args) if self.is_builtin(name) \
                else functions.fold(name, args) if functions.folds(name) else None

        pure = pure_functions(self.res, defined, self.is_builtin)
        pure_folder = folder(pure, pure, ())
        candidates = invariant_candidates(self.chunk, self.res, pure, self.is_builtin)
        invariants = tuple(sorted(invariant_values(candidates, constant(pure_folder)).items(), key=lambda item: item[0]))
        foldable = foldable_functions(self.res, defined, self.is_builtin, frozenset(name for name, _ in invariants),
                                      Effects.CONSOLE)
        start = Start(self.chunk, self.res, defined, self.is_builtin,
                      start_functions(self.res, defined, self.is_builtin), constant(pure_folder), self.init_runs_once)
        starting = start_reached(start)
        seeds = start_seeds(start) if starting else {}
        if foldable == pure and not starting:
            return pure_folder, {}
        pure_folder.close()
        # what the pure functions gave stays true in a cart with more functions
        functions = replace(folder(foldable | starting, foldable, invariants + ordered_seeds(seeds)), folded=dict(pure_folder.folded))
        return functions, start_folds(replace(start, fold_constant=constant(functions)), functions, seeds)

    def env_support(self) -> list[str]:
        """The global _ENV: a table whose metamethods reach the globals' slots by name.

        The compiler resolved globals to slots, so _ENV maps each cart string that names one to its slot.
        Builtins the cart calls directly and global functions it calls without a lookup can be read but not
        replaced, since those calls wouldn't see the new value; names the cart never uses as globals live in
        a table of their own."""
        # print, printh and stop call the global tostr through its slot once the cart stores there by its name
        # (ValueFlow.tostr_replaced); until then a store by a computed key into it is refused as for any builtin the
        # compiled cart calls
        if self.tostr_replaced:
            self.global_index("tostr")
        for name in list(self.globals):
            self.const_str(p8scii.encode(name))
        index_key = self.const_str(b"__index")
        newindex_key = self.const_str(b"__newindex")
        entries = {}
        # a folding cart has only some of the cart's globals: any other would read as nil, which it may not be
        hosted = self.hosted

        def refused(name: str) -> bool:
            return hosted is not None and name not in hosted.readable
        for name, gi in self.globals.items():
            kind = "ENV_REFUSED" if refused(name) else "ENV_FIXED" if name in self.known_globals else "ENV_SLOT"
            entries[self.const_str(p8scii.encode(name))] = f"{{{kind}, {gi}}}"
        # names can be built at runtime (forlorn splits them out of strings), so every builtin is reachable
        builtins = sorted(n for n in self.builtins if n not in self.globals and self.is_builtin(n))
        for name in builtins:
            self.const_str(p8scii.encode(name))
        # the cart calls a header local's builtin through the local, so the global is the cart's to replace through
        # _ENV: once it does, the global is the replacement, kept with the names the cart never uses as globals
        replaceable = frozenset(name for name in builtins
                                if name in HEADER_LOCALS and name != "tostr" and self.global_written(name))
        for i, name in enumerate(builtins):
            kind = "ENV_HEADER" if name in replaceable else "ENV_BUILTIN"
            entries[self.const_str(p8scii.encode(name))] = "{ENV_REFUSED, 0}" if refused(name) else f"{{{kind}, {i}}}"
        # the glyph globals the cart never assigns are compiled as constants, but are on pico-8's _ENV all the same,
        # so an object whose __index is _ENV reads ⬅️ under a local _ENV
        glyphs = sorted(n for n in GLYPH_GLOBALS if n not in self.globals)
        for name in glyphs:
            self.const_str(p8scii.encode(name))
        for i, name in enumerate(glyphs):
            entries[self.const_str(p8scii.encode(name))] = "{ENV_REFUSED, 0}" if refused(name) else f"{{ENV_GLYPH, {i}}}"
        glyph_bits = [f"0x{GLYPH_GLOBALS[n] & 0xFFFFFFFF:08x}" for n in glyphs]
        unknown = '        rt_error("_ENV: a folded call reads %.*s", rt_str_len(args[1]), rt_str_data(args[1]));' \
            if self.hosted is not None else "        rt_rawget(&v, ENV_REST, args[1]);"
        wrappers = [self.builtin_wrapper(n) for n in builtins]
        lines = [
            "enum { ENV_NONE, ENV_SLOT, ENV_FIXED, ENV_BUILTIN, ENV_GLYPH, ENV_REFUSED"
            + (", ENV_HEADER" if replaceable else "") + " };",
            "typedef struct { uint8_t kind; uint16_t index; } env_name;",
            f"static const env_name ENV_NAMES[{CHAR_STRS + len(self.consts)}] = {{",
        ] + [f"    [{k}] = {v}," for k, v in sorted(entries.items())] + [
            "};",
            f"static const rt_fn ENV_BUILTIN_FN[{max(len(wrappers), 1)}] = {{{', '.join(wrappers) or 'NULL'}}};",
            f"static const uint16_t ENV_BUILTIN_CLOSURE[{max(len(wrappers), 1)}] = {{{', '.join(self.closure_handle(w) for w in wrappers) or '0'}}};",
            f"static const int32_t ENV_GLYPH_BITS[{max(len(glyph_bits), 1)}] = {{{', '.join(glyph_bits) or '0'}}};",
        ] + ([
            "// which header locals' globals the cart replaced, then held in ENV_REST",
            f"static bool ENV_REPLACED[{len(builtins)}];",
        ] if replaceable else []) + [
            "",
            "// cart strings are handles 0..RT_CHAR_STRS+K-1, so a key's handle finds its entry",
            "static env_name env_name_of(rt_value key) {",
            "    if (key.tag != RT_STR_PINNED || key.idx >= sizeof(ENV_NAMES) / sizeof(ENV_NAMES[0])) return (env_name){ENV_NONE, 0};",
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
        ] + ([
            "    if (n.kind == ENV_HEADER && ENV_REPLACED[n.index]) {",
            "        rt_rawget(&v, ENV_REST, args[1]);",
            "    } else if (n.kind == ENV_BUILTIN || n.kind == ENV_HEADER) {",
        ] if replaceable else [
            "    if (n.kind == ENV_BUILTIN) {",
        ]) + [
            "        rt_closure_static(&v, ENV_BUILTIN_FN[n.index], ENV_BUILTIN_CLOSURE[n.index]);",
            "    } else if (n.kind == ENV_GLYPH) {",
            "        v = RT_NUM_BITS(ENV_GLYPH_BITS[n.index]);",
            "    } else {",
            unknown,
            "    }",
            "    rt_return(out, nout, &v, 1);",
            "    rt_release(&v);",
            "}",
            "",
            closure_signature("env_newindex") + " {",
            "    env_name n = env_name_of(args[1]);",
            "    if (n.kind == ENV_FIXED || n.kind == ENV_BUILTIN || n.kind == ENV_GLYPH || n.kind == ENV_REFUSED) {",
            '        rt_error("_ENV: %.*s is called directly by the compiled cart and can\'t be replaced", rt_str_len(args[1]), rt_str_data(args[1]));',
            "    }",
            "    if (n.kind == ENV_SLOT) {",
            "        rt_store(&G[n.index], args[2]);",
            "    } else {",
        ] + (["        if (n.kind == ENV_HEADER) ENV_REPLACED[n.index] = true;"] if replaceable else []) + [
            "        rt_rawset(ENV_REST, args[1], args[2]);",
            "    }",
            "    rt_return(out, nout, NULL, 0);",
            "}",
            "",
            "// after a restart the runtime is fresh, so the old tables are already gone",
            "static void env_init(void) {",
            "    ENV_REST = rt_table_new(0, 0);",
        ] + (["    memset(ENV_REPLACED, 0, sizeof(ENV_REPLACED));"] if replaceable else []) + [
            "    ENV = rt_table_new(0, 0);",
            "    rt_value meta = rt_table_new(0, 2);",
            "    rt_value f = RT_NIL_V;",
            f"    rt_closure_static(&f, env_index, {self.closure_handle('env_index')});",
            f"    rt_rawset(meta, RT_CONST_STR({index_key}), f);",
            f"    rt_closure_static(&f, env_newindex, {self.closure_handle('env_newindex')});",
            f"    rt_rawset(meta, RT_CONST_STR({newindex_key}), f);",
            "    rt_release(&f);",
            "    rt_setmetatable(ENV, meta);",
            "    rt_release(&meta);",
            "    rt_register_env(ENV);",
            "}",
            "",
        ]
        return lines

    def entry_points(self, entry_c_name: str, nconsts: int) -> list[str]:
        # a cart that redefines a builtin reads the original first (`_pal = pal`), so the global starts as it;
        # built first, since naming a wrapper is what makes it one the reset below must clear
        seeding = [
            f"    rt_closure_static(&G[{gi}], {self.builtin_wrapper(name)}, {self.closure_handle(self.builtin_wrapper(name))});"
            for name, gi in sorted(self.globals.items(), key=lambda kv: kv[1]) if name in self.builtins
        ] + [
            # pico-8 starts the glyph globals at their buttons and patterns, and a cart may assign them
            f"    G[{gi}] = RT_NUM_BITS(0x{GLYPH_GLOBALS[name] & 0xFFFFFFFF:08x});"
            for name, gi in sorted(self.globals.items(), key=lambda kv: kv[1]) if name in GLYPH_GLOBALS
        ]
        lines = [
            "static void run_main(void) {",
            # a restarted cart runs again from nothing: the runtime was reset, so these point at freed objects
            "    memset(G, 0, sizeof(G));",
            f"    rt_register_cart_strs(K_BYTES, K_OFFSETS, {nconsts}, K);",
            "    rt_register_closures(CLOSURES_END);",
            f"    rt_register_tables(&TV, LAYOUTS, sizeof(LAYOUTS) / sizeof(LAYOUTS[0]), {len(self.pinned)});",
            "    rt_register_arena(&ARENA);",
        ] + (["    UNWIND = rt_unwind_head();"] if self.in_coroutines else []) \
            + (["    env_init();"] if self.uses_env else []) + seeding + [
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


def folding_cart(chunk: ast.Block, builtins: Builtins, readable: frozenset[str],
                 console: tuple[str, ...]) -> tuple[str, dict[str, int]]:
    """The C of a cart of the functions a cart's calls are folded with, and where each global is in it: its
    `console` functions record their calls by their index there."""
    names = tuple(sorted(target.name for stmt in chunk.stmts
                         if isinstance(stmt, ast.Assign) and isinstance(stmt.values[0], ast.Function)
                         for target in stmt.targets[:1] if isinstance(target, ast.Name)))
    cart = CartGen(chunk, resolve(chunk), builtins, [], "fold.lua", False, KindChecks.TRUSTED, Folding.BUILTINS,
                   Hosted(names, readable))
    recorders = [f"void lbw_console_{name}(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) "
                 f"{{ lbw_record({i}, args, nargs); rt_return(out, nout, NULL, 0); }}"
                 for i, name in enumerate(console)]
    prelude = ["#include \"rt.h\"", "void lbw_record(uint8_t which, const rt_value* args, uint16_t nargs);"] + recorders
    return "\n".join(prelude) + "\n" + cart.generate("lbw_fold_cart"), cart.globals


def generate(chunk: ast.Block, res: Resolution, builtins: Builtins, extra_headers: list[str],
             entry_c_name: str = "cart_exports", source_name: str = "cart.lua", test_hooks: bool = False,
             kind_checks: KindChecks = KindChecks.TRUSTED) -> str:
    return CartGen(chunk, res, builtins, extra_headers, source_name, test_hooks, kind_checks).generate(entry_c_name)
