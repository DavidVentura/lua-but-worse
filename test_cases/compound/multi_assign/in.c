#include "lua.h"
#include "lua_math.h"
#include "lua_table.h"
#include "stdlib.h"

static const TValue_t __str_ct_x_0 = {.tag = STR, .str_idx = 0};
static const TValue_t __str_ct_y_1 = {.tag = STR, .str_idx = 1};
static const TValue_t __str_ct_tables_2 = {.tag = STR, .str_idx = 2};
static const TValue_t __str_ct_a_3 = {.tag = STR, .str_idx = 3};
static const TValue_t __str_ct_b_4 = {.tag = STR, .str_idx = 4};

static const Str_t __str_consts[] = {
    CONSTSTR("x"),
    CONSTSTR("y"),
    CONSTSTR("tables"),
    CONSTSTR("a"),
    CONSTSTR("b"),
};

TValue_t a;
TValue_t b;
TValue_t c;
TValue_t state;
TValue_t next_state;
TValue_t change_state;

TValue_t main(TVSlice_t args);
TValue_t _lua_main(TVSlice_t args);

TValue_t main(TVSlice_t args) {
    TValue_t gc _tmp0 = T_NULL;
    _move(&_tmp0, TTAB(make_table(0)));
    _set(&a, _tmp0);
    set_tabvalue(a, __str_ct_x_0, TINT(5));
    set_tabvalue(a, __str_ct_y_1, TINT(6));
    printh(get_tabvalue(a, __str_ct_x_0));
    printh(get_tabvalue(a, __str_ct_y_1));
    _set(&b, TINT(1));
    _set(&c, TINT(2));
    printh(b);
    printh(c);
    printh(__str_ct_tables_2);
    TValue_t gc _tmp1 = T_NULL;
    _move(&_tmp1, TTAB(make_table(1)));
    set_tabvalue(_tmp1, __str_ct_a_3, TINT(1));
    TValue_t gc _tmp2 = T_NULL;
    _move(&_tmp2, TTAB(make_table(1)));
    set_tabvalue(_tmp2, __str_ct_b_4, TINT(2));
    _set(&state, _tmp1);
    _set(&next_state, _tmp2);
    _set(&change_state, T_FALSE);
    printh(get_tabvalue(state, __str_ct_a_3));
    printh(get_tabvalue(next_state, __str_ct_b_4));
    printh(change_state);
    _return(TINT(0));
}

TValue_t _lua_main(TVSlice_t args) {
    _store_const_strs(__str_consts, 5);

    return T_NULL;
}