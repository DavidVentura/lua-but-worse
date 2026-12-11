#ifndef RT_BUILTINS_H
#define RT_BUILTINS_H
#include "rt.h"

// the runtime's own functions without upvalues, whose pinned closures have the handles before the cart's
// (all, pairs and ipairs each give a function of their own for nil, which pico-8 tells apart)
typedef enum {
    RT_CLOSURE_NEXT,
    RT_CLOSURE_INEXT,
    RT_CLOSURE_ALL_EMPTY,
    RT_CLOSURE_PAIRS_EMPTY,
    RT_CLOSURE_IPAIRS_EMPTY,
    RT_RUNTIME_CLOSURES
} rt_runtime_closure;

typedef enum { RT_ITERATE_PAIRS, RT_ITERATE_IPAIRS } rt_iteration;
// pico-8, like Lua 5.2, lets a table's metatable give its own pairs (__pairs) and ipairs (__ipairs): if t's does,
// out gets the handler's first three results and this is true
bool rt_iteration_mm(rt_value* out, uint8_t nout, rt_value t, rt_iteration kind);

// the number a string spells the way tonum() reads it (decimal, 0x, 0b, fractions), if it is one
bool rt_parse_number(const uint8_t* s, uint16_t len, fix32_t* result);

// Every builtin is rt_bi_<name>, with the builtin calling convention. The compiler reads this list to know
// which global names are builtins, so this is the only place that defines them.
#define RT_BUILTINS(X) \
    X(printh) X(tostring) X(tostr) X(trace) X(tonum) X(type) X(assert) \
    X(add) X(del) X(deli) X(count) X(foreach) X(all) X(next) X(pairs) X(ipairs) X(inext) X(unpack) X(pack) X(select) \
    X(setmetatable) X(getmetatable) X(rawget) X(rawset) X(rawequal) X(rawlen) \
    X(sub) X(chr) X(ord) X(split) X(cocreate) X(coresume) X(costatus) X(yield) \
    X(flr) X(ceil) X(abs) X(sgn) X(min) X(max) X(mid) X(sqrt) X(sin) X(cos) X(atan2) X(srand) X(rnd) \
    X(band) X(bor) X(bxor) X(bnot) X(shl) X(shr) X(lshr) X(rotl) X(rotr) \
    X(__internal_debug_tables_used) X(__internal_debug_str_used) X(__internal_debug_objects_used) X(__internal_debug_assert_eq)

#define RT_DECLARE_BUILTIN(name) void rt_bi_##name(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs);
RT_BUILTINS(RT_DECLARE_BUILTIN)
#undef RT_DECLARE_BUILTIN

#endif
