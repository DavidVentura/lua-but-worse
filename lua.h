#ifndef LUA
#define LUA
#include <stdbool.h>
#include <stdint.h>
#include <stdlib.h>
#include "fix32.h"

#define __DEBUG_PRINT(level, fmt, args...) do {\
	    char buffer[150]; \
	    sprintf(buffer, "%s:%d:%s():", __FILE__, __LINE__, __func__); \
	    fprintf(stderr, level ": %-30s " fmt, buffer, ##args);\
	} while (0)

#ifdef DEBUG2
 #define DEBUG
 #define DEBUG2_PRINT(fmt, args...) __DEBUG_PRINT("DEBUG2", fmt, ##args)
#else
  #define DEBUG2_PRINT(...) do{ } while ( false )
#endif


#ifdef DEBUG
 #define DEBUG_PRINT(fmt, args...) __DEBUG_PRINT("DEBUG", fmt, ##args)
#else
  #define DEBUG_PRINT(...) do{ } while ( false )
#endif

// It is important that NUL=0 -- a bunch of places have 
// memset(0) or calloc() and those zeroes are abused to 
// ensure the containers are full of T_NULL
// The remaining values don't need to be in any particular order
enum typetag_t {NUL=0, STR=1, TAB=2, FUN=3, NUM=4, BOOL=5};
// A full-word tag occupies a whole register when a TValue_t is passed by value,
// so tag checks are a plain compare with no masking of padding bytes
_Static_assert(sizeof(enum typetag_t) == 4, "tag must fill a 32-bit word");

typedef struct TValue_s {
	union {
		uint16_t str_idx; // maybe high bit for short/long str?
		fix32_t num;
		uint16_t table_idx;
		uint16_t fun_idx;
	};
	enum typetag_t tag; // 3 bits used only
} TValue_t;

// 4 for the payload union, 4 for the tag, no padding; 4-byte alignment lets a by-value
// TValue_t be loaded into two registers with plain word loads
_Static_assert(sizeof(TValue_t) == 8, "too big");
_Static_assert(_Alignof(TValue_t) == 4, "TValue_t must be word aligned");

typedef struct TVSlice_s {
	TValue_t* elems;
	uint16_t num;
} TVSlice_t;

typedef TValue_t (*Func_t)(TVSlice_t);
typedef struct TFunc_s {
	Func_t fun;
#ifdef DEBUG
	const char* name;
#endif
	uint16_t* captured_indices;
	uint16_t refcount;
	uint8_t num_captures;
} TFunc_t;

#ifdef DEBUG
_Static_assert(sizeof(TFunc_t) <= 32, "too big"); // 8 for func pointer, 8 for name, 8 for captured_indices, 1 for num_captures, 2 for refcount, padding
#else
_Static_assert(sizeof(TFunc_t) <= 24, "too big"); // 8 for func pointer, 8 for captured_indices, 1 for num_captures, 2 for refcount, padding
#endif

#if UINTPTR_MAX == UINT32_MAX
_Static_assert(sizeof(TFunc_t) <= 12, "too big"); // 4 for func pointer, 4 for captured_indices, 2 for refcount, 1 for num_captures, padding
#endif


typedef struct KV_s {
	TValue_t key;
	TValue_t value;
} KV_t;

typedef struct  __attribute__((__packed__)) KVSlice_s {
	KV_t* kvs;
	uint16_t len;
} KVSlice_t;
_Static_assert(sizeof(KVSlice_t) <= 10, "too big");

typedef struct Metamethod_s {
	TValue_t __index;
	TValue_t __add;
	TValue_t __mul;
	TValue_t __sub;
	TValue_t __div;
	TValue_t __unm;
	TValue_t __pow;
	TValue_t __concat;
} Metamethod_t;

typedef struct Table_s {
	Metamethod_t* mm;
	KVSlice_t kvp;
	uint16_t metatable_idx;
	uint16_t count; 		// used for "# of valid key-value pairs", where kvp->len is "key-value capacity"
	uint8_t refcount;
} Table_t;

