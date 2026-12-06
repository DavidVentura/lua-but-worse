"""P8SCII, pico-8's character set, and the unicode the .p8 format writes for it.

Strings are P8SCII bytes at runtime: `#"⬅️"` is 1, and print draws each byte's glyph. The runtime's printh has
the same table in C (rt/builtins.c); tests/test_lbw_p8scii.py keeps the two in step.
"""
from functools import cache

# the unicode for each code; the arrows and the o/x buttons carry a variation selector in .p8 files
CHARS: list[str] = (
    ["\0", "¹", "²", "³", "⁴", "⁵", "⁶", "⁷", "⁸", "\t", "\n", "ᵇ", "ᶜ", "\r", "ᵉ", "ᶠ"]
    + list("▮■□⁙⁘‖◀▶「」¥•、。゛゜")
    + [chr(c) for c in range(0x20, 0x7F)] + ["○"]
    + ["█", "▒", "🐱", "⬇️", "░", "✽", "●", "♥", "☉", "웃", "⌂", "⬅️", "😐", "♪", "🅾️", "◆", "…", "➡️", "★",
       "⧗", "⬆️", "ˇ", "∧", "❎", "▤", "▥"]
    + list("あいうえおかきくけこさしすせそたちつてとなにぬねのはひふへほまみむめもやゆよらりるれろわをんっゃゅょ")
    + list("アイウエオカキクケコサシスセソタチツテトナニヌネノハヒフヘホマミムメモヤユヨラリルレロワヲンッャュョ")
    + ["◜", "◝"]
)
assert len(CHARS) == 256

VARIATION_SELECTOR = "️"
# each code's text, also without the variation selector, which editors and pastes often drop
_CODES: dict[str, int] = {}
for _code, _text in enumerate(CHARS):
    _CODES[_text] = _code
    _CODES.setdefault(_text.removesuffix(VARIATION_SELECTOR), _code)


def code_at(text: str, pos: int) -> tuple[int, int]:
    """The P8SCII code of the character at `pos` and how many unicode characters it took, or (-1, 1)."""
    pair = text[pos:pos + 2]
    if len(pair) == 2 and pair in _CODES:
        return _CODES[pair], 2
    return _CODES.get(text[pos], -1), 1


# the analyses encode the same names of globals and fields at every operation that may touch them
@cache
def encode(text: str) -> bytes:
    """`text` as P8SCII; raises ValueError naming the first character pico-8 can't represent."""
    out = bytearray()
    pos = 0
    while pos < len(text):
        code, used = code_at(text, pos)
        if code < 0:
            raise ValueError(f"{text[pos]!r} (U+{ord(text[pos]):04X}) has no P8SCII code")
        out.append(code)
        pos += used
    return bytes(out)
