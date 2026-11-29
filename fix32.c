#include <inttypes.h>
#include "fix32.h"

int32_t fix32_to_int32(fix32_t f) {
	return f.i;
}

fix32_t fix32_from_int16(int16_t i) {
	return (fix32_t){.i = i, .f = 0};
}

fix32_t fix32_from_uint16(uint16_t i) {
	assert(i <= INT16_MAX);
	return (fix32_t){.i = (int16_t)i, .f = 0};
}

fix32_t fix32_from_int8(int8_t i) {
	return (fix32_t){.i = i, .f = 0};
}

void fix32_inc(fix32_t* f) {
	f->i++;
}

int32_t fix32_to_bits(fix32_t f) {
	return f.bits;
}

fix32_t fix32_from_bits(int32_t b) {
	return (fix32_t){.bits = b};
}

fix32_t fix32_invert_sign(fix32_t a) {
	if (a.f == 0) return (fix32_t){.i = (int16_t)(-a.i), .f = 0};
	return (fix32_t){.i = (int16_t)(-a.i-1), .f = (uint16_t)(0xFFFF - a.f + 1)};
}

fix32_t fix32_from_parts(int16_t i, uint16_t f) {
	// GDB does not support literal structs
	return (fix32_t){.i=i, .f=f};
}

fix32_t fix32_from_float(float f) {
	return fix32_from_bits((int32_t)((int64_t)(f * 65536.0f)));
}

float fix32_to_float(fix32_t a) {
	return a.i + (float)((float)a.f/0xFFFF);
}

uint16_t uint_pow(uint16_t base, uint16_t exp) {
    unsigned result = 1;
    while (exp)
    {
        if (exp % 2)
           result *= base;
        exp /= 2;
        base *= base;
    }
    return result;
}

fix32_t fix32_pow(fix32_t a, fix32_t b) {
	assert(a.f == 0);
	assert(b.f == 0);
	return fix32_from_uint16(uint_pow(a.i, b.i));
}

fix32_t fix32_sub(fix32_t a, fix32_t b) {
	// pico-8 numbers wrap around; signed overflow would be undefined behaviour
	return fix32_from_bits((int32_t)((uint32_t)a.bits - (uint32_t)b.bits));
}

fix32_t fix32_ceil(fix32_t a) {
	if(a.f==0) return a;
	return (fix32_t){.i=(int16_t)(a.i+1), .f=0};
}

fix32_t fix32_add(fix32_t a, fix32_t b) {
	// pico-8 numbers wrap around; signed overflow would be undefined behaviour
	return fix32_from_bits((int32_t)((uint32_t)a.bits + (uint32_t)b.bits));
}

fix32_t fix32_mul(fix32_t a, fix32_t b) {
	int32_t _a = fix32_to_bits(a);
	int32_t _b = fix32_to_bits(b);
	int32_t res = ((int64_t)_a * _b) >> 16;
	return fix32_from_bits(res);
}

fix32_t fix32_div(fix32_t a, fix32_t b) {
	int32_t _a = fix32_to_bits(a);
	int32_t _b = fix32_to_bits(b);

	// This special case ensures 0x8000/0x1 = 0x8000, not 0x8000.0001
	if (_b == 0x10000) return a;

	if (_b) {
		int64_t result = ((int64_t)_a) * 0x10000 / _b;
		int64_t pos_result = result & 0x7fffffffu; // drop sign bit
		if (pos_result <= 0x7fffffffu)
			return fix32_from_bits(((int32_t)result));
	}
	// Return 0x8000.0001 (not 0x8000.0000) for -Inf, just like PICO-8
	return fix32_from_bits((_a ^ _b) >= 0 ? 0x7fffffffu : 0x80000001u);
}


bool fix32_equals(fix32_t a, fix32_t b) {
	return a.i == b.i && a.f == b.f;
}

fix32_t fix32_flr(fix32_t a) {
	return (fix32_t){.i = a.i, .f = 0};
}

void fix32_pluseq(fix32_t* a, fix32_t b) {
	*a = fix32_add(*a, b);
}

void fix32_muleq(fix32_t* a, fix32_t b) {
	*a = fix32_mul(*a, b);
}

void fix32_minuseq(fix32_t* a, fix32_t b) {
	*a = fix32_sub(*a, b);
}

bool fix32_geq(fix32_t a, fix32_t b) {
	if( a.i < b.i ) return false;
	if( a.i == b.i && a.f < b.f ) return false;
	return true;
}

bool fix32_gt(fix32_t a, fix32_t b) {
	if( a.i < b.i ) return false;
	if( a.i == b.i && a.f <= b.f ) return false;
	return true;
}

bool fix32_lt(fix32_t a, fix32_t b) {
	if( a.i > b.i ) return false;
	if( a.i == b.i && a.f >= b.f ) return false;
	return true;
}

bool fix32_leq(fix32_t a, fix32_t b) {
	if( a.i > b.i ) return false;
	if( a.i == b.i && a.f > b.f ) return false;
	return true;
}

fix32_t fix32_abs(fix32_t v) {
	if (v.i >= 0) return v;
	return fix32_invert_sign(v);
}

fix32_t fix32_mod(fix32_t a, fix32_t b) {
	// http://www.lua.org/manual/5.2/manual.html#3.4.1
	// a % b == a - math.floor(a/b)*b
	if(a.i==0 && a.f == 0) return a;
	if(b.i==0 && b.f == 0) return a;
	return fix32_sub(a, fix32_mul(fix32_flr(fix32_div(a, b)), b));
}