// 8 on TValue_t __index 		(8 on 32bit)
// 16 on kvs  				    (8 on 32bit)
// 5 on count/refcount/metatable_idx
// 3 on padding
_Static_assert(sizeof(Table_t) <= 24, "too big");
#if UINTPTR_MAX == UINT32_MAX
_Static_assert(sizeof(Table_t) <= 16, "too big");
#endif


typedef struct TArena_s {
	Table_t* tables;
	uint32_t* free_tables;
	uint16_t len;
	uint16_t used;
} TArena_t;

typedef struct Str_s {
	uint8_t* data;
	uint16_t len;
	uint8_t refcount;
} Str_t;

typedef struct SArena_s {
	Str_t* strings;
	uint16_t len;
} SArena_t;

typedef struct FArena_s {
	TFunc_t* funcs;
	uint16_t len;
} FArena_t;

typedef struct CapturedVar_s {
	TValue_t value;
	uint16_t refcount;
} CapturedVar_t;

typedef struct CArena_s {
	CapturedVar_t* captured;
	uint16_t len;
} CArena_t;


#define TNUM(x)        ((TValue_t){.tag = NUM,  .num = (x)})
// integers are the integer part of a fix32; these are constant expressions so that
// literals cost no call into fix32.c
#define TINT(x)        ((TValue_t){.tag = NUM,  .num = {.i = (int16_t)(x), .f = 0}})
#define TNUM8(x)       ((TValue_t){.tag = NUM,  .num = {.i = (int8_t)(x), .f = 0}})
#define TNUM16(x)      ((TValue_t){.tag = NUM,  .num = {.i = (int16_t)(x), .f = 0}})
// a constant expression, so that folded fractional literals cost no call into fix32.c
#define TFIX(ipart, fpart) ((TValue_t){.tag = NUM,  .num = {.f = (uint16_t)(fpart), .i = (int16_t)(ipart)}})
#define TSTR(x)        ((TValue_t){.tag = STR,  .str_idx = (make_str(x))})
#define TSTRi(i)       ((TValue_t){.tag = STR,  .str_idx = (i)})
#define CONSTSTR(x)    ((Str_t){.data = (uint8_t*)(x), .len=(sizeof((x))-1), .refcount=1})
// CONSTSTR has .refcount=1 because it must operate on `const char*`
#define TBOOL(x)       ((TValue_t){.tag = BOOL, .num = {.i = (int8_t)(x), .f = 0}})

#ifdef DEBUG
#define TFUN(x)        ((TValue_t){.tag = FUN,  .fun_idx = (make_fun(x, 0, #x))})
#define TCLOSURE(x,y)  ((TValue_t){.tag = FUN,  .fun_idx = (make_fun(x, y, #x))})
#else
#define TFUN(x)        ((TValue_t){.tag = FUN,  .fun_idx = (make_fun(x, 0))})
#define TCLOSURE(x,y)  ((TValue_t){.tag = FUN,  .fun_idx = (make_fun(x, y))})
#endif

#define TTAB(x)        ((TValue_t){.tag = TAB,  .table_idx = x})

#define CALL(x, y)  		_Generic(x, TValue_t: __call, Func_t: __direct_call)((x), (y))
#define _bool(x) 			_Generic((x), TValue_t: __bool, bool: __mbool)(x)

#define _or(a, b) ({ \
    TValue_t _tmp = (a); \
    __bool(_tmp) ? _tmp : (b); \
})

#define _and(a, b) ({ \
    TValue_t _tmp = (a); \
    __bool(_tmp) ? (b) : _tmp; \
})

// Declaring this as a `const TValue_t` still raises warnings
// the warnings are solved by making the enum const (wtf?)
// but that raises other warnings
#define T_NULL ((TValue_t){.tag = NUL})
static const fix32_t _zero = {.i=0, .f=0};
static const fix32_t _one  = {.i=1, .f=0};
static const TValue_t T_TRUE =  {.tag = BOOL, .num = {.i=1, .f=0}};
static const TValue_t T_FALSE = {.tag = BOOL, .num = {.i=0, .f=0}};
static const Str_t STR__INDEX = CONSTSTR("__index");
static const Str_t STR__ADD   = CONSTSTR("__add");
static const Str_t STR__SUB   = CONSTSTR("__sub");

