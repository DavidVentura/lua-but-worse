#include "lua.h"
#include "lua_math.h"
#include "lua_table.h"
#include "stdlib.h"

static const TValue_t __str_ct_nope_0 = {.tag = STR, .str_idx = 0};
static const TValue_t __str_ct_nope2_1 = {.tag = STR, .str_idx = 1};
static const TValue_t __str_ct_____2 = {.tag = STR, .str_idx = 2};

static const Str_t __str_consts[] = {
    CONSTSTR("nope"),
    CONSTSTR("nope2"),
    CONSTSTR("---"),
};

TValue_t elseif_else_arm(TVSlice_t args);
TValue_t else_arm(TVSlice_t args);
TValue_t local_var(TVSlice_t args);
TValue_t main(TVSlice_t args);
TValue_t _lua_main(TVSlice_t args);

TValue_t elseif_else_arm(TVSlice_t args) {
    TValue_t gc a = T_NULL;
    _set(&a, T_NULL);
    if (__bool_fast(T_FALSE)) {
            printh(__str_ct_nope_0);
        } else {
            if (__bool_fast(T_FALSE)) {
                        printh(__str_ct_nope2_1);
                    } else {
                        TValue_t gc a = T_NULL;
                        _set(&a, TINT(200));
                        printh(a);
                    }
        }
    printh(a);
    return T_NULL;
}

TValue_t else_arm(TVSlice_t args) {
    TValue_t gc a = T_NULL;
    _set(&a, T_NULL);
    if (__bool_fast(T_FALSE)) {
            printh(__str_ct_nope_0);
        } else {
            TValue_t gc a = T_NULL;
            _set(&a, TINT(100));
            printh(a);
        }
    printh(a);
    return T_NULL;
}

TValue_t local_var(TVSlice_t args) {
    TValue_t gc a = T_NULL;
    _set(&a, T_NULL);
    if (__bool_fast(TINT(5))) {
            TValue_t gc a = T_NULL;
            _set(&a, TINT(100));
        }
    printh(a);
    return T_NULL;
}

TValue_t main(TVSlice_t args) {
    {
        TValue_t gc _tmp = T_NULL;
        _move(&_tmp, CALL(local_var, ((TVSlice_t){NULL, 0})));
    }
    printh(__str_ct_____2);
    {
        TValue_t gc _tmp = T_NULL;
        _move(&_tmp, CALL(else_arm, ((TVSlice_t){NULL, 0})));
    }
    printh(__str_ct_____2);
    {
        TValue_t gc _tmp = T_NULL;
        _move(&_tmp, CALL(elseif_else_arm, ((TVSlice_t){NULL, 0})));
    }
    _return(TINT(0));
}

TValue_t _lua_main(TVSlice_t args) {
    _store_const_strs(__str_consts, 3);

    return T_NULL;
}