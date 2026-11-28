#include "lua.h"
#include "lua_math.h"
#include "lua_table.h"
#include "stdlib.h"

static const TValue_t __str_ct_x_0 = {.tag = STR, .str_idx = 0};
static const TValue_t __str_ct_y_1 = {.tag = STR, .str_idx = 1};
static const TValue_t __str_ct_a_2 = {.tag = STR, .str_idx = 2};
static const TValue_t __str_ct_b_3 = {.tag = STR, .str_idx = 3};
static const TValue_t __str_ct_c_4 = {.tag = STR, .str_idx = 4};
static const TValue_t __str_ct_d_5 = {.tag = STR, .str_idx = 5};

static const Str_t __str_consts[] = {
    CONSTSTR("x"),
    CONSTSTR("y"),
    CONSTSTR("a"),
    CONSTSTR("b"),
    CONSTSTR("c"),
    CONSTSTR("d"),
};

TValue_t squares;
TValue_t member;
TValue_t empty;
TValue_t adder;

TValue_t main(TVSlice_t args);
TValue_t _lua_main(TVSlice_t args);

TValue_t main(TVSlice_t args) {
    TValue_t gc _tmp0 = T_NULL;
    _move(&_tmp0, TTAB(make_table(5)));
    set_tabvalue(_tmp0, TINT(1), TINT(1));
    set_tabvalue(_tmp0, TINT(2), TINT(4));
    set_tabvalue(_tmp0, TINT(3), TINT(9));
    set_tabvalue(_tmp0, TINT(4), TINT(16));
    set_tabvalue(_tmp0, TINT(5), TINT(25));
    _set(&squares, _tmp0);
    TValue_t gc _tmp1 = T_NULL;
    _move(&_tmp1, TTAB(make_table(2)));
    set_tabvalue(_tmp1, __str_ct_x_0, TFIX(-2, 0x8000));
    set_tabvalue(_tmp1, __str_ct_y_1, TINT(66));
    _set(&member, _tmp1);
    TValue_t gc _tmp2 = T_NULL;
    _move(&_tmp2, TTAB(make_table(0)));
    _set(&empty, _tmp2);
    printh(get_tabvalue(squares, TINT(2)));
    printh(get_tabvalue(member, __str_ct_x_0));
    printh(get_tabvalue(member, __str_ct_y_1));
    TValue_t gc _tmp3 = T_NULL;
    _move(&_tmp3, TTAB(make_table(0)));
    _set(&adder, _tmp3);
    set_tabvalue(adder, __str_ct_a_2, TINT(1));
    printh(get_tabvalue(adder, __str_ct_a_2));
    set_tabvalue(adder, __str_ct_b_3, TINT(2));
    printh(get_tabvalue(adder, __str_ct_a_2));
    printh(get_tabvalue(adder, __str_ct_b_3));
    set_tabvalue(adder, __str_ct_c_4, TINT(3));
    printh(get_tabvalue(adder, __str_ct_a_2));
    printh(get_tabvalue(adder, __str_ct_b_3));
    printh(get_tabvalue(adder, __str_ct_c_4));
    set_tabvalue(adder, __str_ct_d_5, TINT(4));
    printh(get_tabvalue(adder, __str_ct_a_2));
    printh(get_tabvalue(adder, __str_ct_b_3));
    printh(get_tabvalue(adder, __str_ct_c_4));
    printh(get_tabvalue(adder, __str_ct_d_5));
    _return(TINT(0));
}

TValue_t _lua_main(TVSlice_t args) {
    _store_const_strs(__str_consts, 6);

    return T_NULL;
}