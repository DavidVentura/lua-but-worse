#include "lua.h"
#include "lua_math.h"
#include "lua_table.h"
#include "stdlib.h"

static const TValue_t __str_ct_x_0 = {.tag = STR, .str_idx = 0};
static const TValue_t __str_ct___index_1 = {.tag = STR, .str_idx = 1};
static const TValue_t __str_ct_y_2 = {.tag = STR, .str_idx = 2};

static const Str_t __str_consts[] = {
    CONSTSTR("x"),
    CONSTSTR("__index"),
    CONSTSTR("y"),
};

TValue_t a;
TValue_t b;

TValue_t main(TVSlice_t args);
TValue_t _lua_main(TVSlice_t args);

TValue_t main(TVSlice_t args) {
    TValue_t gc _tmp0 = T_NULL;
    _move(&_tmp0, TTAB(make_table(1)));
    set_tabvalue(_tmp0, __str_ct_x_0, TINT(5));
    _set(&a, _tmp0);
    set_tabvalue(a, __str_ct___index_1, a);
    TValue_t gc _tmp1 = T_NULL;
    _move(&_tmp1, TTAB(make_table(0)));
    _set(&b, _tmp1);
    setmetatable(b, a);
    printh(get_tabvalue(b, __str_ct_x_0));
    set_tabvalue(b, __str_ct_x_0, _add_fast(get_tabvalue(b, __str_ct_x_0), TINT(5)));
    printh(get_tabvalue(b, __str_ct_x_0));
    printh(get_tabvalue(b, __str_ct_y_2));
    set_tabvalue(a, __str_ct_y_2, TINT(7));
    printh(get_tabvalue(b, __str_ct_y_2));
    _return(TINT(0));
}

TValue_t _lua_main(TVSlice_t args) {
    _store_const_strs(__str_consts, 3);

    return T_NULL;
}