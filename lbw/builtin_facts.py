from dataclasses import dataclass
from enum import Enum
from typing import Optional

from .lattice import ANY, FUN, NIL, NUM, TAB

UNKNOWN = -1


class Calls(Enum):
    NEVER = "never"
    # it compares values with ==, which can call __eq
    EQUALITY = "equality"
    # it starts a loop, which can call __pairs or __ipairs
    ITERATION = "iteration"
    ALWAYS = "always"


@dataclass(frozen=True)
class Builtin:
    results: int = UNKNOWN
    # what its results can hold whatever the arguments
    type: int = ANY
    # false for builtins that neither keep their arguments nor hand back anything reachable from them
    retains: bool = True
    reads: bool = False
    writes: bool = False
    array_writes: bool = False
    allocates: bool = False
    external: bool = False
    suspends: bool = False
    calls: Calls = Calls.NEVER
    arity: Optional[int] = None
    fix32: Optional[str] = None


def _math(arity: int, fix32: Optional[str] = None) -> Builtin:
    return Builtin(results=1, type=NUM, retains=False, arity=arity, fix32=fix32)


def _console(results: int = UNKNOWN, type: int = ANY) -> Builtin:
    return Builtin(results=results, type=type, external=True)


_READS = Builtin(reads=True)
_ALLOCATES = Builtin(reads=True, allocates=True)
_WRITES = Builtin(reads=True, writes=True, array_writes=True)
_CALLS = Builtin(external=True, calls=Calls.ALWAYS)

BUILTINS = {
    "flr": _math(1, "fix32_flr"), "ceil": _math(1, "fix32_ceil"), "abs": _math(1, "fix32_abs"),
    "sgn": _math(1, "fix32_sign"), "sqrt": _math(1, "fix32_sqrt"), "sin": _math(1, "fix32_sin"),
    "cos": _math(1, "fix32_cos"), "min": _math(2), "max": _math(2), "mid": _math(3), "atan2": _math(2),
    "band": _math(2, "fix32_band"), "bor": _math(2, "fix32_bor"), "bxor": _math(2, "fix32_bxor"),
    "bnot": _math(1, "fix32_bnot"), "shl": _math(2, "fix32_shl"), "shr": _math(2, "fix32_shr"),
    "lshr": _math(2, "fix32_lshr"), "rotl": _math(2, "fix32_rotl"), "rotr": _math(2, "fix32_rotr"),

    # tonum gives nothing for what it can't convert
    "tonum": Builtin(retains=False),
    "type": Builtin(results=1, retains=False),
    "rawequal": Builtin(results=1, retains=False),
    "assert": Builtin(),
    "select": Builtin(),
    "__internal_debug_assert_eq": Builtin(),

    "count": Builtin(results=1, type=NUM, reads=True, calls=Calls.EQUALITY),
    "rawlen": Builtin(results=1, retains=False, reads=True),
    "rawget": Builtin(results=1, reads=True),
    "getmetatable": Builtin(results=1, reads=True),
    "next": _READS,
    "unpack": _READS,
    "inext": _READS,

    "tostr": Builtin(results=1, retains=False, reads=True, allocates=True),
    "tostring": Builtin(results=1, reads=True, allocates=True),
    "chr": Builtin(results=1, reads=True, allocates=True),
    "split": Builtin(results=1, reads=True, allocates=True),
    "pack": Builtin(results=1, reads=True, allocates=True),
    "cocreate": Builtin(results=1, reads=True, allocates=True),
    "all": Builtin(results=1, type=FUN, reads=True, allocates=True, calls=Calls.ITERATION),
    "pairs": Builtin(reads=True, allocates=True, calls=Calls.ITERATION),
    "ipairs": Builtin(reads=True, allocates=True, calls=Calls.ITERATION),
    # sub of something that is neither a string nor a number gives nothing, and ord gives one result per char
    "sub": _ALLOCATES,
    "ord": _ALLOCATES,

    # add with no table gives nothing, and del and deli give nothing when there is nothing to remove
    "add": _WRITES,
    "deli": _WRITES,
    "del": Builtin(reads=True, writes=True, array_writes=True, calls=Calls.EQUALITY),
    "rawset": Builtin(results=1, reads=True, writes=True, array_writes=True),
    "setmetatable": Builtin(results=1, reads=True, writes=True),

    "yield": Builtin(suspends=True),
    "foreach": _CALLS,
    "menuitem": _CALLS,
    "load": _CALLS,
    "run": _CALLS,
    "extcmd": _CALLS,
    "coresume": Builtin(external=True, suspends=True, calls=Calls.ALWAYS),
    "flip": Builtin(external=True, suspends=True, calls=Calls.ALWAYS),

    "print": Builtin(retains=False, external=True),
    "printh": Builtin(retains=False, external=True),
    # rnd picks an element of a table argument
    "rnd": Builtin(reads=True, external=True),
    "costatus": _console(1),
    "btn": _console(1),
    "btnp": _console(1),
    "mget": _console(1, NUM),
    "pget": _console(1, NUM),
    "sget": _console(1, NUM),
    "fget": _console(1),
    "stat": _console(1),
    "time": _console(1, NUM),
    "t": _console(1, NUM),
    "dget": _console(1, NUM),
    "cartdata": _console(1),
    # peek with a count gives that many values
    "peek": _console(type=NUM),
    "peek2": _console(type=NUM),
    "peek4": _console(type=NUM),
    "sfx": _console(0, NIL),
    "spr": _console(0, NIL),
    "pal": _console(0, NIL),
    **{name: _console() for name in (
        "srand", "__internal_debug_tables_used", "__internal_debug_str_used",
        "camera", "circ", "circfill", "clip", "cls", "color", "cstore", "cursor", "dset", "fillp", "fset",
        "line", "ls", "map", "memcpy", "memset", "mset", "music", "oval", "ovalfill", "palt", "poke", "poke2",
        "poke4", "pset", "rect", "rectfill", "reload", "reset", "rrect", "rrectfill", "sset", "sspr", "tline",
    )},
}

def rnd_picks(argument: int) -> bool:
    # rnd of a table picks one of its elements, which can hold anything, and gives nothing for an empty table
    return bool(argument & TAB)


NUMERIC = {name: builtin for name, builtin in BUILTINS.items() if builtin.arity is not None}


def fixed_results(name: str) -> int:
    builtin = BUILTINS.get(name)
    return UNKNOWN if builtin is None else builtin.results
