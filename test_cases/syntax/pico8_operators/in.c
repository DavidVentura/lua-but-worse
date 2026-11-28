#include "lua.h"
#include "lua_math.h"
#include "lua_table.h"
#include "stdlib.h"

static const TValue_t __str_ct_neq_0 = {.tag = STR, .str_idx = 0};

static const Str_t __str_consts[] = {
    CONSTSTR("neq"),
};

TValue_t main(TVSlice_t args);
TValue_t _lua_main(TVSlice_t args);

TValue_t main(TVSlice_t args) {
    TValue_t gc a = T_NULL;
    _set(&a, TINT(1));
    if (__bool_fast(_notequal(a, TINT(2)))) {
            printh(__str_ct_neq_0);
        }
    TValue_t gc _tmp0 = T_NULL;
    _move(&_tmp0, shl(TINT(1), TINT(4)));
    printh(_tmp0);
    TValue_t gc _tmp1 = T_NULL;
    _move(&_tmp1, shr(TINT(32), TINT(2)));
    printh(_tmp1);
    printh(TINT(0));
    printh(TINT(5));
    printh(TINT(4));
    _return(TINT(0));
}

TValue_t _lua_main(TVSlice_t args) {
    _store_const_strs(__str_consts, 1);

    return T_NULL;
}