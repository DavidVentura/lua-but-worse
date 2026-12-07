#ifndef FIX32_H
#define FIX32_H
#include <stdint.h>
#include <assert.h>
#include <stdbool.h>
#include <stdio.h>

#if __BYTE_ORDER__ != __ORDER_LITTLE_ENDIAN__
#error "fix32_t overlays its 16.16 parts on `bits`, which assumes a little-endian target"
#endif

// The parts overlay `bits` so that 16.16 arithmetic is plain 32-bit integer arithmetic
// on a naturally aligned word, with no shifting or masking to assemble it
typedef union fix32_u {
	struct {
		uint16_t f;
		int16_t i;
	};
	int32_t bits;
} fix32_t;
_Static_assert(sizeof(fix32_t) == 4, "fix32_t must be exactly one 32-bit word");


#define MAX_STR_LEN_FIX32 12
static const fix32_t __ZERO = (fix32_t){.i=0, .f=0};
static const fix32_t __ONE = (fix32_t){.i=1, .f=0};
// grep -P '^\w+.*{$' fix32.c | sed 's/\s\+{/;/'

int32_t fix32_to_int32(fix32_t f);
fix32_t fix32_from_uint16(uint16_t i);
void fix32_inc(fix32_t* f);
fix32_t fix32_from_parts(int16_t i, uint16_t f);
bool fix32_equals(fix32_t a, fix32_t b);
void fix32_pluseq(fix32_t* a, fix32_t b);
void fix32_muleq(fix32_t* a, fix32_t b);
void fix32_minuseq(fix32_t* a, fix32_t b);
bool fix32_geq(fix32_t a, fix32_t b);
bool fix32_gt(fix32_t a, fix32_t b);
bool fix32_lt(fix32_t a, fix32_t b);
bool fix32_leq(fix32_t a, fix32_t b);
fix32_t fix32_sqrt(fix32_t v);
fix32_t fix32_cos(fix32_t x);
fix32_t fix32_sin(fix32_t n);
void print_fix32(fix32_t num, char* buf);
// pico-8's atan2(dx, dy): turns counter-clockwise from +x, with y pointing down, to its precision
fix32_t fix32_atan2(fix32_t dx, fix32_t dy);
// pico-8's x^y: integer powers by squaring, times a truncated square root for each bit of the fraction
fix32_t fix32_pow(fix32_t x, fix32_t y);

// The operations carts use most, defined here so they compile into each cart: a call into the firmware for a single
// instruction like band would cost more than the instruction. None is exported (rt.h's RT_EXPORTS), so no cart can
// call a copy outside itself; the single-instruction ones are always inlined, the rest are left to the compiler.

static inline __attribute__((always_inline)) int32_t fix32_to_bits(fix32_t f) {
	return f.bits;
}

static inline __attribute__((always_inline)) fix32_t fix32_from_bits(int32_t b) {
	return (fix32_t){.bits = b};
}

static inline __attribute__((always_inline)) fix32_t fix32_from_int16(int16_t i) {
	return (fix32_t){.i = i, .f = 0};
}

static inline __attribute__((always_inline)) fix32_t fix32_from_int8(int8_t i) {
	return (fix32_t){.i = i, .f = 0};
}

static inline fix32_t fix32_invert_sign(fix32_t a) {
	if (a.f == 0) return (fix32_t){.i = (int16_t)(-a.i), .f = 0};
	return (fix32_t){.i = (int16_t)(-a.i-1), .f = (uint16_t)(0xFFFF - a.f + 1)};
}

static inline __attribute__((always_inline)) fix32_t fix32_add(fix32_t a, fix32_t b) {
	// pico-8 numbers wrap around; signed overflow would be undefined behaviour
	return fix32_from_bits((int32_t)((uint32_t)a.bits + (uint32_t)b.bits));
}

static inline __attribute__((always_inline)) fix32_t fix32_sub(fix32_t a, fix32_t b) {
	// pico-8 numbers wrap around; signed overflow would be undefined behaviour
	return fix32_from_bits((int32_t)((uint32_t)a.bits - (uint32_t)b.bits));
}

static inline __attribute__((always_inline)) fix32_t fix32_flr(fix32_t a) {
	return (fix32_t){.i = a.i, .f = 0};
}

static inline fix32_t fix32_mul(fix32_t a, fix32_t b) {
	return fix32_from_bits((int32_t)(((int64_t)fix32_to_bits(a) * fix32_to_bits(b)) >> 16));
}

// Seen through this, a quotient is a number the compiler can't relate to its division, so it takes the remainder
// beside it by multiplying back and subtracting instead of with a second division, which costs the ESP32 more
static inline __attribute__((always_inline)) uint32_t fix32_opaque(uint32_t x) {
	__asm__("" : "+r"(x));
	return x;
}