fix32_t fix32_sqrt(fix32_t v) {
    // from fpsqrt.c, sqrt_fx16_16_to_fx16_16
    uint32_t t, q, b, r;
    r = (uint32_t)fix32_to_bits(v); // can't sqrt on negative
    b = 0x40000000;
    q = 0;
    while( b > 0x40 ) {
        t = q + b;
        if( r >= t ) {
            r -= t;
            q = t + b; // equivalent to q += 2*b
        }
        r <<= 1;
        b >>= 1;
    }
    q >>= 8;
    return fix32_from_bits(q);
}


fix32_t fix32_cos(fix32_t x) {
	// A direct translation of https://stackoverflow.com/a/28050328
	// but without dividing by 2PI
    const fix32_t zero_two_two_five = fix32_from_float(0.225f);
    const fix32_t zero_two_five = fix32_from_float(0.25f);
    const fix32_t zero_five = fix32_from_float(0.5f);
    const fix32_t one = fix32_from_float(1.f);
    const fix32_t sixteen = fix32_from_float(16.f);

    // x -= (.25f) + floor(x + (.25f));
    x = fix32_sub(x, fix32_add(zero_two_five, fix32_flr(fix32_add(x, zero_two_five))));

    // x *= (16.f) * (fabsf(x) - (.5f));
	x = fix32_mul(x, fix32_mul(sixteen, fix32_sub(fix32_abs(x), zero_five)));

	// x += (.225f) * x * (fabsf(x) - (1.f));
    x = fix32_add(x, fix32_mul(zero_two_two_five, fix32_mul(x, fix32_sub(fix32_abs(x), one))));
    return x;
}


fix32_t fix32_sin(fix32_t n) {
	// In Pico-8, a full circle is represented in the range 0..1
	// https://pico-8.fandom.com/wiki/Sin

	n = fix32_invert_sign(n); // pico8 inverts the sign
	return fix32_cos(fix32_sub(n, (fix32_t){.i=0, .f=0x4000})); // sub 0.25 (1/4 of a turn)
}

/*
 * Multiplying by 100k gives accurate representation down to 0x0001,
 * though it requires spilling to 64bit values. Will revisit
 * if it's a performance concern
 *
 * >>> hex((0xFFFF * 100_000))
 * '0x1869e7960'
 * >>> hex((0xFFFF * 10_000))
 * '0x270fd8f0'
 */
#define FIX32_DEC_AS_INT(x) (((uint64_t)x) * 100000) >> 16
// TODO: no sprintf
void print_fix32(fix32_t num, char* buf) {
	if(num.f == 0) {
		sprintf(buf, "%d", num.i);
		return;
	}

	if(num.i < 0) {
		buf[0] = '-';
		print_fix32((fix32_t){.i=(int16_t)(-num.i-1), .f=(uint16_t)(0xFFFF-num.f+1)}, buf+1);
		return;
	}

	uint32_t dec_part = FIX32_DEC_AS_INT(num.f);
	uint8_t leading_zeroes = 5;
	while (dec_part % 10 == 0) {
		dec_part /= 10;
		leading_zeroes--;
	}
	sprintf(buf, "%d.%0*" PRIu32, num.i, leading_zeroes, dec_part);
}

fix32_t fix32_fdiv(fix32_t a, fix32_t b) {
	return fix32_flr(fix32_div(a, b));
}

fix32_t fix32_band(fix32_t a, fix32_t b) {
	return fix32_from_bits(fix32_to_bits(a) & fix32_to_bits(b));
}

fix32_t fix32_bor(fix32_t a, fix32_t b) {
	return fix32_from_bits(fix32_to_bits(a) | fix32_to_bits(b));
}

fix32_t fix32_bxor(fix32_t a, fix32_t b) {
	return fix32_from_bits(fix32_to_bits(a) ^ fix32_to_bits(b));
}

fix32_t fix32_bnot(fix32_t a) {
	return fix32_from_bits(~fix32_to_bits(a));
}

// shift amounts use the integer part and a negative amount shifts the other way;
// >> is arithmetic, >>> (lshr) is logical
fix32_t fix32_lshr(fix32_t a, fix32_t b) {
	int16_t y = b.i;
	if (y < 0) return fix32_shl(a, fix32_from_int16(-y));
	if (y >= 32) return fix32_from_bits(0);
	return fix32_from_bits((int32_t)((uint32_t)fix32_to_bits(a) >> y));
}

fix32_t fix32_shl(fix32_t a, fix32_t b) {
	int16_t y = b.i;
	if (y < 0) return fix32_lshr(a, fix32_from_int16(-y));
	if (y >= 32) return fix32_from_bits(0);
	return fix32_from_bits((int32_t)((uint32_t)fix32_to_bits(a) << y));
}

fix32_t fix32_shr(fix32_t a, fix32_t b) {
	int16_t y = b.i;
	if (y < 0) return fix32_shl(a, fix32_from_int16(-y));
	return fix32_from_bits(fix32_to_bits(a) >> (y < 31 ? y : 31));
}

fix32_t fix32_rotl(fix32_t a, fix32_t b) {
	uint8_t y = b.i & 0x1f;
	uint32_t bits = (uint32_t)fix32_to_bits(a);
	return fix32_from_bits((int32_t)((bits << y) | (bits >> ((32 - y) & 0x1f))));
}

fix32_t fix32_rotr(fix32_t a, fix32_t b) {
	uint8_t y = b.i & 0x1f;
	uint32_t bits = (uint32_t)fix32_to_bits(a);
	return fix32_from_bits((int32_t)((bits >> y) | (bits << ((32 - y) & 0x1f))));
}

// pico-8's sgn(0) is 1
fix32_t fix32_sign(fix32_t a) {
	return fix32_from_int8(a.i >= 0 ? 1 : -1);
}
