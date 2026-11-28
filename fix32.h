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
fix32_t fix32_from_int16(int16_t i);
fix32_t fix32_from_uint16(uint16_t i);
fix32_t fix32_from_int8(int8_t i);
void fix32_inc(fix32_t* f);
int32_t fix32_to_bits(fix32_t f);
fix32_t fix32_from_bits(int32_t b);
fix32_t fix32_invert_sign(fix32_t a);
fix32_t fix32_from_parts(int16_t i, uint16_t f);
fix32_t fix32_from_float(float f);
float fix32_to_float(fix32_t a);
fix32_t fix32_pow(fix32_t a, fix32_t b);
fix32_t fix32_sub(fix32_t a, fix32_t b);
fix32_t fix32_ceil(fix32_t a);
fix32_t fix32_add(fix32_t a, fix32_t b);
fix32_t fix32_mul(fix32_t a, fix32_t b);
fix32_t fix32_div(fix32_t a, fix32_t b);
bool fix32_equals(fix32_t a, fix32_t b);
fix32_t fix32_flr(fix32_t a);
void fix32_pluseq(fix32_t* a, fix32_t b);
void fix32_muleq(fix32_t* a, fix32_t b);
void fix32_minuseq(fix32_t* a, fix32_t b);
bool fix32_geq(fix32_t a, fix32_t b);
bool fix32_gt(fix32_t a, fix32_t b);
bool fix32_lt(fix32_t a, fix32_t b);
bool fix32_leq(fix32_t a, fix32_t b);
fix32_t fix32_abs(fix32_t v);
fix32_t fix32_mod(fix32_t a, fix32_t b);
fix32_t fix32_sqrt(fix32_t v);
fix32_t fix32_cos(fix32_t x);
fix32_t fix32_sin(fix32_t n);
fix32_t fix32_fdiv(fix32_t a, fix32_t b);
fix32_t fix32_band(fix32_t a, fix32_t b);
fix32_t fix32_bor(fix32_t a, fix32_t b);
fix32_t fix32_bxor(fix32_t a, fix32_t b);
fix32_t fix32_bnot(fix32_t a);
fix32_t fix32_shl(fix32_t a, fix32_t b);
fix32_t fix32_shr(fix32_t a, fix32_t b);
fix32_t fix32_lshr(fix32_t a, fix32_t b);
fix32_t fix32_rotl(fix32_t a, fix32_t b);
fix32_t fix32_rotr(fix32_t a, fix32_t b);
fix32_t fix32_sign(fix32_t a);
void print_fix32(fix32_t num, char* buf);
#endif
