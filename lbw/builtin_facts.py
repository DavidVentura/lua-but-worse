from dataclasses import dataclass
from enum import Enum
from typing import Optional

from .lattice import ANY, BOOL, FUN, NIL, NONE, NUM, STR, TAB, THREAD
from .results import ResultCount, VARYING


class Calls(Enum):
    NEVER = "never"
    # it compares values with ==, which can call __eq
    EQUALITY = "equality"
    # it starts a loop, which can call __pairs or __ipairs
    ITERATION = "iteration"
    # it turns its first argument into text with the global tostr, which the cart can replace through _ENV
    TOSTR = "tostr"
    ALWAYS = "always"


# the builtins pico-8 turns the first argument of into text with the global tostr, rather than the builtin itself
TOSTR_CONVERTING = frozenset({"print", "printh", "stop"})


class Retains(Enum):
    # neither keeps its arguments nor hands back anything reachable from them, and gives no table
    NOTHING = "nothing"
    # keeps nothing, and hands back only what the table in its first argument holds, read raw
    CONTENTS = "contents"
    EVERYTHING = "everything"


@dataclass(frozen=True)
class Numeric:
    """A builtin that takes numbers and gives one, which compiled code can call without boxing."""
    arity: int
    # the fix32.h function that computes it from fix32 bits, for those that have one
    fix32: Optional[str]


@dataclass(frozen=True)
class Builtin:
    results: ResultCount
    # what its results can hold whatever the arguments
    type: int
    retains: Retains
    # the next three are about the contents of the table in its first argument
    reads: bool
    writes: bool
    array_writes: bool
    # its results can be objects it made
    allocates: bool
    # it talks to the console or the runtime's own state, beyond the values it is passed
    external: bool
    suspends: bool
    calls: Calls
    numeric: Optional[Numeric]
    # some arguments make it raise an error, rather than give back
    fails: bool
    # what a call passing 0, 1, ... arguments gives, where it isn't `results`, which a call passing more gives
    fewer: tuple[ResultCount, ...] = ()
    # every table among its results is one the call makes
    fresh: bool = False

    def results_for(self, arity: ResultCount, fewest: int) -> ResultCount:
        """How many results a call passing `arity` arguments gives, which passes at least `fewest` where `arity`
        varies."""
        if arity.value is None:
            found = self.results
            for count in self.fewer[fewest:]:
                found = found.join(count)
            return found
        return self.fewer[arity.value] if arity.value < len(self.fewer) else self.results


def _math(arity: int, fix32: Optional[str]) -> Builtin:
    return Builtin(results=ResultCount(1), type=NUM, retains=Retains.NOTHING, reads=False, writes=False,
                   array_writes=False, allocates=False, external=False, suspends=False, calls=Calls.NEVER,
                   numeric=Numeric(arity, fix32), fails=False)


