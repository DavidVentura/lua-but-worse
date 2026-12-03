"""PICO-8 16.16 fixed point arithmetic, bit-identical to the C runtime (fix32.c).

Used for numeric literals and constant folding: any result must match what fix32.c computes for the
same operation, otherwise compiling would change program behaviour.
"""
import struct
from dataclasses import dataclass
from fractions import Fraction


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

    def __post_init__(self):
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


def _nearest_float32(exact: Fraction) -> Fraction:
    """Round like a C compiler parsing a float literal: to the nearest float32, ties to even.

    Going through a Python float first would round twice, which is wrong for some inputs,
    so the neighbours of that first guess are compared against the exact value.
    """
    assert exact >= 0, "literals are never negative, unary minus is a separate operation"
    guess = struct.unpack('<I', struct.pack('<f', float(exact)))[0]
    candidates = [b for b in (guess - 1, guess, guess + 1) if 0 <= b < 0x7F800000]

    def distance_then_odd(b: int) -> tuple[Fraction, int]:
        return (abs(Fraction(struct.unpack('<f', struct.pack('<I', b))[0]) - exact), b & 1)

    best = min(candidates, key=distance_then_odd)
    return Fraction(struct.unpack('<f', struct.pack('<I', best))[0])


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

    # fix32_from_float(<literal>f) truncates float32(literal) * 65536 towards zero
    scaled = _nearest_float32(Fraction(lowered)) * 65536
    truncated = int(scaled)
    assert truncated < (1 << 63), f"{text} overflows the int64_t conversion in fix32_from_float"
    return Fix32.wrapping(truncated)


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
    if a.bits == 0 or b.bits == 0:
        return a
    return Fix32.wrapping(a.bits - _mul(_floor(_div(a, b)), b).bits)


ARITHMETIC = {
    '+': lambda a, b: Fix32.wrapping(a.bits + b.bits),
    '-': lambda a, b: Fix32.wrapping(a.bits - b.bits),
    '*': _mul,
    '/': _div,
    '%': _mod,
    '\\': lambda a, b: _floor(_div(a, b)),
}

COMPARISON = {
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
