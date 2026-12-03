#ifndef FIX32_H
#define FIX32_H
#include <stdint.h>
#include <assert.h>
#include <stdbool.h>
#include <stdio.h>

#if __BYTE_ORDER__ != __ORDER_LITTLE_ENDIAN__
#error "fix32_t overlays its 16.16 parts on `bits`, which assumes a little-endian target"

// The operations carts use most, defined here so they compile into each cart: a call into the firmware for a single
// instruction like band would cost more than the instruction.
static inline fix32_t fix32_lshr(fix32_t a, fix32_t b);
static inline fix32_t fix32_shl(fix32_t a, fix32_t b);

static inline int32_t fix32_to_bits(fix32_t f) {
	return f.bits;
}

static inline fix32_t fix32_from_bits(int32_t b) {
	return (fix32_t){.bits = b};
}

static inline fix32_t fix32_from_int16(int16_t i) {
	return (fix32_t){.i = i, .f = 0};
}

static inline fix32_t fix32_from_int8(int8_t i) {
	return (fix32_t){.i = i, .f = 0};
}

static inline fix32_t fix32_invert_sign(fix32_t a) {
	if (a.f == 0) return (fix32_t){.i = (int16_t)(-a.i), .f = 0};
	return (fix32_t){.i = (int16_t)(-a.i-1), .f = (uint16_t)(0xFFFF - a.f + 1)};
}

static inline fix32_t fix32_add(fix32_t a, fix32_t b) {
	// pico-8 numbers wrap around; signed overflow would be undefined behaviour
	return fix32_from_bits((int32_t)((uint32_t)a.bits + (uint32_t)b.bits));
}

static inline fix32_t fix32_sub(fix32_t a, fix32_t b) {
	// pico-8 numbers wrap around; signed overflow would be undefined behaviour
	return fix32_from_bits((int32_t)((uint32_t)a.bits - (uint32_t)b.bits));
}

