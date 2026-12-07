"""Lexer for the PICO-8 dialect of Lua.

Besides Lua 5.2 tokens this handles PICO-8's extra operators (!=, \\, ^^, >>>, <<>, >><, @, $, compound
assignment), P8SCII string escapes and `//` line comments. Non-ASCII characters are identifier characters,
as in pico-8: `⬅️` is a predefined global and `h.⧗drop` a field.
Every token records whether a line break precedes it: shorthand `if (c) stmt` / `while (c) stmt` and the
`?` print shorthand end at the end of their line.
"""
from dataclasses import dataclass
from enum import Enum, auto
from typing import Literal, Optional, Union

from . import p8scii


class Kind(Enum):
    NAME = auto()
    NUMBER = auto()
    STRING = auto()
    KEYWORD = auto()
    OP = auto()
    EOF = auto()


KEYWORDS = {
    "and", "break", "do", "else", "elseif", "end", "false", "for", "function", "goto", "if", "in",
    "local", "nil", "not", "or", "repeat", "return", "then", "true", "until", "while",
}

# longest first, so maximal munch is a simple prefix match
OPERATORS = sorted([
    "...", "..=", "..", ".",
    ">>>=", ">>>", "<<>=", "<<>", ">><=", ">><", "<<=", ">>=", "<<", ">>",
    "^^=", "^^", "==", "~=", "!=", "<=", ">=", "<", ">", "=",
    "+=", "-=", "*=", "/=", "\\=", "%=", "^=", "|=", "&=",
    "+", "-", "*", "/", "\\", "%", "^", "#", "&", "|", "~", "@", "$",
    "(", ")", "{", "}", "[", "]", ";", ":", "::", ",", "?",
], key=len, reverse=True)

# pico-8 predefines globals with these glyph names, holding button indices and fill patterns;
# names are stored without the emoji variation selector, see Lexer._token
# the glyphs' values as 16.16 bits: the buttons' numbers, and fill patterns whose fraction (0.5) is the bit that
# leaves the pattern's gaps transparent, as pico-8 has them
_TRANSPARENT_GAPS = 0x8000
GLYPH_GLOBALS = {
    **{glyph: button << 16 for glyph, button in {"⬅": 0, "➡": 1, "⬆": 2, "⬇": 3, "🅾": 4, "❎": 5}.items()},
    **{glyph: pattern << 16 | _TRANSPARENT_GAPS for glyph, pattern in {
        "█": 0, "▒": 0x5a5a, "🐱": 0x511f, "░": 0x7d7d, "✽": 0xb81d, "●": 0xf99f, "♥": 0x51bf,
        "☉": 0xb5bf, "웃": 0x999f, "⌂": 0xb11f, "😐": 0xa0e0, "♪": 0x9b3f, "◆": 0xb1bf, "…": 0xf5ff,
        "★": 0xb15f, "⧗": 0x1b1f, "ˇ": 0xf5bf, "∧": 0x7adf, "▤": 0x0f0f, "▥": 0x5555}.items()},
}
# the same by the P8SCII key a string or a field name has for them, as _ENV's keys are
GLYPH_KEYS = {p8scii.encode(glyph): value for glyph, value in GLYPH_GLOBALS.items()}

