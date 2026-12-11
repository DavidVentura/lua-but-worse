from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Optional

from .results import ResultCount

if TYPE_CHECKING:
    from .builtin_facts import Builtin
    from .codegen import DirectCall
    from .effect_facts import Effects
    from .valueflow import ValueFlow

NIL, FALSE, TRUE, NUM, STR, TAB, FUN, THREAD = (1 << i for i in range(8))
BOOL = FALSE | TRUE
ANY = NIL | BOOL | NUM | STR | TAB | FUN | THREAD
NONE = 0
# what holds no reference: values of these types need no counting when copied or dropped
SCALAR = NIL | BOOL | NUM
FALSY = NIL | FALSE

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
    | {"__index", "__newindex", "__pairs", "__ipairs"}
BITWISE = {"&", "|", "^^", "<<", ">>", ">>>", "<<>", ">><"}
COMPARISON = {"==", "~=", "!=", "<", "<=", ">", ">="}


def only(t: int, tags: int) -> bool:
    """Whether a type can only hold these tags, and has been seen holding something."""
    return t != NONE and t & ~tags == 0


def operator_metamethods(operator: str, arity: int) -> tuple[str, ...]:
    if operator in BITWISE or operator == "~":
        return ()
    return (UNARY_METAMETHODS if arity == 1 else OPERATOR_METAMETHODS).get(operator, ())


@dataclass(frozen=True)
class Shapes:
    sites: frozenset[int] = frozenset()
    unknown: bool = False

    def __or__(self, other: "Shapes") -> "Shapes":
        return Shapes(self.sites | other.sites, self.unknown or other.unknown)

    def single(self) -> Optional[int]:
        return next(iter(self.sites)) if not self.unknown and len(self.sites) == 1 else None


NO_SHAPES = Shapes()
ANY_SHAPE = Shapes(unknown=True)


@dataclass(frozen=True)
class Contents:
    types: int = NONE
    shapes: Shapes = NO_SHAPES

    def __or__(self, other: "Contents") -> "Contents":
        return Contents(self.types | other.types, self.shapes | other.shapes)


NO_CONTENTS = Contents()
ANY_CONTENTS = Contents(ANY, ANY_SHAPE)


class Body(Enum):
    GENERIC = "generic"
    DIRECT = "direct"


@dataclass(frozen=True)
class Parameters:
    types: tuple[int, ...]
    shapes: tuple[Shapes, ...]

    def precise(self) -> bool:
        return any(t != ANY for t in self.types) or any(not s.unknown for s in self.shapes)


@dataclass(frozen=True)
class FunctionRecord:
    # parameters over calls that name the function, including the constructors their tables come from
    direct: Optional[Parameters] = None
    # parameters over every call, through values too
    generic: Optional[Parameters] = None
    # the function can also be called through a value
    indirect: bool = False
    # the type and constructors of its first result
    result: Contents = ANY_CONTENTS
    effect: Optional['Effects'] = None
    result_count: Optional[ResultCount] = None
    counts: tuple[tuple[int, ResultCount], ...] = ()

    def parameters(self, body: Body) -> Optional[Parameters]:
        # a generic body is reached by calls through values too, so only a direct one can rely on what callers
        # that name it pass
        return self.generic if body == Body.GENERIC and self.indirect else self.direct


@dataclass
class TypeSummaries:
    """What reachable calls pass and return, projected from the solved control-flow graph."""
    functions: dict[int, FunctionRecord] = field(default_factory=dict)
    # global name -> what it can hold, for the cart's own globals (not its functions); others are ANY
    globals: dict[str, int] = field(default_factory=dict)
    # field name -> what reading it can give, whatever the table; None when something could write any field
    # with anything, which makes every field ANY
    fields: Optional[dict[str, int]] = field(default_factory=dict)
    # what writes with a computed key that could be a string can put in any field
    any_field: int = NONE
    # the metamethods the cart can define; without them operators can't run its code
    metamethods: frozenset[str] = frozenset()
    # constructor site -> its keys in slot order, for constructors of only constant string keys
    shape_keys: dict[int, tuple[bytes, ...]] = field(default_factory=dict)
    # builtin name -> the engine functions its calls can reach directly, from the API headers (codegen.DirectCall)
    direct: dict[str, tuple["DirectCall", ...]] = field(default_factory=dict)
    # builtin name -> what calling it does and gives (builtin_facts.Builtin), engine APIs' as their headers say
    facts: dict[str, "Builtin"] = field(default_factory=dict)
    # constructor site -> what its tables hold at keys other than constant strings: their elements
    elements: dict[int, Contents] = field(default_factory=dict)
    # whether some metatable's __index is a function, which then runs for a field a table lacks
    index_functions: bool = False
    # whether the global tostr can hold anything but the builtin, which print, printh and stop then call
    tostr_replaced: bool = False
    # the whole cart's value flow, which bounds what each value of each function can hold
    flow: Optional["ValueFlow"] = None

    def contents(self, shapes: Shapes) -> Contents:
        if self.fields is None or shapes.unknown:
            return ANY_CONTENTS
        result = NO_CONTENTS
        for site in shapes.sites:
            result |= self.elements.get(site, NO_CONTENTS)
        return result

    def field_type(self, name: str) -> int:
        return ANY if self.fields is None else self.fields.get(name, NIL) | self.any_field

    def may_call_index(self) -> bool:
        # fields are dropped when an __index function may answer a read, or when the cart uses _ENV, whose fields
        # (and so whether one was given an __index function) aren't tracked
        return self.fields is None or self.index_functions

    def may_define(self, *names: str) -> bool:
        return self.fields is None or any(n in self.metamethods for n in names)


def constant_type(value: bytes | int | bool | None) -> int:
    if value is None:
        return NIL
    if isinstance(value, bool):
        return TRUE if value else FALSE
    if isinstance(value, int):
        return NUM
    assert isinstance(value, bytes), value
    return STR
