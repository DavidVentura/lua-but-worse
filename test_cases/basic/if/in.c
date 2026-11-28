#include "lua.h"
#include "lua_math.h"
#include "lua_table.h"
#include "stdlib.h"

static const TValue_t __str_ct_a_0 = {.tag = STR, .str_idx = 0};
static const TValue_t __str_ct_b_1 = {.tag = STR, .str_idx = 1};
static const TValue_t __str_ct_c_2 = {.tag = STR, .str_idx = 2};

static const Str_t __str_consts[] = {
    CONSTSTR("a"),
    CONSTSTR("b"),
    CONSTSTR("c"),
};

TValue_t cond(TVSlice_t args);
TValue_t main(TVSlice_t args);
TValue_t _lua_main(TVSlice_t args);

TValue_t cond(TVSlice_t args) {
    TValue_t a = (args.num > 0) ? args.elems[0] : T_NULL;
    TValue_t b = (args.num > 1) ? args.elems[1] : T_NULL;
    TValue_t c = (args.num > 2) ? args.elems[2] : T_NULL;

    if (__bool_fast(a)) {
            printh(__str_ct_a_0);
        } else {
            if (__bool_fast(b)) {
                        printh(__str_ct_b_1);
                    } else {
                        printh(__str_ct_c_2);
                    }
        }
    return T_NULL;
}

TValue_t main(TVSlice_t args) {
    {
        TValue_t gc _tmp = T_NULL;
        _move(&_tmp, CALL(cond, ((TVSlice_t){(TValue_t[]){T_TRUE, T_FALSE, T_FALSE}, 3})));
    }
    {
        TValue_t gc _tmp = T_NULL;
        _move(&_tmp, CALL(cond, ((TVSlice_t){(TValue_t[]){T_FALSE, T_TRUE, T_FALSE}, 3})));
    }
    {
        TValue_t gc _tmp = T_NULL;
        _move(&_tmp, CALL(cond, ((TVSlice_t){(TValue_t[]){T_FALSE, T_FALSE, T_TRUE}, 3})));
    }
    _return(TINT(0));
}

TValue_t _lua_main(TVSlice_t args) {
    _store_const_strs(__str_consts, 3);

    return T_NULL;
}