# P8SCII control characters produced by pico-8's extra string escapes
P8SCII_ESCAPES = {"*": 1, "#": 2, "-": 3, "|": 4, "+": 5, "^": 6}
LUA_ESCAPES = {"a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13, "\\": 92, '"': 34, "'": 39, "\n": 10}


@dataclass(frozen=True)
class TextToken:
    kind: Literal[Kind.NAME, Kind.NUMBER, Kind.KEYWORD, Kind.OP, Kind.EOF]
    value: str           # source text for numbers, empty at the end of the file
    line: int
    newline_before: bool


@dataclass(frozen=True)
class StringToken:
    value: bytes
    line: int
    newline_before: bool
    kind: Literal[Kind.STRING] = Kind.STRING


Token = Union[TextToken, StringToken]


class LexError(Exception):
    def __init__(self, message: str, line: int):
        super().__init__(f"line {line}: {message}")
        self.line = line


# str.isdigit() also takes digits outside ASCII, like the superscripts P8SCII writes control bytes with
def _is_digit(c: str) -> bool:
    return c != "" and "0" <= c <= "9"


def _is_name_start(c: str) -> bool:
    return c != "" and (c.isalpha() or c == "_" or ord(c) >= 128)


def _is_name_char(c: str) -> bool:
    return c != "" and (c.isalnum() or c == "_" or ord(c) >= 128)


class Lexer:
    def __init__(self, src: str):
        self.src = src
        self.pos = 0
        self.line = 1

    def tokens(self) -> list[Token]:
        out: list[Token] = []
        while True:
            newline = self._skip_space_and_comments()
            if self.pos >= len(self.src):
                out.append(TextToken(Kind.EOF, "", self.line, True))
                return out
            out.append(self._token(newline or not out))

    def _peek(self, offset: int = 0) -> str:
        i = self.pos + offset
        return self.src[i] if i < len(self.src) else ""

    def _skip_space_and_comments(self) -> bool:
        newline = False
        while self.pos < len(self.src):
            c = self.src[self.pos]
            if c == "\n":
                newline = True
                self.line += 1
                self.pos += 1
            elif c in " \t\r":
                self.pos += 1
            elif self.src.startswith("--", self.pos):
                self.pos += 2
                level = self._long_bracket_level()
                if level is not None:
                    self._long_bracket(level)
                else:
                    self._skip_line()
            elif self.src.startswith("//", self.pos):
                self._skip_line()
            else:
                break
        return newline

    def _skip_line(self) -> None:
        while self.pos < len(self.src) and self.src[self.pos] != "\n":
            self.pos += 1

    def _long_bracket_level(self) -> Optional[int]:
        """Level of a long bracket opening at pos ([[, [=[, ...), or None if there is none."""
        if self._peek() != "[":
            return None
        i = self.pos + 1
        while i < len(self.src) and self.src[i] == "=":
            i += 1
        if i < len(self.src) and self.src[i] == "[":
            return i - self.pos - 1
        return None

    def _long_bracket(self, level: int) -> str:
        start_line = self.line
        self.pos += level + 2
        # a newline directly after the opening bracket isn't part of the content
        if self._peek() == "\n":
            self.pos += 1
            self.line += 1
        close = "]" + "=" * level + "]"
        end = self.src.find(close, self.pos)
        if end < 0:
            raise LexError("unfinished long string or comment", start_line)
        content = self.src[self.pos:end]
        self.line += content.count("\n")
        self.pos = end + len(close)
        return content

    def _token(self, newline_before: bool) -> Token:
        c = self._peek()
        line = self.line

        if _is_name_start(c):
            start = self.pos
            while _is_name_char(self._peek()):
                self.pos += 1
            # `⬅️` and `⬅` are the same name: editors and fonts differ in whether they emit the selector
            word = self.src[start:self.pos].replace(p8scii.VARIATION_SELECTOR, "")
            # a name is also a table key, `t.⬅️` being `t["⬅️"]`, so it has to be P8SCII as strings are
            try:
                p8scii.encode(word)
            except ValueError as err:
                raise LexError(f"name has a character pico-8 can't represent: {err}", line)
            return TextToken(Kind.KEYWORD if word in KEYWORDS else Kind.NAME, word, line, newline_before)

        if _is_digit(c) or (c == "." and _is_digit(self._peek(1))):
            return TextToken(Kind.NUMBER, self._number(), line, newline_before)

        if c in "\"'":
            return StringToken(self._string(c), line, newline_before)

        level = self._long_bracket_level()
        if level is not None:
            try:
                return StringToken(p8scii.encode(self._long_bracket(level)), line, newline_before)
            except ValueError as err:
                raise LexError(f"string has a character pico-8 can't represent: {err}", line)

        for op in OPERATORS:
            if self.src.startswith(op, self.pos):
                self.pos += len(op)
                return TextToken(Kind.OP, op, line, newline_before)

        raise LexError(f"unexpected character {c!r}", line)

    def _number(self) -> str:
        start = self.pos
        if self.src.startswith(("0x", "0X"), self.pos):
            self.pos += 2
            while self._peek() in "0123456789abcdefABCDEF." and self._peek() != "":
                self.pos += 1
        elif self.src.startswith(("0b", "0B"), self.pos):
            self.pos += 2
            while self._peek() in "01." and self._peek() != "":
                self.pos += 1
        else:
            while _is_digit(self._peek()) or self._peek() == ".":
                # `1..2` is concatenation of two numbers, not a malformed number
                if self._peek() == "." and self._peek(1) == ".":
                    break
                self.pos += 1
            # no exponent: pico-8 reads `1e2` as the number 1 then the name `e2`, a syntax error, and `10end` and
            # `1else` as a number then a keyword
        text = self.src[start:self.pos]
        if text.count(".") > 1:
            raise LexError(f"malformed number {text!r}", self.line)
        return text

    def _string(self, quote: str) -> bytes:
        start_line = self.line
        self.pos += 1
        out = bytearray()
        while True:
            c = self._peek()
            if c == "":
                raise LexError("unfinished string", start_line)
            if c == quote:
                self.pos += 1
                return bytes(out)
            if c == "\n":
                raise LexError("unfinished string", start_line)
            if c != "\\":
                code, used = p8scii.code_at(self.src, self.pos)
                if code < 0:
                    raise LexError(f"string has a character pico-8 can't represent: {c!r} (U+{ord(c):04X})", self.line)
                out.append(code)
                self.pos += used
                continue

            self.pos += 1
            e = self._peek()
            if e in LUA_ESCAPES:
                out.append(LUA_ESCAPES[e])
                if e == "\n":
                    self.line += 1
                self.pos += 1
            elif e in P8SCII_ESCAPES:
                out.append(P8SCII_ESCAPES[e])
                self.pos += 1
            elif _is_digit(e):
                digits = ""
                while len(digits) < 3 and _is_digit(self._peek()):
                    digits += self._peek()
                    self.pos += 1
                value = int(digits)
                if value > 255:
                    raise LexError(f"decimal escape \\{digits} out of range", self.line)
                out.append(value)
            elif e == "x":
                hexdigits = self.src[self.pos + 1:self.pos + 3]
                if len(hexdigits) != 2 or any(h not in "0123456789abcdefABCDEF" for h in hexdigits):
                    raise LexError("malformed \\x escape", self.line)
                out.append(int(hexdigits, 16))
                self.pos += 3
            elif e == "z":
                self.pos += 1
                while self._peek() in " \t\r\n" and self._peek() != "":
                    if self._peek() == "\n":
                        self.line += 1
                    self.pos += 1
            else:
                raise LexError(f"invalid escape \\{e}", self.line)


def tokenize(src: str) -> list[Token]:
    return Lexer(src).tokens()
