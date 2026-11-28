#include "lua.h"
#include "lua_math.h"
#include "lua_table.h"
#include "stdlib.h"

static const TValue_t __str_ct_a_0 = {.tag = STR, .str_idx = 0};
static const TValue_t __str_ct_x_1 = {.tag = STR, .str_idx = 1};
static const TValue_t __str_ct_y_2 = {.tag = STR, .str_idx = 2};

static const Str_t __str_consts[] = {
    CONSTSTR("a"),
    CONSTSTR("x"),
    CONSTSTR("y"),
};

TValue_t main(TVSlice_t args);
TValue_t _lua_main(TVSlice_t args);

TValue_t main(TVSlice_t args) {
    TValue_t gc _tmp0 = T_NULL;
    _move(&_tmp0, TTAB(make_table(1)));
    TValue_t gc a = T_NULL;
    _set(&a, _tmp0);
    set_tabvalue(a, __str_ct_a_0, TINT(1));
    TValue_t gc _tmp1 = T_NULL;
    _move(&_tmp1, TTAB(make_table(2)));
    set_tabvalue(_tmp1, __str_ct_x_1, TINT(1));
    set_tabvalue(_tmp1, __str_ct_y_2, TINT(2));
    TValue_t gc b = T_NULL;
    _set(&b, _tmp1);
    TValue_t gc _tmp2 = T_NULL;
    _move(&_tmp2, TTAB(make_table(3)));
    set_tabvalue(_tmp2, __str_ct_x_1, TINT(1));
    set_tabvalue(_tmp2, __str_ct_y_2, TINT(2));
    TValue_t gc c = T_NULL;
    _set(&c, _tmp2);
    set_tabvalue(c, __str_ct_a_0, TINT(1));
    _return(TINT(0));
}

TValue_t _lua_main(TVSlice_t args) {
    _store_const_strs(__str_consts, 3);

    return T_NULL;
}