static inline void __autofree(void* p) {
    void** pp = (void**)p;
    free(*pp);
}

#define autofree __attribute__((__cleanup__(__autofree)))
#define gc __attribute__((__cleanup__(__decref)))
#define printh print_tvalue

#define _return(var) do { \
    TValue_t _retval = (var); \
    _incref(_retval); \
    return _retval; \
} while(0)

// grep -P '^\w+.*{$' lua.c | sed 's/\s\+{/;/'
TValue_t __direct_call(Func_t f, TVSlice_t args);
TValue_t __call(TValue_t t, TVSlice_t args);
TValue_t printh_lambda(TVSlice_t);
void print_bool(bool b);
void print_str(char* c);
TValue_t print_tvalue(TValue_t v);
void print_tvalue_ptr(TValue_t* v);
bool _streq(Str_t a, Str_t b);
bool equal(TValue_t a, TValue_t b);
TValue_t _equal(TValue_t a, TValue_t b);
void grow_table(uint16_t idx);
void set_tabvalue(TValue_t t, TValue_t key, TValue_t v);
TValue_t get_tabvalue(TValue_t u, TValue_t key);
TValue_t del_tabvalue(TValue_t u, TValue_t key);
TValue_t _mult(TValue_t a, TValue_t b);
TValue_t _add(TValue_t a, TValue_t b);
TValue_t _sub(TValue_t a, TValue_t b);
TValue_t _floor_div(TValue_t a, TValue_t b);
TValue_t _div(TValue_t a, TValue_t b);
TValue_t _sqrt(TValue_t a);
TValue_t _pow(TValue_t a, TValue_t b);
TValue_t _ceil(TValue_t a);
void _pluseq(TValue_t* a, TValue_t b);
void _muleq(TValue_t* a, TValue_t b);
void _minuseq(TValue_t* a, TValue_t b);
void _diveq(TValue_t* a, TValue_t b);
void _modeq(TValue_t* a, TValue_t b);
TValue_t _geq(TValue_t a, TValue_t b);
TValue_t _gt(TValue_t a, TValue_t b);
TValue_t _leq(TValue_t a, TValue_t b);
TValue_t _lt(TValue_t a, TValue_t b);
TValue_t _invert_sign(TValue_t a);
TValue_t _notequal(TValue_t a, TValue_t b);
TValue_t _not(TValue_t a);
TValue_t _mod(TValue_t a, TValue_t b);
bool __mbool(bool b);
bool __bool(TValue_t a);
uint16_t make_table(uint16_t size);
void free_tvalue(TValue_t tv);
TValue_t flr(TValue_t f);
TValue_t getmetatable(TValue_t t);
void setmetatable(TValue_t t, TValue_t meta);
void iadd_tab(TValue_t t, TValue_t key, TValue_t v);
void isub_tab(TValue_t t, TValue_t key, TValue_t v);
void imul_tab(TValue_t t, TValue_t key, TValue_t v);
void idiv_tab(TValue_t t, TValue_t key, TValue_t v);
uint16_t _find_str_index(Str_t s);
uint16_t _store_str(Str_t s);
uint16_t _store_str_at_or_die(Str_t s, uint16_t idx);
void _grow_strings_to(uint16_t new_len);
void _store_const_strs(const Str_t* strs, uint16_t n);
uint16_t make_str(char* c);
#ifdef DEBUG
uint16_t make_fun(Func_t f, uint8_t num_captures, const char* name);
#else
uint16_t make_fun(Func_t f, uint8_t num_captures);
#endif
uint16_t _alloc_captured(TValue_t initial);
void _incref_captured(uint16_t idx);
void _decref_captured(uint16_t idx);
void set_closure_arg(TValue_t closure, uint8_t idx, uint16_t cap_idx);
void _str_decref(Str_t* s);
void _tab_decref(Table_t* t, uint16_t cur_idx);
void _decref(TValue_t v);
void __decref(TValue_t* v);
void _incref(TValue_t v);
void _set(TValue_t* dst, TValue_t src);
void _move(TValue_t* dst, TValue_t src);
TValue_t _concat(TValue_t a, TValue_t b);
TValue_t __internal_debug_str_len();
TValue_t __internal_debug_str_used();
TValue_t __internal_debug_tables_used();
TValue_t tostring(TValue_t v);
void __internal_debug_assert_eq(TValue_t got, TValue_t expected);
int16_t  __get_int(TVSlice_t args, uint8_t idx);
int16_t  __opt_int(TVSlice_t args, uint8_t idx, int16_t _default);
bool     __get_bool(TVSlice_t args, uint8_t idx);
bool     __opt_bool(TVSlice_t args, uint8_t idx, bool _default);
fix32_t  __get_num(TVSlice_t args, uint8_t idx);
fix32_t  __opt_num(TVSlice_t args, uint8_t idx, fix32_t _default);
Str_t*   __get_str(TVSlice_t args, uint8_t idx);
Table_t* __get_tab(TVSlice_t args, uint8_t idx);
TValue_t __opt_value(TVSlice_t args, uint8_t idx, TValue_t _default);
TValue_t type(TValue_t arg);
TValue_t sub(TVSlice_t args);
TValue_t _length(TValue_t arg);

