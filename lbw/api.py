from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from enum import Enum, auto
from pathlib import Path


class ParseError(ValueError):
    pass


class TokenKind(Enum):
    IDENTIFIER = auto()
    NUMBER = auto()
    PUNCTUATION = auto()
    LITERAL = auto()
    NEWLINE = auto()


@dataclass(frozen=True)
class Token:
    kind: TokenKind
    text: str


@dataclass(frozen=True)
class Identifier:
    name: str


@dataclass(frozen=True)
class Number:
    value: Decimal


@dataclass(frozen=True)
class Invocation:
    name: str
    arguments: tuple["Argument", ...]


@dataclass(frozen=True)
class Alternatives:
    """Identifiers joined by |, as C flags are."""
    names: tuple[str, ...]


Argument = Identifier | Number | Invocation | Alternatives


@dataclass(frozen=True)
class Entry:
    arguments: tuple[Argument, ...]


def splice(source: str) -> str:
    result = []
    i = 0
    while i < len(source):
        if source[i:i + 2] == "\\\n":
            i += 2
            continue
        if source[i:i + 3] == "\\\r\n":
            i += 3
            continue
        result.append(source[i])
        i += 1
    return "".join(result)


def tokens(source: str) -> list[Token]:
    source = splice(source)
    result = []
    i = 0
    while i < len(source):
        ch = source[i]
        if ch == "\n":
            result.append(Token(TokenKind.NEWLINE, ch))
            i += 1
            continue
        if ch.isspace():
            i += 1
            continue
        if source[i:i + 2] == "//":
            while i < len(source) and source[i] != "\n":
                i += 1
            continue
        if source[i:i + 2] == "/*":
            end = source.find("*/", i + 2)
            if end < 0:
                raise ParseError("unterminated API comment")
            result.extend(Token(TokenKind.NEWLINE, "\n") for _ in range(source[i:end].count("\n")))
            i = end + 2
            continue
        if ch in ('"', "'"):
            start, quote = i, ch
            i += 1
            while i < len(source) and source[i] != quote:
                i += 2 if source[i] == "\\" else 1
            if i >= len(source):
                raise ParseError("unterminated API literal")
            i += 1
            result.append(Token(TokenKind.LITERAL, source[start:i]))
            continue
        if ch.isalpha() or ch == "_":
            start = i
            while i < len(source) and (source[i].isalnum() or source[i] == "_"):
                i += 1
            result.append(Token(TokenKind.IDENTIFIER, source[start:i]))
            continue
        if ch.isdigit() or ch == "." and i + 1 < len(source) and source[i + 1].isdigit():
            start = i
            while i < len(source) and (source[i].isalnum() or source[i] in "._"):
                i += 1
            result.append(Token(TokenKind.NUMBER, source[start:i]))
            continue
        result.append(Token(TokenKind.PUNCTUATION, ch))
        i += 1
    return result


def arguments(items: list[Token]) -> tuple[Argument, ...]:
    fields: list[Argument] = []
    current: list[Token] = []
    depth = 0
    for token in items:
        if token.text == "," and depth == 0:
            if not current:
                raise ParseError("empty API argument")
            fields.append(argument(current))
            current = []
            continue
        if token.text == "(":
            depth += 1
        elif token.text == ")":
            depth -= 1
            if depth < 0:
                raise ParseError("unbalanced API argument")
        current.append(token)
    if depth:
        raise ParseError("unbalanced API argument")
    if current:
        fields.append(argument(current))
    elif items:
        raise ParseError("empty API argument")
    return tuple(fields)


def argument(items: list[Token]) -> Argument:
    if len(items) == 1 and items[0].kind == TokenKind.IDENTIFIER:
        return Identifier(items[0].text)
    if len(items) == 1 and items[0].kind == TokenKind.NUMBER or len(items) == 2 and items[0].text in ("-", "+") and items[1].kind == TokenKind.NUMBER:
        try:
            number = Decimal("".join(t.text for t in items))
        except InvalidOperation as error:
            raise ParseError("invalid API number") from error
        if not number.is_finite():
            raise ParseError("non-finite API number")
        return Number(number)
    if len(items) >= 3 and len(items) % 2 == 1 and all(t.kind == TokenKind.IDENTIFIER for t in items[::2]) \
            and all(t.text == "|" for t in items[1::2]):
        return Alternatives(tuple(t.text for t in items[::2]))
    if len(items) >= 3 and items[0].kind == TokenKind.IDENTIFIER and items[1].text == "(" and items[-1].text == ")":
        return Invocation(items[0].text, arguments(items[2:-1]))
    raise ParseError("unsupported API argument")


def read_macro(header: Path, name: str) -> tuple[Entry, ...]:
    stream = tokens(header.read_text())
    start = None
    for i in range(len(stream) - 5):
        if [t.text for t in stream[i:i + 6]] == ["#", "define", name, "(", "X", ")"]:
            start = i + 6
            break
    if start is None:
        raise ParseError(f"{header} has no {name}(X) list")
    end = start
    while end < len(stream) and stream[end].kind != TokenKind.NEWLINE:
        end += 1
    result = []
    i = start
    while i < end:
        if stream[i].text != "X" or i + 1 >= end or stream[i + 1].text != "(":
            raise ParseError(f"{header}: expected X(...) in {name}")
        begin, depth = i + 2, 1
        i += 2
        while i < end and depth:
            if stream[i].text == "(":
                depth += 1
            elif stream[i].text == ")":
                depth -= 1
            i += 1
        if depth:
            raise ParseError(f"{header}: unterminated entry in {name}")
        result.append(Entry(arguments(stream[begin:i - 1])))
    return tuple(result)


def identifier(value: Argument) -> str:
    if not isinstance(value, Identifier):
        raise ParseError("API identifier expected")
    return value.name


def flags(value: Argument) -> tuple[str, ...]:
    """An identifier, or identifiers joined by |."""
    if isinstance(value, Identifier):
        return (value.name,)
    if not isinstance(value, Alternatives):
        raise ParseError("API identifier or identifiers joined by | expected")
    return value.names


def natural(value: Argument) -> int:
    if not isinstance(value, Number) or value.value < 0 or value.value != value.value.to_integral_value():
        raise ParseError("nonnegative API integer expected")
    return int(value.value)