static inline fix32_t fix32_flr(fix32_t a) {
	return (fix32_t){.i = a.i, .f = 0};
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

static inline fix32_t fix32_band(fix32_t a, fix32_t b) {
	return fix32_from_bits(fix32_to_bits(a) & fix32_to_bits(b));
}

static inline fix32_t fix32_bor(fix32_t a, fix32_t b) {
	return fix32_from_bits(fix32_to_bits(a) | fix32_to_bits(b));
}

static inline fix32_t fix32_bxor(fix32_t a, fix32_t b) {
	return fix32_from_bits(fix32_to_bits(a) ^ fix32_to_bits(b));
}

static inline fix32_t fix32_bnot(fix32_t a) {
	return fix32_from_bits(~fix32_to_bits(a));
}

// shift amounts use the integer part and a negative amount shifts the other way;
// >> is arithmetic, >>> (lshr) is logical
static inline fix32_t fix32_lshr(fix32_t a, fix32_t b) {
	int16_t y = b.i;
	if (y < 0) return fix32_shl(a, fix32_from_int16(-y));
	if (y >= 32) return fix32_from_bits(0);
	return fix32_from_bits((int32_t)((uint32_t)fix32_to_bits(a) >> y));
}

static inline fix32_t fix32_shl(fix32_t a, fix32_t b) {
	int16_t y = b.i;
	if (y < 0) return fix32_lshr(a, fix32_from_int16(-y));
	if (y >= 32) return fix32_from_bits(0);
	return fix32_from_bits((int32_t)((uint32_t)fix32_to_bits(a) << y));
}

static inline fix32_t fix32_shr(fix32_t a, fix32_t b) {
	int16_t y = b.i;
	if (y < 0) return fix32_shl(a, fix32_from_int16(-y));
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
fix32_t fix32_from_float(float f);
float fix32_to_float(fix32_t a);
fix32_t fix32_pow(fix32_t a, fix32_t b);
fix32_t fix32_mul(fix32_t a, fix32_t b);
fix32_t fix32_div(fix32_t a, fix32_t b);
bool fix32_equals(fix32_t a, fix32_t b);
void fix32_pluseq(fix32_t* a, fix32_t b);
void fix32_muleq(fix32_t* a, fix32_t b);
void fix32_minuseq(fix32_t* a, fix32_t b);
bool fix32_geq(fix32_t a, fix32_t b);
bool fix32_gt(fix32_t a, fix32_t b);
bool fix32_lt(fix32_t a, fix32_t b);
bool fix32_leq(fix32_t a, fix32_t b);
fix32_t fix32_mod(fix32_t a, fix32_t b);
fix32_t fix32_sqrt(fix32_t v);
fix32_t fix32_cos(fix32_t x);
fix32_t fix32_sin(fix32_t n);
fix32_t fix32_fdiv(fix32_t a, fix32_t b);
void print_fix32(fix32_t num, char* buf);

// The operations carts use most, defined here so they compile into each cart: a call into the firmware for a single
// instruction like band would cost more than the instruction.
static inline fix32_t fix32_lshr(fix32_t a, fix32_t b);
static inline fix32_t fix32_shl(fix32_t a, fix32_t b);

static inline int32_t fix32_to_bits(fix32_t f) {
	return f.bits;
}

static inline fix32_t fix32_from_bits(int32_t b) {
	return (fix32_t){.bits = b};
}

static inline fix32_t fix32_from_int16(int16_t i) {
	return (fix32_t){.i = i, .f = 0};
}

static inline fix32_t fix32_from_int8(int8_t i) {
	return (fix32_t){.i = i, .f = 0};
}

static inline fix32_t fix32_invert_sign(fix32_t a) {
	if (a.f == 0) return (fix32_t){.i = (int16_t)(-a.i), .f = 0};
	return (fix32_t){.i = (int16_t)(-a.i-1), .f = (uint16_t)(0xFFFF - a.f + 1)};
}

static inline fix32_t fix32_add(fix32_t a, fix32_t b) {
	// pico-8 numbers wrap around; signed overflow would be undefined behaviour
	return fix32_from_bits((int32_t)((uint32_t)a.bits + (uint32_t)b.bits));
}

static inline fix32_t fix32_sub(fix32_t a, fix32_t b) {
	// pico-8 numbers wrap around; signed overflow would be undefined behaviour
	return fix32_from_bits((int32_t)((uint32_t)a.bits - (uint32_t)b.bits));
}

static inline fix32_t fix32_flr(fix32_t a) {
	return (fix32_t){.i = a.i, .f = 0};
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

static inline fix32_t fix32_band(fix32_t a, fix32_t b) {
	return fix32_from_bits(fix32_to_bits(a) & fix32_to_bits(b));
}

static inline fix32_t fix32_bor(fix32_t a, fix32_t b) {
	return fix32_from_bits(fix32_to_bits(a) | fix32_to_bits(b));
}

static inline fix32_t fix32_bxor(fix32_t a, fix32_t b) {
	return fix32_from_bits(fix32_to_bits(a) ^ fix32_to_bits(b));
}

static inline fix32_t fix32_bnot(fix32_t a) {
	return fix32_from_bits(~fix32_to_bits(a));
}

// shift amounts use the integer part and a negative amount shifts the other way;
// >> is arithmetic, >>> (lshr) is logical
static inline fix32_t fix32_lshr(fix32_t a, fix32_t b) {
	int16_t y = b.i;
	if (y < 0) return fix32_shl(a, fix32_from_int16(-y));
	if (y >= 32) return fix32_from_bits(0);
	return fix32_from_bits((int32_t)((uint32_t)fix32_to_bits(a) >> y));
}

static inline fix32_t fix32_shl(fix32_t a, fix32_t b) {
	int16_t y = b.i;
	if (y < 0) return fix32_lshr(a, fix32_from_int16(-y));
	if (y >= 32) return fix32_from_bits(0);
	return fix32_from_bits((int32_t)((uint32_t)fix32_to_bits(a) << y));
}

static inline fix32_t fix32_shr(fix32_t a, fix32_t b) {
	int16_t y = b.i;
	if (y < 0) return fix32_shl(a, fix32_from_int16(-y));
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