Str_t* GETSTRP(TValue_t x);
Str_t GETSTR(TValue_t x);
Table_t* GETTAB(TValue_t x);
TFunc_t* GETTFUN(TValue_t x);
Table_t GETMETATAB(Table_t x);

extern CArena_t _captured;

// Number-only fast paths that the compiler emits instead of the runtime functions, so the
// common case is a few inline instructions; every other case goes to the out-of-line function.
// The arithmetic goes through uint32_t because 16.16 overflow wraps, like fix32.c, and
// signed overflow would be undefined.
static inline TValue_t _add_fast(TValue_t a, TValue_t b) {
	if (a.tag != NUM || b.tag != NUM) return _add(a, b);
	return (TValue_t){.tag = NUM, .num = {.bits = (int32_t)((uint32_t)a.num.bits + (uint32_t)b.num.bits)}};
}

static inline TValue_t _sub_fast(TValue_t a, TValue_t b) {
	if (a.tag != NUM || b.tag != NUM) return _sub(a, b);
	return (TValue_t){.tag = NUM, .num = {.bits = (int32_t)((uint32_t)a.num.bits - (uint32_t)b.num.bits)}};
}

static inline TValue_t _mult_fast(TValue_t a, TValue_t b) {
	if (a.tag != NUM || b.tag != NUM) return _mult(a, b);
	return (TValue_t){.tag = NUM, .num = {.bits = (int32_t)(((int64_t)a.num.bits * b.num.bits) >> 16)}};
}

static inline TValue_t _lt_fast(TValue_t a, TValue_t b) {
	if (a.tag != NUM || b.tag != NUM) return _lt(a, b);
	return TBOOL(a.num.bits < b.num.bits);
}

static inline TValue_t _leq_fast(TValue_t a, TValue_t b) {
	if (a.tag != NUM || b.tag != NUM) return _leq(a, b);
	return TBOOL(a.num.bits <= b.num.bits);
}

static inline TValue_t _gt_fast(TValue_t a, TValue_t b) {
	if (a.tag != NUM || b.tag != NUM) return _gt(a, b);
	return TBOOL(a.num.bits > b.num.bits);
}

static inline TValue_t _geq_fast(TValue_t a, TValue_t b) {
	if (a.tag != NUM || b.tag != NUM) return _geq(a, b);
	return TBOOL(a.num.bits >= b.num.bits);
}

static inline TValue_t _equal_fast(TValue_t a, TValue_t b) {
	if (a.tag != NUM || b.tag != NUM) return _equal(a, b);
	return TBOOL(a.num.bits == b.num.bits);
}

// Not inlined: every condition calls this, and inlining it into each one costs more cart
// IRAM than the call saves. It is still a cart-local copy because calling the firmware's
// exported __bool from position-independent cart code takes more instructions per call site.
static __attribute__((noinline, unused)) bool __bool_fast(TValue_t a) {
	if (a.tag == BOOL) return a.num.i != 0;
	return a.tag != NUL;
}
#endif
