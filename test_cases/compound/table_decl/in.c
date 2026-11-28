#include "lua.h"
#include "lua_math.h"
#include "lua_table.h"
#include "stdlib.h"

static const TValue_t __str_ct_value_to_0 = {.tag = STR, .str_idx = 0};
static const TValue_t __str_ct_key_1 = {.tag = STR, .str_idx = 1};
static const TValue_t __str_ct_attr_2 = {.tag = STR, .str_idx = 2};
static const TValue_t __str_ct_value_at_3 = {.tag = STR, .str_idx = 3};
static const TValue_t __str_ct_func_in__4 = {.tag = STR, .str_idx = 4};
static const TValue_t __str_ct_func_5 = {.tag = STR, .str_idx = 5};
static const TValue_t __str_ct_x_6 = {.tag = STR, .str_idx = 6};
static const TValue_t __str_ct_y_7 = {.tag = STR, .str_idx = 7};
static const TValue_t __str_ct_top_8 = {.tag = STR, .str_idx = 8};
static const TValue_t __str_ct_bottom_9 = {.tag = STR, .str_idx = 9};
static const TValue_t __str_ct_left_10 = {.tag = STR, .str_idx = 10};
static const TValue_t __str_ct_right_11 = {.tag = STR, .str_idx = 11};

static const Str_t __str_consts[] = {
    CONSTSTR("value_top"),
    CONSTSTR("key"),
    CONSTSTR("attr"),
    CONSTSTR("value_attr"),
    CONSTSTR("func in tab"),
    CONSTSTR("func"),
    CONSTSTR("x"),
    CONSTSTR("y"),
    CONSTSTR("top"),
    CONSTSTR("bottom"),
    CONSTSTR("left"),
    CONSTSTR("right"),
};

TValue_t this;
TValue_t func_in_tab;
TValue_t literals;

TValue_t _anon_0(TVSlice_t args);
TValue_t main(TVSlice_t args);
TValue_t _lua_main(TVSlice_t args);

TValue_t _anon_0(TVSlice_t args) {
    TValue_t this = (args.num > 0) ? args.elems[0] : T_NULL;

    TValue_t gc _tmp3 = T_NULL;
    _move(&_tmp3, TTAB(make_table(1)));
    set_tabvalue(_tmp3, __str_ct_key_1, __str_ct_value_at_3);
    set_tabvalue(this, __str_ct_attr_2, _tmp3);
    printh(__str_ct_func_in__4);
    return T_NULL;
}

TValue_t main(TVSlice_t args) {
    TValue_t gc _tmp4 = T_NULL;
    _move(&_tmp4, TTAB(make_table(4)));
    TValue_t gc _tmp5 = T_NULL;
    _move(&_tmp5, TTAB(make_table(2)));
    set_tabvalue(_tmp5, __str_ct_x_6, TINT(0));
    set_tabvalue(_tmp5, __str_ct_y_7, TINT(-68));
    set_tabvalue(_tmp4, __str_ct_top_8, _tmp5);
    TValue_t gc _tmp6 = T_NULL;
    _move(&_tmp6, TTAB(make_table(2)));
    set_tabvalue(_tmp6, __str_ct_x_6, TINT(0));
    set_tabvalue(_tmp6, __str_ct_y_7, TINT(68));
    set_tabvalue(_tmp4, __str_ct_bottom_9, _tmp6);
    TValue_t gc _tmp7 = T_NULL;
    _move(&_tmp7, TTAB(make_table(2)));
    set_tabvalue(_tmp7, __str_ct_x_6, TINT(-68));
    set_tabvalue(_tmp7, __str_ct_y_7, TINT(0));
    set_tabvalue(_tmp4, __str_ct_left_10, _tmp7);
    TValue_t gc _tmp8 = T_NULL;
    _move(&_tmp8, TTAB(make_table(2)));
    set_tabvalue(_tmp8, __str_ct_x_6, TINT(68));
    set_tabvalue(_tmp8, __str_ct_y_7, TINT(0));
    set_tabvalue(_tmp4, __str_ct_right_11, _tmp8);
    _set(&literals, _tmp4);
    printh(get_tabvalue(get_tabvalue(literals, __str_ct_top_8), __str_ct_y_7));
    printh(get_tabvalue(get_tabvalue(literals, __str_ct_right_11), __str_ct_x_6));
    {
        TValue_t gc _tmp = T_NULL;
        _move(&_tmp, CALL(get_tabvalue(func_in_tab, __str_ct_func_5), ((TVSlice_t){(TValue_t[]){func_in_tab}, 1})));
    }
    _return(TINT(0));
}

TValue_t _lua_main(TVSlice_t args) {
    _store_const_strs(__str_consts, 12);

    TValue_t gc _tmp0 = T_NULL;
    _move(&_tmp0, TTAB(make_table(0)));
    _set(&this, _tmp0);
    TValue_t gc _tmp1 = T_NULL;
    _move(&_tmp1, TTAB(make_table(1)));
    set_tabvalue(_tmp1, __str_ct_key_1, __str_ct_value_to_0);
    set_tabvalue(this, __str_ct_attr_2, _tmp1);
    TValue_t gc _tmp2 = T_NULL;
    _move(&_tmp2, TTAB(make_table(1)));
    set_tabvalue(_tmp2, __str_ct_func_5, TFUN(_anon_0));
    _set(&func_in_tab, _tmp2);
    return T_NULL;
}