#include "lua.h"
#include "lua_math.h"
#include "lua_table.h"
#include "stdlib.h"

static const TValue_t __str_ct_this_sho_0 = {.tag = STR, .str_idx = 0};

static const Str_t __str_consts[] = {
    CONSTSTR("this should not be visible"),
};

TValue_t test;
TValue_t a;
TValue_t b;
TValue_t c;
TValue_t d;
TValue_t e;

TValue_t main(TVSlice_t args);
TValue_t _lua_main(TVSlice_t args);

TValue_t main(TVSlice_t args) {
    _set(&test, T_FALSE);
    if (__bool_fast(test)) {
            _return(TINT(5));
        }
    if (__bool_fast(test)) {
            _return(TINT(5));
        } else {
            _set(&a, TINT(1));
        }
    if (__bool_fast(test)) {
            _return(TINT(5));
        } else {
            _set(&b, TINT(2));
        }
    _set(&c, TINT(3));
    if (__bool_fast(_not(test))) {
            _set(&d, TINT(-4));
        } else {
            _set(&e, TINT(0));
        }
    printh(a);
    printh(b);
    printh(c);
    printh(d);
    if (__bool_fast(test)) {
            printh(__str_ct_this_sho_0);
        }
    _return(TINT(0));
}

TValue_t _lua_main(TVSlice_t args) {
    _store_const_strs(__str_consts, 1);

    return T_NULL;
}