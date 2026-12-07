from dataclasses import dataclass, field
from enum import Enum
from typing import Optional

from .lattice import FALSE, FUN, NIL, NUM, STR, TAB, THREAD, TRUE


class KindChecks(Enum):
    """Whether generated code trusts the kinds the analysis proves, or tests each one it relies on (rt_check_kind)."""
    TRUSTED = "trusted"
    CHECKED = "checked"


def kinds(t: int) -> str:
    """The runtime's spelling of a set of the lattice's kinds."""
    names = {NIL: "RT_KIND_NIL", FALSE: "RT_KIND_FALSE", TRUE: "RT_KIND_TRUE", NUM: "RT_KIND_NUM", STR: "RT_KIND_STR",
             TAB: "RT_KIND_TAB", FUN: "RT_KIND_FUN", THREAD: "RT_KIND_THREAD"}
    return " | ".join(name for bit, name in names.items() if t & bit)


def closure_signature(name: str) -> str:
    return f"static void {name}(rt_closure* self, rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs)"


def argument_or_nil(index: int) -> str:
    return f"(nargs > {index} ? args[{index}] : RT_NIL_V)"


def arguments_from(base: int) -> tuple[str, str]:
    return f"(nargs > {base} ? args + {base} : NULL)", f"(nargs > {base} ? nargs - {base} : 0)"


class Type(Enum):
    VALUE = "rt_value"
    VALUES = "rt_value*"
    # an array part's elements of an unboxed kind
    ELEMENTS = "void*"
    NUMBER = "int32_t"
    COUNTER = "int64_t"
    COUNT = "uint16_t"
    # a handle as an unboxed slot or element keeps it
    HANDLE = "uint16_t"
    BOOLEAN = "bool"
    CLOSURE = "rt_closure*"
    BOX = "rt_box*"
    BUILDER = "rt_builder"


@dataclass(frozen=True)
class Declaration:
    type: Type
    name: str
    extent: Optional[str] = None

    def render(self) -> str:
        suffix = f"[{self.extent}]" if self.extent is not None else ""
        return f"{self.type.value} {self.name}{suffix}"


@dataclass
class ScratchRegion:
    path: tuple[int, ...]
    fields: list[Declaration] = field(default_factory=list)
    children: list["ScratchRegion"] = field(default_factory=list)

    def render(self) -> list[str]:
        nested = render_scratch(self.children)
        if not self.fields and not nested:
            return []
        members = [item.render() + ";" for item in self.fields] + nested
        return ["struct {"] + ["    " + line for line in members] + [f"}} s{self.path[-1]};"]


def render_scratch(regions: list[ScratchRegion]) -> list[str]:
    # Parent temporaries can survive a child's suspension; only sibling statement storage may overlap.
    members = [line for region in regions for line in region.render()]
    return ["union {"] + ["    " + line for line in members] + ["} scratch;"] if members else []


class Locals:
    def __init__(self, frame: Optional[str]):
        self.frame = frame
        self.names: dict[str, str] = {}
        self.fields: list[Declaration] = []
        self.scratch: list[ScratchRegion] = []
        self.active: list[ScratchRegion] = []
        self.regions: dict[str, ScratchRegion] = {}

    def reference(self, name: str) -> str:
        reference = f"{self.frame}->{name}" if self.frame else name
        self.names[reference] = name
        return reference

    def temporary(self, name: str) -> str:
        if not self.frame or not self.active:
            return self.reference(name)
        return self.scratch_reference(name, self.active[-1])

    def scratch_reference(self, name: str, region: ScratchRegion) -> str:
        path = ".".join(f"scratch.s{index}" for index in region.path)
        reference = f"{self.frame}->{path}.{name}"
        self.names[reference] = name
        self.regions[reference] = region
        return reference

    def begin_statement(self) -> None:
        if self.frame is None:
            return
        siblings = self.active[-1].children if self.active else self.scratch
        path = self.active[-1].path if self.active else ()
        region = ScratchRegion(path + (len(siblings),))
        siblings.append(region)
        self.active.append(region)

    def end_statement(self) -> None:
        if self.frame is not None:
            self.active.pop()

    def derived(self, reference: str, suffix: str) -> str:
        name = self.names[reference] + suffix
        if reference in self.regions:
            return self.scratch_reference(name, self.regions[reference])
        return self.reference(name)

    def raw(self, reference: str) -> str:
        return self.names[reference]

    def declare(self, type: Type, reference: str, initializer: Optional[str] = None) -> list[str]:
        declaration = Declaration(type, self.raw(reference))
        if self.frame:
            fields = self.regions[reference].fields if reference in self.regions else self.fields
            if declaration not in fields:
                fields.append(declaration)
            return [f"{reference} = {initializer};"] if initializer is not None else []
        value = f" = {initializer}" if initializer is not None else ""
        return [declaration.render() + value + ";"]

    def array(self, reference: str, extent: str, values: Optional[tuple[str, ...]] = None) -> list[str]:
        declaration = Declaration(Type.VALUE, self.raw(reference), extent)
        if self.frame:
            fields = self.regions[reference].fields if reference in self.regions else self.fields
            if declaration not in fields:
                fields.append(declaration)
            return [f"{reference}[{i}] = {value};" for i, value in enumerate(values or ())]
        value = " = {" + ", ".join(values) + "}" if values is not None else ""
        return [declaration.render() + value + ";"]
