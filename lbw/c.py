from dataclasses import dataclass
from enum import Enum
from typing import Optional


class Type(Enum):
    VALUE = "rt_value"
    VALUES = "rt_value*"
    NUMBER = "int32_t"
    COUNTER = "int64_t"
    COUNT = "uint16_t"
    BOOLEAN = "bool"
    CLOSURE = "rt_closure*"
    BOX = "rt_box*"


@dataclass(frozen=True)
class Declaration:
    type: Type
    name: str
    extent: Optional[str] = None

    def render(self) -> str:
        suffix = f"[{self.extent}]" if self.extent is not None else ""
        return f"{self.type.value} {self.name}{suffix}"


class Locals:
    def __init__(self, frame: Optional[str]):
        self.frame = frame
        self.names: dict[str, str] = {}
        self.fields: list[Declaration] = []

    def reference(self, name: str) -> str:
        reference = f"{self.frame}->{name}" if self.frame else name
        self.names[reference] = name
        return reference

    def derived(self, reference: str, suffix: str) -> str:
        return self.reference(self.names[reference] + suffix)

    def raw(self, reference: str) -> str:
        return self.names[reference]

    def declare(self, type: Type, reference: str, initializer: Optional[str] = None) -> list[str]:
        declaration = Declaration(type, self.raw(reference))
        if self.frame:
            self.fields.append(declaration)
            return [f"{reference} = {initializer};"] if initializer is not None else []
        value = f" = {initializer}" if initializer is not None else ""
        return [declaration.render() + value + ";"]

    def array(self, reference: str, extent: str, values: Optional[tuple[str, ...]] = None) -> list[str]:
        declaration = Declaration(Type.VALUE, self.raw(reference), extent)
        if self.frame:
            self.fields.append(declaration)
            return [f"{reference}[{i}] = {value};" for i, value in enumerate(values or ())]
        value = " = {" + ", ".join(values) + "}" if values is not None else ""
        return [declaration.render() + value + ";"]
