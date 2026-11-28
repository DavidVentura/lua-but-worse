#include "lua.h"
#include "lua_math.h"
#include "lua_table.h"
#include "stdlib.h"

static const TValue_t __str_ct_a_0 = {.tag = STR, .str_idx = 0};
static const TValue_t __str_ct_b_1 = {.tag = STR, .str_idx = 1};
static const TValue_t __str_ct_c_2 = {.tag = STR, .str_idx = 2};
static const TValue_t __str_ct_d_3 = {.tag = STR, .str_idx = 3};
static const TValue_t __str_ct_e_4 = {.tag = STR, .str_idx = 4};
static const TValue_t __str_ct_f_5 = {.tag = STR, .str_idx = 5};
static const TValue_t __str_ct_ipairs_o_6 = {.tag = STR, .str_idx = 6};
static const TValue_t __str_ct_ipairs_o_7 = {.tag = STR, .str_idx = 7};
static const TValue_t __str_ct_n_8 = {.tag = STR, .str_idx = 8};
static const TValue_t __str_ct_x_9 = {.tag = STR, .str_idx = 9};
static const TValue_t __str_ct_y_10 = {.tag = STR, .str_idx = 10};

static const Str_t __str_consts[] = {
    CONSTSTR("a"),
    CONSTSTR("b"),
    CONSTSTR("c"),
    CONSTSTR("d"),
    CONSTSTR("e"),
    CONSTSTR("f"),
    CONSTSTR("ipairs over fib table"),
    CONSTSTR("ipairs over num table"),
    CONSTSTR("n"),
    CONSTSTR("x"),
    CONSTSTR("y"),
};

TValue_t main(TVSlice_t args);
TValue_t _lua_main(TVSlice_t args);

TValue_t main(TVSlice_t args) {
    TValue_t gc _tmp0 = T_NULL;
    _move(&_tmp0, TTAB(make_table(6)));
    set_tabvalue(_tmp0, __str_ct_a_0, TINT(1));
    set_tabvalue(_tmp0, __str_ct_b_1, TINT(1));
    set_tabvalue(_tmp0, __str_ct_c_2, TINT(2));
    set_tabvalue(_tmp0, __str_ct_d_3, TINT(3));
    set_tabvalue(_tmp0, __str_ct_e_4, TINT(5));
    set_tabvalue(_tmp0, __str_ct_f_5, TINT(8));
    TValue_t gc tab = T_NULL;
    _set(&tab, _tmp0);
    {
            TValue_t gc _iter = T_NULL;
            _set(&_iter, tab);
            Table_t* _tab = GETTAB(_iter);
            uint16_t tmp_0 = _tab->kvp.len;
            for (uint16_t __i = 0; (__i < tmp_0); __i++) {
                        TValue_t k = _get_key_at(_tab, __i);
                        if ((k.tag != NUL)) {
                                        TValue_t v = _get_val_at(_tab, __i);
                                        printh(k);
                                        printh(v);
                                    }
                    }
        }
    printh(__str_ct_ipairs_o_6);
    {
            TValue_t gc _iter = T_NULL;
            _set(&_iter, tab);
            int16_t tmp_1 = _sequential_until(_iter);
            for (int16_t __i = 1; (__i <= tmp_1); __i++) {
                        TValue_t gc k = T_NULL;
                        _set(&k, TINT(__i));
                        TValue_t gc v = T_NULL;
                        _move(&v, get_tabvalue(_iter, k));
                        printh(k);
                        printh(v);
                    }
        }
    printh(__str_ct_ipairs_o_7);
    TValue_t gc _tmp1 = T_NULL;
    _move(&_tmp1, TTAB(make_table(6)));
    set_tabvalue(_tmp1, TINT(1), TINT(123));
    set_tabvalue(_tmp1, TINT(2), TINT(456));
    set_tabvalue(_tmp1, __str_ct_n_8, TINT(42));
    set_tabvalue(_tmp1, __str_ct_x_9, TINT(100));
    set_tabvalue(_tmp1, __str_ct_y_10, TINT(200));
    set_tabvalue(_tmp1, TINT(3), TINT(789));
    TValue_t gc numtab = T_NULL;
    _set(&numtab, _tmp1);
    {
            TValue_t gc _iter = T_NULL;
            _set(&_iter, numtab);
            int16_t tmp_2 = _sequential_until(_iter);
            for (int16_t __i = 1; (__i <= tmp_2); __i++) {
                        TValue_t gc k = T_NULL;
                        _set(&k, TINT(__i));
                        TValue_t gc v = T_NULL;
                        _move(&v, get_tabvalue(_iter, k));
                        printh(v);
                    }
        }
    _return(TINT(0));
}

TValue_t _lua_main(TVSlice_t args) {
    _store_const_strs(__str_consts, 11);

    return T_NULL;
}