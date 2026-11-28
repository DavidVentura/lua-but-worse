#include "lua.h"
#include "lua_math.h"
#include "lua_table.h"
#include "stdlib.h"

static const TValue_t __str_ct_value_0 = {.tag = STR, .str_idx = 0};
static const TValue_t __str_ct_key_1 = {.tag = STR, .str_idx = 1};
static const TValue_t __str_ct_a_2 = {.tag = STR, .str_idx = 2};

static const Str_t __str_consts[] = {
    CONSTSTR("value"),
    CONSTSTR("key"),
    CONSTSTR("a"),
};

TValue_t u;
TValue_t t;

TValue_t main(TVSlice_t args);
TValue_t _lua_main(TVSlice_t args);

TValue_t main(TVSlice_t args) {
    TValue_t gc _tmp0 = T_NULL;
    _move(&_tmp0, TTAB(make_table(1)));
    TValue_t gc o = T_NULL;
    _set(&o, _tmp0);
    set_tabvalue(o, __str_ct_key_1, __str_ct_value_0);
    TValue_t gc _tmp1 = T_NULL;
    _move(&_tmp1, TTAB(make_table(1)));
    set_tabvalue(_tmp1, __str_ct_a_2, TINT(1));
    _set(&u, _tmp1);
    TValue_t gc _tmp2 = T_NULL;
    _move(&_tmp2, TTAB(make_table(2)));
    set_tabvalue(_tmp2, TINT(7), TINT(8));
    set_tabvalue(_tmp2, TINT(8), TINT(7));
    _move(&t, get_tabvalue(_tmp2, TINT(7)));
    printh(get_tabvalue(o, __str_ct_key_1));
    printh(get_tabvalue(u, __str_ct_a_2));
    printh(t);
    _return(TINT(0));
}

TValue_t _lua_main(TVSlice_t args) {
    _store_const_strs(__str_consts, 3);

    return T_NULL;
}