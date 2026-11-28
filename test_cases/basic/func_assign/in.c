#include "lua.h"
#include "lua_math.h"
#include "lua_table.h"
#include "stdlib.h"

static const TValue_t __str_ct_x_0 = {.tag = STR, .str_idx = 0};
static const TValue_t __str_ct_y_1 = {.tag = STR, .str_idx = 1};

static const Str_t __str_consts[] = {
    CONSTSTR("x"),
    CONSTSTR("y"),
};

TValue_t g_obj;

TValue_t make_obj(TVSlice_t args);
TValue_t main(TVSlice_t args);
TValue_t _lua_main(TVSlice_t args);

TValue_t make_obj(TVSlice_t args) {
    TValue_t gc _tmp0 = T_NULL;
    _move(&_tmp0, TTAB(make_table(2)));
    set_tabvalue(_tmp0, __str_ct_x_0, TINT(10));
    set_tabvalue(_tmp0, __str_ct_y_1, TINT(20));
    _set(&g_obj, _tmp0);
    _return(g_obj);
}

TValue_t main(TVSlice_t args) {
    TValue_t gc _tmp1 = T_NULL;
    _move(&_tmp1, CALL(make_obj, ((TVSlice_t){NULL, 0})));
    set_tabvalue(_tmp1, __str_ct_x_0, TINT(-1));
    printh(get_tabvalue(g_obj, __str_ct_x_0));
    TValue_t gc _tmp2 = T_NULL;
    _move(&_tmp2, CALL(make_obj, ((TVSlice_t){NULL, 0})));
    set_tabvalue(_tmp2, __str_ct_y_1, TINT(99));
    printh(get_tabvalue(g_obj, __str_ct_y_1));
    _return(TINT(0));
}

TValue_t _lua_main(TVSlice_t args) {
    _store_const_strs(__str_consts, 2);

    _set(&g_obj, T_NULL);
    return T_NULL;
}