// The magnitude of the 16.16 quotient, |a| * 2^16 / |b| truncated, or 0x7fffffff where it's past that: the clamping
// leaves no need for more. Built from 32-bit divisions, as the ESP32 divides 32 bits in hardware while a 64-bit
// division is a call to a long routine in ROM.
static inline uint32_t fix32_udiv_clamped(uint32_t a, uint32_t b) {
	uint32_t q;
	if ((b & 0xFFFF) == 0) {
		// by a whole number n, (a * 2^16) / (n * 2^16) truncates as a / n does
		q = a / (b >> 16);
	} else if (a <= 0xFFFF) {
		q = (a << 16) / b;
	} else if (b <= 0xFFFF) {
		// a quotient digit of 16 bits per division, the first being the integer part of the quotient
		uint32_t whole = fix32_opaque(a / b);
		if (whole > 0x7FFF) return 0x7FFFFFFF;
		q = (whole << 16) | (((a - whole * b) << 16) / b);
	} else {
		// Two digits of 16 bits by the top 16 bits of the divisor shifted up to its top bit, each estimate corrected
		// by the lower 16 (Hacker's Delight's divlu). The dividend's low 16 bits are 0, and since the divisor is at
		// least 1.0, the quotient is at most |a|: neither needs a case.
		int s = __builtin_clz(b);
		uint32_t v = b << s, v1 = v >> 16, v0 = v & 0xFFFF;
		uint32_t u32 = a >> (16 - s), u1 = (a << s) & 0xFFFF;
		uint32_t q1 = fix32_opaque(u32 / v1), rem = u32 - q1 * v1;
		while (q1 > 0xFFFF || q1 * v0 > ((rem << 16) | u1)) {
			q1--;
			rem += v1;
			if (rem > 0xFFFF) break;
		}
		uint32_t u21 = ((u32 << 16) | u1) - q1 * v;
		uint32_t q0 = fix32_opaque(u21 / v1);
		rem = u21 - q0 * v1;
		while (q0 > 0xFFFF || q0 * v0 > (rem << 16)) {
			q0--;
			rem += v1;
			if (rem > 0xFFFF) break;
		}
		q = (q1 << 16) | q0;
	}
	return q > 0x7FFFFFFF ? 0x7FFFFFFF : q;
}

// Here rather than in fix32.c so a cart's division by a constant, such as x % 16 or x \ 8, compiles to shifts and
// masks: out of line, the divisor is a number the compiler can't see. Always inlined, so the constant reaches it;
// rt.h's rt_ndiv and its kin call one copy instead when the divisor isn't constant.
static inline __attribute__((always_inline)) fix32_t fix32_div(fix32_t a, fix32_t b) {
	int32_t _a = fix32_to_bits(a);
	int32_t _b = fix32_to_bits(b);

	// This special case ensures 0x8000/0x1 = 0x8000, not 0x8000.0001
	if (_b == 0x10000) return a;
	// by a whole number other than 0, 1 or -1, the 16.16 quotient (a * 2^16) / (n * 2^16) truncates as a / n does, and
	// can't overflow: a division by a constant that a 32-bit cpu does by multiplying, rather than a 64-bit division call
	if (__builtin_constant_p(_b) && (_b & 0xFFFF) == 0 && _b != 0 && _b != -0x10000) return fix32_from_bits(_a / (_b >> 16));
	// a quotient past either end clamps to it, as dividing by zero does; the negative end is 0x8000.0001, not
	// 0x8000.0000, just like PICO-8
	if (_b == 0) return fix32_from_bits(_a >= 0 ? 0x7fffffff : (int32_t)0x80000001u);
#if UINTPTR_MAX > 0xFFFFFFFFu
	// a 64-bit cpu divides 64 bits in one instruction, which is quicker than fix32_udiv_clamped's 32-bit divisions
	int64_t result = ((int64_t)_a) * 0x10000 / _b;
	if (result > 0x7fffffff) return fix32_from_bits(0x7fffffff);
	if (result < -0x7fffffff) return fix32_from_bits((int32_t)0x80000001u);
	return fix32_from_bits((int32_t)result);
#else
	uint32_t magnitude = fix32_udiv_clamped(_a < 0 ? -(uint32_t)_a : (uint32_t)_a, _b < 0 ? -(uint32_t)_b : (uint32_t)_b);
	return fix32_from_bits((int32_t)((_a ^ _b) < 0 ? -magnitude : magnitude));
#endif
}