# The runtime's builtins (rt/builtins.h), as their implementations in rt/builtins.c and rt/rt.c behave. An engine
# API's functions take theirs from its header (codegen.api_functions).
BUILTINS = {
    "flr": _math(1, "fix32_flr"), "ceil": _math(1, "fix32_ceil"), "abs": _math(1, "fix32_abs"),
    "sgn": _math(1, "fix32_sign"), "sqrt": _math(1, "fix32_sqrt"), "sin": _math(1, "fix32_sin"),
    "cos": _math(1, "fix32_cos"), "min": _math(2, None), "max": _math(2, None), "mid": _math(3, None),
    "atan2": _math(2, None),
    "band": _math(2, "fix32_band"), "bor": _math(2, "fix32_bor"), "bxor": _math(2, "fix32_bxor"),
    "bnot": _math(1, "fix32_bnot"), "shl": _math(2, "fix32_shl"), "shr": _math(2, "fix32_shr"),
    "lshr": _math(2, "fix32_lshr"), "rotl": _math(2, "fix32_rotl"), "rotr": _math(2, "fix32_rotr"),

    # tonum gives nothing for what it can't convert
    "tonum": Builtin(results=VARYING, type=NUM | NIL, retains=Retains.NOTHING, reads=False, writes=False,
                     array_writes=False, allocates=False, external=False, suspends=False, calls=Calls.NEVER,
                     numeric=None, fails=False),
    # type() gives nothing, where type(nil) is "nil"
    "type": Builtin(results=ResultCount(1), type=STR, retains=Retains.NOTHING, reads=False, writes=False,
                    array_writes=False, allocates=False, external=False, suspends=False, calls=Calls.NEVER,
                    numeric=None, fails=False, fewer=(ResultCount(0),)),
    # rawequal and getmetatable fail for an argument the call doesn't pass, as Lua's do
    "rawequal": Builtin(results=ResultCount(1), type=BOOL, retains=Retains.NOTHING, reads=False, writes=False,
                        array_writes=False, allocates=False, external=False, suspends=False, calls=Calls.NEVER,
                        numeric=None, fails=True),
    # assert and select give back their own arguments
    "assert": Builtin(results=VARYING, type=ANY, retains=Retains.EVERYTHING, reads=False, writes=False,
                      array_writes=False, allocates=False, external=False, suspends=False, calls=Calls.NEVER,
                      numeric=None, fails=True),
    "select": Builtin(results=VARYING, type=ANY, retains=Retains.EVERYTHING, reads=False, writes=False,
                      array_writes=False, allocates=False, external=False, suspends=False, calls=Calls.NEVER,
                      numeric=None, fails=True),
    # an __eq handler it calls is handed both values, and can keep them
    "__internal_debug_assert_eq": Builtin(results=ResultCount(0), type=NONE, retains=Retains.EVERYTHING,
                                          reads=False, writes=False, array_writes=False, allocates=False,
                                          external=True, suspends=False, calls=Calls.EQUALITY, numeric=None, fails=True),
    "__internal_debug_tables_used": Builtin(results=ResultCount(1), type=NUM, retains=Retains.NOTHING, reads=False,
                                            writes=False, array_writes=False, allocates=False, external=True,
                                            suspends=False, calls=Calls.NEVER, numeric=None, fails=False),
    "__internal_debug_str_used": Builtin(results=ResultCount(1), type=NUM, retains=Retains.NOTHING, reads=False,
                                         writes=False, array_writes=False, allocates=False, external=True,
                                         suspends=False, calls=Calls.NEVER, numeric=None, fails=False),
    "__internal_debug_objects_used": Builtin(results=ResultCount(1), type=NUM, retains=Retains.NOTHING, reads=False,
                                             writes=False, array_writes=False, allocates=False, external=True,
                                             suspends=False, calls=Calls.NEVER, numeric=None, fails=False),

    # an __eq handler count calls is handed the elements and the value searched for, and can keep them
    "count": Builtin(results=VARYING, type=NUM | NIL, retains=Retains.EVERYTHING, reads=True, writes=False,
                     array_writes=False, allocates=False, external=False, suspends=False, calls=Calls.EQUALITY,
                     numeric=None, fails=True),
    "rawlen": Builtin(results=ResultCount(1), type=NUM, retains=Retains.NOTHING, reads=True, writes=False,
                      array_writes=False, allocates=False, external=False, suspends=False, calls=Calls.NEVER,
                      numeric=None, fails=True),
    "rawget": Builtin(results=ResultCount(1), type=ANY, retains=Retains.CONTENTS, reads=True, writes=False,
                      array_writes=False, allocates=False, external=False, suspends=False, calls=Calls.NEVER,
                      numeric=None, fails=True),
    # a metatable is a heap table, which the analyses must see as a foreign result
    "getmetatable": Builtin(results=ResultCount(1), type=TAB | NIL, retains=Retains.EVERYTHING, reads=True,
                            writes=False, array_writes=False, allocates=False, external=False, suspends=False,
                            calls=Calls.NEVER, numeric=None, fails=True),
    # next gives nothing past the last key, inext one nil past the last element
    "next": Builtin(results=VARYING, type=ANY, retains=Retains.CONTENTS, reads=True, writes=False,
                    array_writes=False, allocates=False, external=False, suspends=False, calls=Calls.NEVER,
                    numeric=None, fails=True),
    "unpack": Builtin(results=VARYING, type=ANY, retains=Retains.CONTENTS, reads=True, writes=False,
                      array_writes=False, allocates=False, external=False, suspends=False, calls=Calls.NEVER,
                      numeric=None, fails=True),
    "inext": Builtin(results=VARYING, type=ANY, retains=Retains.CONTENTS, reads=True, writes=False,
                     array_writes=False, allocates=False, external=False, suspends=False, calls=Calls.NEVER,
                     numeric=None, fails=True),

    "tostr": Builtin(results=ResultCount(1), type=STR, retains=Retains.NOTHING, reads=False, writes=False,
                     array_writes=False, allocates=True, external=False, suspends=False, calls=Calls.NEVER,
                     numeric=None, fails=False),
    # trace gives back a message that isn't text as it is
    "trace": Builtin(results=ResultCount(1), type=ANY, retains=Retains.EVERYTHING, reads=False, writes=False,
                     array_writes=False, allocates=True, external=False, suspends=False, calls=Calls.NEVER,
                     numeric=None, fails=False),
    "tostring": Builtin(results=ResultCount(1), type=STR, retains=Retains.NOTHING, reads=False, writes=False,
                        array_writes=False, allocates=True, external=False, suspends=False, calls=Calls.NEVER,
                        numeric=None, fails=False),
    "chr": Builtin(results=ResultCount(1), type=STR, retains=Retains.NOTHING, reads=False, writes=False,
                   array_writes=False, allocates=True, external=False, suspends=False, calls=Calls.NEVER,
                   numeric=None, fails=False),
    # the table split gives is on the heap, which the analyses must see as a foreign result; of anything but text or
    # a number it gives nothing
    "split": Builtin(results=VARYING, type=TAB | NIL, retains=Retains.EVERYTHING, reads=False, writes=False,
                     array_writes=False, allocates=True, external=False, suspends=False, calls=Calls.NEVER,
                     numeric=None, fails=False, fresh=True),
    # pack keeps its arguments in the table it gives
    "pack": Builtin(results=ResultCount(1), type=TAB, retains=Retains.EVERYTHING, reads=False, writes=False,
                    array_writes=False, allocates=True, external=False, suspends=False, calls=Calls.NEVER,
                    numeric=None, fails=False, fresh=True),
    # a coroutine keeps its body
    "cocreate": Builtin(results=ResultCount(1), type=THREAD, retains=Retains.EVERYTHING, reads=False, writes=False,
                        array_writes=False, allocates=True, external=False, suspends=False, calls=Calls.NEVER,
                        numeric=None, fails=True),
    # the iterator all gives keeps its table, and pairs and ipairs give back theirs
    "all": Builtin(results=ResultCount(1), type=FUN, retains=Retains.EVERYTHING, reads=False, writes=False,
                   array_writes=False, allocates=True, external=False, suspends=False, calls=Calls.NEVER,
                   numeric=None, fails=True),
    # pairs and ipairs look their table's metatable up for __pairs and __ipairs, and give three values either way,
    # but one for nil
    "pairs": Builtin(results=VARYING, type=ANY, retains=Retains.EVERYTHING, reads=True, writes=False,
                     array_writes=False, allocates=True, external=False, suspends=False, calls=Calls.ITERATION,
                     numeric=None, fails=True),
    "ipairs": Builtin(results=VARYING, type=ANY, retains=Retains.EVERYTHING, reads=True, writes=False,
                      array_writes=False, allocates=True, external=False, suspends=False, calls=Calls.ITERATION,
                      numeric=None, fails=True),
    # sub of something that is neither a string nor a number gives nothing, and ord gives one result per char
    "sub": Builtin(results=VARYING, type=STR | NIL, retains=Retains.NOTHING, reads=False, writes=False,
                   array_writes=False, allocates=True, external=False, suspends=False, calls=Calls.NEVER,
                   numeric=None, fails=False),
    "ord": Builtin(results=VARYING, type=NUM | NIL, retains=Retains.NOTHING, reads=False, writes=False,
                   array_writes=False, allocates=False, external=False, suspends=False, calls=Calls.NEVER,
                   numeric=None, fails=False),

    # add with no table gives nothing, and del and deli give nothing when there is nothing to remove
    "add": Builtin(results=VARYING, type=ANY, retains=Retains.EVERYTHING, reads=True, writes=True,
                   array_writes=True, allocates=False, external=False, suspends=False, calls=Calls.NEVER,
                   numeric=None, fails=True),
    # deli only moves the table's own elements, and gives the one it removed
    "deli": Builtin(results=VARYING, type=ANY, retains=Retains.CONTENTS, reads=True, writes=True,
                    array_writes=True, allocates=False, external=False, suspends=False, calls=Calls.NEVER,
                    numeric=None, fails=True),
    # an __eq handler del calls is handed the elements and the value searched for, and can keep them
    "del": Builtin(results=VARYING, type=ANY, retains=Retains.EVERYTHING, reads=True, writes=True,
                   array_writes=True, allocates=False, external=False, suspends=False, calls=Calls.EQUALITY,
                   numeric=None, fails=True),
    "rawset": Builtin(results=ResultCount(1), type=TAB, retains=Retains.EVERYTHING, reads=True, writes=True,
                      array_writes=True, allocates=False, external=False, suspends=False, calls=Calls.NEVER,
                      numeric=None, fails=True),
    "setmetatable": Builtin(results=ResultCount(1), type=TAB, retains=Retains.EVERYTHING, reads=True, writes=True,
                            array_writes=False, allocates=False, external=False, suspends=False, calls=Calls.NEVER,
                            numeric=None, fails=True),

    # yield hands its arguments to the resumer, and gives what the next resume passes
    "yield": Builtin(results=VARYING, type=ANY, retains=Retains.EVERYTHING, reads=False, writes=False,
                     array_writes=False, allocates=False, external=False, suspends=True, calls=Calls.NEVER,
                     numeric=None, fails=True),
    "foreach": Builtin(results=ResultCount(0), type=NONE, retains=Retains.EVERYTHING, reads=True, writes=False,
                       array_writes=False, allocates=False, external=False, suspends=False, calls=Calls.ALWAYS,
                       numeric=None, fails=True),
    # a resume that fails gives a message it makes
    "coresume": Builtin(results=VARYING, type=ANY, retains=Retains.EVERYTHING, reads=False, writes=False,
                        array_writes=False, allocates=True, external=False, suspends=False, calls=Calls.ALWAYS,
                        numeric=None, fails=True),
    "costatus": Builtin(results=ResultCount(1), type=STR, retains=Retains.NOTHING, reads=False, writes=False,
                        array_writes=False, allocates=True, external=False, suspends=False, calls=Calls.NEVER,
                        numeric=None, fails=True),

    "printh": Builtin(results=ResultCount(0), type=NONE, retains=Retains.NOTHING, reads=False, writes=False,
                      array_writes=False, allocates=False, external=True, suspends=False, calls=Calls.TOSTR,
                      numeric=None, fails=False),
    # the random number generator's state is the runtime's own
    "srand": Builtin(results=ResultCount(0), type=NONE, retains=Retains.NOTHING, reads=False, writes=False,
                     array_writes=False, allocates=False, external=True, suspends=False, calls=Calls.NEVER,
                     numeric=None, fails=False),
    # rnd picks an element of a table argument
    "rnd": Builtin(results=ResultCount(1), type=ANY, retains=Retains.CONTENTS, reads=True, writes=False,
                   array_writes=False, allocates=False, external=True, suspends=False, calls=Calls.NEVER,
                   numeric=None, fails=False),
}

def rnd_picks(argument: int) -> bool:
    # rnd of a table picks one of its elements, which can hold anything, and gives nothing for an empty table
    return bool(argument & TAB)


NUMERIC = {name: builtin.numeric for name, builtin in BUILTINS.items() if builtin.numeric is not None}
