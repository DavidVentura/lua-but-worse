"""PICO-8 16.16 fixed point arithmetic, bit-identical to the C runtime (fix32.c).

Used for numeric literals and constant folding: any result must match what fix32.c computes for the
same operation, otherwise compiling would change program behaviour.
"""
from dataclasses import dataclass
import math
from fractions import Fraction
from typing import Callable


def _wrap(value: int, bits: int) -> int:
    mask = (1 << bits) - 1
    value &= mask
    if value >> (bits - 1):
        value -= 1 << bits
    return value


@dataclass(frozen=True)
class Fix32:
    """A PICO-8 16.16 fixed point number, stored as its signed 32-bit representation."""
    bits: int

    def __post_init__(self) -> None:
        assert -(1 << 31) <= self.bits < (1 << 31), f"{self.bits} does not fit in 32 bits"

    @staticmethod
    def wrapping(value: int) -> 'Fix32':
        return Fix32(_wrap(value, 32))

    @property
    def integer(self) -> int:
        return self.bits >> 16

    @property
    def fraction(self) -> int:
        return self.bits & 0xFFFF


def decimal_bits(value: Fraction) -> int:
    # a minus sign negates the literal after it, so the magnitude is what gets truncated
    magnitude = math.floor(abs(value) * 65536)
    return -magnitude if value < 0 else magnitude