static inline __attribute__((always_inline)) fix32_t fix32_fdiv(fix32_t a, fix32_t b) {
	return fix32_flr(fix32_div(a, b));
}

static inline __attribute__((always_inline)) fix32_t fix32_mod(fix32_t a, fix32_t b) {
	// pico-8 takes the remainder of the bits by the divisor's magnitude, from 0 up to it, whatever the signs: not
	// a - flr(a / b) * b, which a quotient past either end or a negative divisor would throw off
	uint32_t m = b.bits < 0 ? -(uint32_t)b.bits : (uint32_t)b.bits;
	// pico-8 gives 0 for anything modulo 0
	if (m == 0) return fix32_from_bits(0);
	// by a power of two, as x % 16 or x % 0.5 are, two's complement bits already are that remainder
	if (__builtin_constant_p(m) && (m & (m - 1)) == 0) return fix32_from_bits((int32_t)((uint32_t)a.bits & (m - 1)));
	if (a.bits >= 0) return fix32_from_bits((int32_t)((uint32_t)a.bits % m));
	uint32_t below = -(uint32_t)a.bits % m;
	return fix32_from_bits((int32_t)(below ? m - below : 0));
}

static inline fix32_t fix32_ceil(fix32_t a) {
	if(a.f==0) return a;
	return (fix32_t){.i=(int16_t)(a.i+1), .f=0};
}

static inline fix32_t fix32_abs(fix32_t v) {
	if (v.i >= 0) return v;
	return fix32_invert_sign(v);
}

// pico-8's sgn(0) is 1
static inline fix32_t fix32_sign(fix32_t a) {
	return fix32_from_int8(a.i >= 0 ? 1 : -1);
}

static inline __attribute__((always_inline)) fix32_t fix32_band(fix32_t a, fix32_t b) {
	return fix32_from_bits(fix32_to_bits(a) & fix32_to_bits(b));
}

static inline __attribute__((always_inline)) fix32_t fix32_bor(fix32_t a, fix32_t b) {
	return fix32_from_bits(fix32_to_bits(a) | fix32_to_bits(b));
}

static inline __attribute__((always_inline)) fix32_t fix32_bxor(fix32_t a, fix32_t b) {
	return fix32_from_bits(fix32_to_bits(a) ^ fix32_to_bits(b));
}

static inline __attribute__((always_inline)) fix32_t fix32_bnot(fix32_t a) {
	return fix32_from_bits(~fix32_to_bits(a));
}

// Shift amounts use the integer part and a negative amount shifts the other way; >> is arithmetic, >>> (lshr)
// is logical. The amount is turned around as an int32_t: -0x8000 has no positive int16_t.
// shifts are forced inline: a cart's shift is nearly always by a constant, which leaves one instruction
static inline __attribute__((always_inline)) int32_t fix32_shifted_left(fix32_t a, int32_t y) {
	return y >= 32 ? 0 : (int32_t)((uint32_t)fix32_to_bits(a) << y);
}

static inline __attribute__((always_inline)) int32_t fix32_shifted_right(fix32_t a, int32_t y) {
	return y >= 32 ? 0 : (int32_t)((uint32_t)fix32_to_bits(a) >> y);
}

static inline __attribute__((always_inline)) fix32_t fix32_lshr(fix32_t a, fix32_t b) {
	int32_t y = b.i;
	return fix32_from_bits(y < 0 ? fix32_shifted_left(a, -y) : fix32_shifted_right(a, y));
}

static inline __attribute__((always_inline)) fix32_t fix32_shl(fix32_t a, fix32_t b) {
	int32_t y = b.i;
	return fix32_from_bits(y < 0 ? fix32_shifted_right(a, -y) : fix32_shifted_left(a, y));
}

static inline __attribute__((always_inline)) fix32_t fix32_shr(fix32_t a, fix32_t b) {
	int32_t y = b.i;
	if (y < 0) return fix32_from_bits(fix32_shifted_left(a, -y));
	return fix32_from_bits(fix32_to_bits(a) >> (y < 31 ? y : 31));
}

static inline fix32_t fix32_rotl(fix32_t a, fix32_t b) {
	uint8_t y = b.i & 0x1f;
	uint32_t bits = (uint32_t)fix32_to_bits(a);
	return fix32_from_bits((int32_t)((bits << y) | (bits >> ((32 - y) & 0x1f))));
}

static inline fix32_t fix32_rotr(fix32_t a, fix32_t b) {
	uint8_t y = b.i & 0x1f;
	uint32_t bits = (uint32_t)fix32_to_bits(a);
	return fix32_from_bits((int32_t)((bits >> y) | (bits << ((32 - y) & 0x1f))));
}

#endif
