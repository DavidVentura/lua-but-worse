#include "lua.h"
#include "lua_math.h"
#include "lua_table.h"
#include "stdlib.h"

static const TValue_t __str_ct_str_0 = {.tag = STR, .str_idx = 0};
static const TValue_t __str_ct_somethin_1 = {.tag = STR, .str_idx = 1};
static const TValue_t __str_ct_test_sub_2 = {.tag = STR, .str_idx = 2};
static const TValue_t __str_ct_a_3 = {.tag = STR, .str_idx = 3};
static const TValue_t __str_ct_b_4 = {.tag = STR, .str_idx = 4};
static const TValue_t __str_ct_str_5 = {.tag = STR, .str_idx = 5};
static const TValue_t __str_ct_str_6 = {.tag = STR, .str_idx = 6};

static const Str_t __str_consts[] = {
    CONSTSTR(""),
    CONSTSTR("something"),
    CONSTSTR("test_sub"),
    CONSTSTR("a"),
    CONSTSTR("b"),
    CONSTSTR("11111111111111111111"),
    CONSTSTR("22222222222222222222"),
};

TValue_t test_empty_thing(TVSlice_t args);
TValue_t test_sub(TVSlice_t args);
TValue_t test_concat(TVSlice_t args);
TValue_t main(TVSlice_t args);
TValue_t _lua_main(TVSlice_t args);

TValue_t test_empty_thing(TVSlice_t args) {
    TValue_t gc an_empty_one = T_NULL;
    _set(&an_empty_one, __str_ct_str_0);
    TValue_t gc another_empty_one = T_NULL;
    _set(&another_empty_one, __str_ct_str_0);
    TValue_t gc n1 = T_NULL;
    _set(&n1, TINT(5));
    TValue_t gc n2 = T_NULL;
    _set(&n2, TINT(6));
    TValue_t gc a = T_NULL;
    _move(&a, _concat(an_empty_one, n1));
    TValue_t gc b = T_NULL;
    _move(&b, _concat(an_empty_one, n2));
    return T_NULL;
}

TValue_t test_sub(TVSlice_t args) {
    TValue_t gc s = T_NULL;
    _set(&s, __str_ct_somethin_1);
    printh(__str_ct_test_sub_2);
    TValue_t gc _tmp0 = T_NULL;
    _move(&_tmp0, CALL(sub, ((TVSlice_t){(TValue_t[]){s, TINT(5)}, 2})));
    printh(_tmp0);
    TValue_t gc _tmp1 = T_NULL;
    _move(&_tmp1, CALL(sub, ((TVSlice_t){(TValue_t[]){s, TINT(-5)}, 2})));
    printh(_tmp1);
    TValue_t gc _tmp2 = T_NULL;
    _move(&_tmp2, CALL(sub, ((TVSlice_t){(TValue_t[]){s, TINT(-4), TINT(-3)}, 3})));
    printh(_tmp2);
    TValue_t gc _tmp3 = T_NULL;
    _move(&_tmp3, CALL(sub, ((TVSlice_t){(TValue_t[]){s, TINT(-2), T_NULL}, 3})));
    printh(_tmp3);
    TValue_t gc _tmp4 = T_NULL;
    _move(&_tmp4, CALL(sub, ((TVSlice_t){(TValue_t[]){s, TINT(8), T_NULL}, 3})));
    printh(_tmp4);
    return T_NULL;
}

TValue_t test_concat(TVSlice_t args) {
    printh(__str_ct_a_3);
    printh(_concat(__str_ct_a_3, __str_ct_b_4));
    TValue_t gc ones = T_NULL;
    _set(&ones, __str_ct_str_5);
    TValue_t gc twos = T_NULL;
    _set(&twos, __str_ct_str_6);
    printh(_concat(ones, twos));
    printh(_concat(__str_ct_a_3, TINT(5)));
    printh(_concat(__str_ct_str_0, TINT(5)));
    return T_NULL;
}

TValue_t main(TVSlice_t args) {
    {
        TValue_t gc _tmp = T_NULL;
        _move(&_tmp, CALL(test_empty_thing, ((TVSlice_t){NULL, 0})));
    }
    {
        TValue_t gc _tmp = T_NULL;
        _move(&_tmp, CALL(test_sub, ((TVSlice_t){NULL, 0})));
    }
    {
        TValue_t gc _tmp = T_NULL;
        _move(&_tmp, CALL(test_concat, ((TVSlice_t){NULL, 0})));
    }
    _return(TINT(0));
}

TValue_t _lua_main(TVSlice_t args) {
    _store_const_strs(__str_consts, 7);

    return T_NULL;
}