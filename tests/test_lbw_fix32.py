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
    # pico-8 takes the remainder by the divisor's magnitude, never below 0
    ("%", "5.5", "-2", (1, 0x8000)),
    ("%", "-5.5", "-2", (0, 0x8000)),
    ("%", "-1", "3", (2, 0)),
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


@pytest.mark.parametrize("machine", ["", "-m32"])
def test_division_in_32_bits_matches_a_64_bit_division(tmp_path, machine):
    # fix32_div divides in 32 bits where the cpu has no 64-bit division (fix32_udiv_clamped); the reference divides
    # in 64 bits. Every divisor near 0 for dividends at the edges and the other way round, then random pairs shaped
    # like carts' divisors: any bits, whole numbers, fractions under 1.0, and small magnitudes.
    import subprocess
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    probe = tmp_path / "probe.c"
    probe.write_text("int main(void) { return 0; }\n")
    if machine and subprocess.run(["gcc", machine, str(probe), "-o", str(tmp_path / "probe")]).returncode != 0:
        pytest.skip(f"gcc can't build {machine}")
    source = tmp_path / "division.c"
    source.write_text("""#include "fix32.h"
static int32_t ref_div(int32_t a, int32_t b) {
    if (b == 0x10000) return a;
    if (b == 0) return a >= 0 ? 0x7fffffff : (int32_t)0x80000001u;
    int64_t r = (int64_t)a * 0x10000 / b;
    return r > 0x7fffffff ? 0x7fffffff : r < -0x7fffffff ? (int32_t)0x80000001u : (int32_t)r;
}
// pico-8's: the bits' remainder by the divisor's magnitude, from 0 up to it
static int32_t ref_mod(int32_t a, int32_t b) {
    if (b == 0) return 0;
    int64_t m = b < 0 ? -(int64_t)b : b, r = a % m;
    return (int32_t)(r < 0 ? r + m : r);
}
__attribute__((noipa)) static uint32_t vudiv(uint32_t a, uint32_t b) { return fix32_udiv_clamped(a, b); }
__attribute__((noipa)) static int32_t vdiv(int32_t a, int32_t b) { return fix32_div(fix32_from_bits(a), fix32_from_bits(b)).bits; }
__attribute__((noipa)) static int32_t vfdiv(int32_t a, int32_t b) { return fix32_fdiv(fix32_from_bits(a), fix32_from_bits(b)).bits; }
__attribute__((noipa)) static int32_t vmod(int32_t a, int32_t b) { return fix32_mod(fix32_from_bits(a), fix32_from_bits(b)).bits; }
static int check(int32_t a, int32_t b) {
    uint32_t ua = a < 0 ? -(uint32_t)a : (uint32_t)a, ub = b < 0 ? -(uint32_t)b : (uint32_t)b;
    if (ub != 0) {
        uint64_t q = ((uint64_t)ua << 16) / ub;
        if (vudiv(ua, ub) != (q > 0x7fffffff ? 0x7fffffff : q)) return 1;
    }
    int32_t d = ref_div(a, b);
    return vdiv(a, b) != d || vfdiv(a, b) != (d & ~0xFFFF) || vmod(a, b) != ref_mod(a, b);
}
int main(void) {
    const int32_t edges[] = {0, 1, -1, 0x10000, -0x10000, 0x7fffffff, (int32_t)0x80000000u, (int32_t)0x80000001u,
        0x7fff0000, (int32_t)0x80010000u, 0xffff, -0xffff, 0x10001, -0x10001, 0x8000, 0x12345678, -0x12345678,
        0x40000000, (int32_t)0xc0000000u, 0x7ffe1234};
    for (unsigned i = 0; i < sizeof(edges) / sizeof(edges[0]); i++)
        for (int32_t n = -0x40000; n <= 0x40000; n++)
            if (check(edges[i], n) || check(n, edges[i])) return 1;
    uint64_t x = 0x9E3779B97F4A7C15ull;
    for (int i = 0; i < 10000000; i++) {
        x ^= x << 13; x ^= x >> 7; x ^= x << 17;
        int32_t a = (int32_t)x, b = (int32_t)(x >> 32);
        switch (i & 3) {
        case 1: b &= ~0xFFFF; break;
        case 2: b &= 0x1FFFF; if (x & (1u << 20)) b = -b; break;
        case 3: a >>= (x >> 40) & 31; b >>= (x >> 48) & 31; break;
        }
        if (check(a, b)) return 1;
    }
    return 0;
}
""")
    binary = tmp_path / "division"
    subprocess.run(["gcc", *([machine] if machine else []), "-O2", f"-I{root}", str(source), "-o", str(binary)],
                   check=True)
    assert subprocess.run([str(binary)]).returncode == 0


# what pico-8 0.2.7 gives (checked with pico8 -x): a shift takes the integer part of its amount, a negative amount
# shifts the other way, 32 or more shifts everything out, and rotates take the amount modulo 32
@pytest.mark.parametrize("operator, a, b, expected", [
    ("&", 0x12345678, 0x00ff00ff, 0x00340078),
    ("|", 0x12345678, -0x10000, -0x0000a988),
    ("^^", 0x12345678, 0x7fffffff, 0x6dcba987),
    ("<<", 0x10000, 0xf0000, -0x80000000),
    ("<<", 0x10000, 0x100000, 0),
    ("<<", 0x10000, 0x18000, 0x20000),
    ("<<", -0x10000, -0x10000, 0x7fff8000),
    ("<<", -0x10000, -0x80000000, 0),
    (">>", -0x10000, 0x10000, -0x8000),
    (">>", -0x10000, 0x280000, -1),
    (">>", 0x40000000, -0x10000, -0x80000000),
    (">>", 0x40000000, -0x18000, 0),
    (">>>", -0x10000, 0x10000, 0x7fff8000),
    (">>>", -0x10000, 0x200000, 0),
    (">>>", 0x10000, -0x20000, 0x40000),
    ("<<>", -0x7fffffff, 0x10000, 0x00000003),
    ("<<>", -0x7fffffff, 0x210000, 0x00000003),
    ("<<>", -0x7fffffff, -0x10000, -0x40000000),
    ("<<>", 0x12345678, 0x200000, 0x12345678),
    (">><", 0x00000003, 0x10000, -0x7fffffff),
    (">><", 0x00000003, -0x10000, 0x00000006),
    (">><", 0x12345678, 0x1fc000, 0x2468acf0),
])
def test_bitwise_operators_are_pico8s(operator, a, b, expected):
    assert const_fold.BITWISE[operator](Fix32(a), Fix32(b)) == Fix32.wrapping(expected)


def test_bitwise_not_flips_every_bit():
    assert const_fold.bitwise_not(Fix32(0x12345678)) == Fix32.wrapping(~0x12345678)
    assert const_fold.bitwise_not(Fix32(0)) == Fix32(-1)
