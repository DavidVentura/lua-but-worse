import sys
sys.path.insert(0, ".")
import pytest
from lbw import fix32 as const_fold
from lbw.fix32 import Fix32


def parts(value: Fix32) -> tuple[int, int]:
    return (value.integer, value.fraction)


@pytest.mark.parametrize("text, expected", [
    ("5", (5, 0)),
    ("32767", (32767, 0)),
    ("32768", (-32768, 0)),
    ("65535", (-1, 0)),
    ("0x5f2c", (0x5f2c, 0)),
    ("0xffff", (-1, 0)),
    ("0x1e", (0x1e, 0)),
    ("0b101", (5, 0)),
    ("0x.8", (0, 0x8000)),
    ("0x0.7fff", (0, 0x7fff)),
    ("0b1.01", (1, 0x4000)),
    ("0x1.123456", (1, 0x1234)),
    (".5", (0, 0x8000)),
    ("1.5", (1, 0x8000)),
    ("32125.5", (32125, 0x8000)),
    # 0.1 * 65536 = 6553.6, truncated, as pico-8 reads it
    ("0.1", (0, 6553)),
    # 1.0001 * 65536 = 65542.5536, truncated
    ("1.0001", (1, 6)),
])
def test_literal(text, expected):
    assert parts(const_fold.literal(text)) == expected


def test_negate_wraps():
    assert parts(const_fold.negate(const_fold.literal("1.5"))) == (-2, 0x8000)
    assert parts(const_fold.negate(const_fold.literal("32768"))) == (-32768, 0)


@pytest.mark.parametrize("op, a, b, expected", [
    ("+", "32767", "1", (-32768, 0)),
    ("-", "0", "0.5", (-1, 0x8000)),
    ("*", "1.5", "2", (3, 0)),
    ("*", "200", "200", (-25536, 0)),
    ("/", "1", "2", (0, 0x8000)),
    ("/", "1", "3", (0, 0x5555)),
    ("/", "1", "0", (32767, 0xffff)),
    ("/", "7", "1", (7, 0)),
    ("%", "7", "5", (2, 0)),
    ("%", "7", "0", (0, 0)),
    ("\\", "11", "5", (2, 0)),
])
def test_arithmetic(op, a, b, expected):
    assert parts(const_fold.ARITHMETIC[op](const_fold.literal(a), const_fold.literal(b))) == expected


def test_division_rounds_towards_zero_like_c():
    minus_one = const_fold.negate(const_fold.literal("1"))
    assert parts(const_fold.ARITHMETIC["/"](minus_one, const_fold.literal("3"))) == (-1, 0xaaab)
    assert parts(const_fold.ARITHMETIC["/"](minus_one, const_fold.literal("0"))) == (-32768, 0x0001)


def test_comparison_uses_signed_16_16_order():
    minus_half = const_fold.negate(const_fold.literal("0.5"))
    assert const_fold.COMPARISON["<"](minus_half, const_fold.literal("0"))
    assert const_fold.COMPARISON[">="](const_fold.literal("1.5"), const_fold.literal("1.5"))
    assert not const_fold.COMPARISON["~="](const_fold.literal("0x.8"), const_fold.literal(".5"))


@pytest.mark.parametrize("text, expected", [
    (b"1", True), (b"-1.5", True), (b"+2", True), (b"0x1f", True), (b"0b101", True), (b".5", True),
    (b"\n 12 \t", True), (b"1e3", True), (b"1e-2", True), (b"0x1e", True),
    (b"", False), (b" ", False), (b"-", False), (b"1e", False), (b"0b2", False), (b"a", False), (b"1 2", False),
    (b"0x", False), (b"1.2.3", False),
])
def test_reads_as_number_agrees_with_rt_parse_number(text, expected):
    assert const_fold.reads_as_number(text) == expected


def test_division_by_a_whole_constant_matches_the_general_division(tmp_path):
    # carts divide by literals, which fix32_div does in 32 bits when the divisor is a whole number; the general
    # path, reached here through a divisor the compiler can't see, is the reference
    import subprocess
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    wholes = [*range(2, 18), 30, 100, 128, 1000, 32767]
    wholes += [-n for n in wholes] + [-32768]
    checks = "\n".join(
        f"    {{ const int32_t b = (int32_t)0x{(n << 16) & 0xffffffff:08x}u;"
        f" if (fix32_div(fix32_from_bits(a), fix32_from_bits(b)).bits != vdiv(a, b)"
        f" || fix32_mod(fix32_from_bits(a), fix32_from_bits(b)).bits != vmod(a, b)) return 1; }}"
        for n in wholes)
    source = tmp_path / "division.c"
    source.write_text(f"""#include "fix32.h"
__attribute__((noipa)) static int32_t vdiv(int32_t a, int32_t b) {{ return fix32_div(fix32_from_bits(a), fix32_from_bits(b)).bits; }}
__attribute__((noipa)) static int32_t vmod(int32_t a, int32_t b) {{ return fix32_mod(fix32_from_bits(a), fix32_from_bits(b)).bits; }}
static int check(int32_t a) {{
{checks}
    return 0;
}}
int main(void) {{
    const int32_t edges[] = {{0x7fffffff, (int32_t)0x80000000u, (int32_t)0x80000001u, 0x7fff0000, (int32_t)0x80010000u}};
    for (unsigned i = 0; i < sizeof(edges) / sizeof(edges[0]); i++) if (check(edges[i])) return 1;
    for (int32_t a = -0x30000; a <= 0x30000; a++) if (check(a)) return 1;
    uint32_t x = 2463534242u;
    for (int i = 0; i < 200000; i++) {{ x ^= x << 13; x ^= x >> 17; x ^= x << 5; if (check((int32_t)x)) return 1; }}
    return 0;
}}
""")
    binary = tmp_path / "division"
    subprocess.run(["gcc", "-O2", f"-I{root}", str(source), "-o", str(binary)], check=True)
    assert subprocess.run([str(binary)]).returncode == 0
