#include "lua.h"
#include "lua_math.h"
#include "lua_table.h"
#include "stdlib.h"

static const TValue_t __str_ct_all_0 = {.tag = STR, .str_idx = 0};
static const TValue_t __str_ct_str_1 = {.tag = STR, .str_idx = 1};
static const TValue_t __str_ct_all_miss_2 = {.tag = STR, .str_idx = 2};

static const Str_t __str_consts[] = {
    CONSTSTR("all"),
    CONSTSTR("2 missing"),
    CONSTSTR("all missing"),
};

TValue_t f(TVSlice_t args);
TValue_t main(TVSlice_t args);
TValue_t _lua_main(TVSlice_t args);

TValue_t f(TVSlice_t args) {
    TValue_t a = (args.num > 0) ? args.elems[0] : T_NULL;
    TValue_t b = (args.num > 1) ? args.elems[1] : T_NULL;
    TValue_t c = (args.num > 2) ? args.elems[2] : T_NULL;

    printh(a);
    printh(b);
    printh(c);
    return T_NULL;
}

TValue_t main(TVSlice_t args) {
    printh(__str_ct_all_0);
    {
        TValue_t gc _tmp = T_NULL;
        _move(&_tmp, CALL(f, ((TVSlice_t){(TValue_t[]){TINT(1), TINT(2), TINT(3)}, 3})));
    }
    printh(__str_ct_str_1);
    {
        TValue_t gc _tmp = T_NULL;
        _move(&_tmp, CALL(f, ((TVSlice_t){(TValue_t[]){TINT(1)}, 1})));
    }
    printh(__str_ct_all_miss_2);
    {
        TValue_t gc _tmp = T_NULL;
        _move(&_tmp, CALL(f, ((TVSlice_t){NULL, 0})));
    }
    _return(TINT(0));
}

TValue_t _lua_main(TVSlice_t args) {
    _store_const_strs(__str_consts, 3);

    return T_NULL;
}