def literal(text: str) -> Fix32:
    """The value of a numeric literal token, as the runtime would have produced it."""
    lowered = text.lower()
    if lowered.startswith(('0x', '0b')):
        base, bits_per_digit = (16, 4) if lowered.startswith('0x') else (2, 1)
        integer_digits, _, frac_digits = lowered[2:].partition('.')
        # digits beyond the 16 fractional bits are truncated, like pico-8 does
        frac_digits = frac_digits[:16 // bits_per_digit]
        frac = int(frac_digits, base) << (16 - len(frac_digits) * bits_per_digit) if frac_digits else 0
        return Fix32.wrapping((int(integer_digits or '0', base) << 16) | frac)

    if '.' not in lowered:
        # integer literals keep only their low 16 bits as the integer part, like TINT's int16_t cast
        return Fix32(_wrap(int(lowered, 10), 16) << 16)

    # pico-8 truncates the exact decimal to 16.16, as the runtime's rt_parse_number does
    return Fix32.wrapping(decimal_bits(Fraction(lowered)))


def _floor(a: Fix32) -> Fix32:
    return Fix32(a.bits & ~0xFFFF)


def _mul(a: Fix32, b: Fix32) -> Fix32:
    return Fix32.wrapping((a.bits * b.bits) >> 16)


def _div(a: Fix32, b: Fix32) -> Fix32:
    if b.bits == 0x10000:
        return a
    if b.bits == 0:
        return Fix32(0x7FFFFFFF) if a.bits >= 0 else Fix32(_wrap(0x80000001, 32))
    numerator = a.bits * 0x10000
    # C integer division truncates towards zero, Python's // floors
    quotient = abs(numerator) // abs(b.bits)
    if (numerator < 0) != (b.bits < 0):
        quotient = -quotient
    # past either end it clamps, as fix32_div does
    return Fix32(_wrap(max(-0x7FFFFFFF, min(0x7FFFFFFF, quotient)), 32))


def _mod(a: Fix32, b: Fix32) -> Fix32:
    # pico-8 gives 0 for anything modulo 0
    if b.bits == 0:
        return Fix32.wrapping(0)
    # the remainder of the bits by the divisor's magnitude, from 0 up to it, as fix32_mod gives it; Python's % on a
    # positive divisor is that already
    return Fix32.wrapping(a.bits % abs(b.bits))


ARITHMETIC: dict[str, Callable[[Fix32, Fix32], Fix32]] = {
    '+': lambda a, b: Fix32.wrapping(a.bits + b.bits),
    '-': lambda a, b: Fix32.wrapping(a.bits - b.bits),
    '*': _mul,
    '/': _div,
    '%': _mod,
    '\\': lambda a, b: _floor(_div(a, b)),
}

def _shifted_left(a: Fix32, y: int) -> Fix32:
    return Fix32(0) if y >= 32 else Fix32.wrapping(a.bits << y)


def _shifted_right(a: Fix32, y: int) -> Fix32:
    return Fix32(0) if y >= 32 else Fix32.wrapping((a.bits & 0xFFFFFFFF) >> y)


# shift amounts are the integer part, and a negative amount shifts the other way, as fix32.h has them; >> is
# arithmetic and >>> logical
def _shl(a: Fix32, b: Fix32) -> Fix32:
    return _shifted_right(a, -b.integer) if b.integer < 0 else _shifted_left(a, b.integer)


def _lshr(a: Fix32, b: Fix32) -> Fix32:
    return _shifted_left(a, -b.integer) if b.integer < 0 else _shifted_right(a, b.integer)


def _shr(a: Fix32, b: Fix32) -> Fix32:
    if b.integer < 0:
        return _shifted_left(a, -b.integer)
    return Fix32(a.bits >> min(b.integer, 31))


def _rotl(a: Fix32, b: Fix32) -> Fix32:
    y = b.integer & 0x1F
    bits = a.bits & 0xFFFFFFFF
    return Fix32.wrapping(bits << y | bits >> ((32 - y) & 0x1F))


def _rotr(a: Fix32, b: Fix32) -> Fix32:
    y = b.integer & 0x1F
    bits = a.bits & 0xFFFFFFFF
    return Fix32.wrapping(bits >> y | bits << ((32 - y) & 0x1F))


BITWISE: dict[str, Callable[[Fix32, Fix32], Fix32]] = {
    '&': lambda a, b: Fix32(a.bits & b.bits),
    '|': lambda a, b: Fix32(a.bits | b.bits),
    '^^': lambda a, b: Fix32(a.bits ^ b.bits),
    '<<': _shl,
    '>>': _shr,
    '>>>': _lshr,
    '<<>': _rotl,
    '>><': _rotr,
}


def bitwise_not(a: Fix32) -> Fix32:
    return Fix32(~a.bits)


COMPARISON: dict[str, Callable[[Fix32, Fix32], bool]] = {
    '<': lambda a, b: a.bits < b.bits,
    '<=': lambda a, b: a.bits <= b.bits,
    '>': lambda a, b: a.bits > b.bits,
    '>=': lambda a, b: a.bits >= b.bits,
    '==': lambda a, b: a.bits == b.bits,
    '~=': lambda a, b: a.bits != b.bits,
    '!=': lambda a, b: a.bits != b.bits,
}


def negate(a: Fix32) -> Fix32:
    return Fix32.wrapping(-a.bits)


NUMBER_SPACE = b" \t\n\v\f\r"


def _digit(c: int, base: int) -> bool:
    text = chr(c).lower()
    return text in "0123456789abcdef" and int(text, 16) < base


def reads_as_number(text: bytes) -> bool:
    """Whether the runtime's rt_parse_number takes this text for a number (split and tonum)."""
    i, end = 0, len(text)
    while i < end and text[i] in NUMBER_SPACE:
        i += 1
    if i < end and text[i] in b"+-":
        i += 1
    base = 10
    if i + 1 < end and text[i] == ord("0") and text[i + 1] in b"xXbB":
        base = 16 if text[i + 1] in b"xX" else 2
        i += 2
    any_digit = False
    while i < end and _digit(text[i], base):
        any_digit, i = True, i + 1
    if i < end and text[i] == ord("."):
        i += 1
        while i < end and _digit(text[i], base):
            any_digit, i = True, i + 1
    if any_digit and base == 10 and i < end and text[i] in b"eE":
        i += 1
        if i < end and text[i] in b"+-":
            i += 1
        exponent = i
        while i < end and text[i] in b"0123456789":
            i += 1
        if i == exponent:
            return False
    while i < end and text[i] in NUMBER_SPACE:
        i += 1
    return any_digit and i == end
