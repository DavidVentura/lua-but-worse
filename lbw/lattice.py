from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from .effects import EffectSummaries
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


@dataclass(frozen=True)
class Entries:
    """The keys a table's writes use and the values they store, whatever the key."""
    keys: Contents = NO_CONTENTS
    values: Contents = NO_CONTENTS

    def __or__(self, other: "Entries") -> "Entries":
        return Entries(self.keys | other.keys, self.values | other.values)


NO_ENTRIES = Entries()
ANY_ENTRIES = Entries(ANY_CONTENTS, ANY_CONTENTS)


class Body(Enum):
    GENERIC = "generic"
    DIRECT = "direct"


@dataclass(frozen=True)
class Parameters:
    types: tuple[int, ...]
    shapes: tuple[Shapes, ...]

    def precise(self) -> bool:
        return any(t != ANY for t in self.types) or any(not s.unknown for s in self.shapes)


@dataclass
class TypeSummaries:
    """What calls to the cart's directly called functions pass and get back (infer_summaries)."""
    # id(FunctionInfo) -> each parameter's type, over the calls that name the function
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
    # constructor site -> its keys in slot order, for constructors of only constant string keys
    shape_keys: dict[int, tuple[bytes, ...]] = field(default_factory=dict)
    # constructor site -> field name -> what the constructor, and writes to the very table it built, store
    shape_fields: dict[int, dict[bytes, int]] = field(default_factory=dict)
    # field name -> what every other write with that name stores, whichever table it lands in
    loose_fields: dict[bytes, int] = field(default_factory=dict)
    # the tables loops copy fields into by computed key, which moves a field's value between tables of any shape
    copied_shapes: Shapes = NO_SHAPES
    # id(FunctionInfo) -> the constructors each parameter's tables come from, over the calls that name the function
    param_shapes: dict[int, list[Shapes]] = field(default_factory=dict)
    # id(FunctionInfo) -> the constructors its first result's tables come from
    result_shapes: dict[int, Shapes] = field(default_factory=dict)
    # id(FunctionInfo) of the functions that can also be called through a value, with anything
    indirect: frozenset[int] = frozenset()
    # builtin name -> the engine functions its calls can reach directly, from the API headers (codegen.DirectCall)
    direct: dict[str, tuple] = field(default_factory=dict)
    # constructor site -> what its tables hold at keys other than constant strings: their elements
    elements: dict[int, Contents] = field(default_factory=dict)
    # what writes that could land in any table put there as elements
    loose_elements: Contents = NO_CONTENTS
    # constructor site -> every write to its tables, whatever the key, for what pairs can give
    entries: dict[int, Entries] = field(default_factory=dict)
    # every write that could land in any table, whatever the key
    loose_entries: Entries = NO_ENTRIES
    # global name -> the constructors its tables come from, for the cart's own globals
    global_shapes: dict[str, Shapes] = field(default_factory=dict)
    # id(Var) of a local that closures capture and nothing reassigns -> what its declaration stores, which is
    # what every closure sees
    captured: dict[int, int] = field(default_factory=dict)
    captured_shapes: dict[int, Shapes] = field(default_factory=dict)
    # field name -> the constructors of the tables any write with that name stores, whichever table it lands in
    field_shapes: dict[str, Shapes] = field(default_factory=dict)
    # what writes with a computed key that could be a string can put in any field
    any_field_shapes: Shapes = NO_SHAPES
    # whether some metatable's __index is a function, which then runs for a field a table lacks
    index_functions: bool = False
    # id(FunctionInfo) -> each parameter's type and constructors over every call, through values too, which a
    # generic body of a function in indirect is reached by
    all_params: dict[int, list[int]] = field(default_factory=dict)
    all_param_shapes: dict[int, list[Shapes]] = field(default_factory=dict)
    # the whole cart's value flow, which bounds what each value of each function can hold
    flow: Optional["ValueFlow"] = None

    def field_shape(self, name: str) -> Shapes:
        if self.fields is None:
            return ANY_SHAPE
        return self.field_shapes.get(name, NO_SHAPES) | self.any_field_shapes

    def contents(self, shapes: Shapes) -> Contents:
        if self.fields is None or shapes.unknown:
            return ANY_CONTENTS
        result = self.loose_elements
        for site in shapes.sites:
            result |= self.elements.get(site, NO_CONTENTS)
        return result

    def entries_of(self, shapes: Shapes) -> Entries:
        if self.fields is None or shapes.unknown:
            return ANY_ENTRIES
        result = self.loose_entries
        for site in shapes.sites:
            result |= self.entries.get(site, NO_ENTRIES)
        return result

    def parameters(self, function: int, body: Body) -> Optional[Parameters]:
        # a generic body is reached by calls through values too, so only a direct one can rely on what callers
        # that name it pass
        if body == Body.GENERIC and function in self.indirect:
            if function not in self.all_params:
                return None
            return Parameters(tuple(self.all_params[function]), tuple(self.all_param_shapes[function]))
        if function not in self.params:
            return None
        return Parameters(tuple(self.params[function]), tuple(self.param_shapes[function]))

    def field_type(self, name: str) -> int:
        return ANY if self.fields is None else self.fields.get(name, NIL) | self.any_field

    def any_field_type(self) -> int:
        """What reading a string key that isn't known can give: any field, whatever its name."""
        if self.fields is None:
            return ANY
        result = NIL | self.any_field
        for t in self.fields.values():
            result |= t
        return result

    def any_field_shape(self) -> Shapes:
        if self.fields is None:
            return ANY_SHAPE
        result = self.any_field_shapes
        for shapes in self.field_shapes.values():
            result |= shapes
        return result

    def shape_field_type(self, site: int, name: bytes) -> int:
        if self.fields is None:
            return ANY
        t = self.shape_fields.get(site, {}).get(name, NONE) | self.loose_fields.get(name, NONE) | self.any_field
        if site in self.copied_shapes.sites or self.copied_shapes.unknown:
            t |= self.fields.get(name.decode('latin1'), NIL)
        # a nil field asks __index, which can give whatever the same field of any table holds
        if t & NIL:
            t |= self.field_type(name.decode('latin1'))
        return t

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
