#include "lua.h"
#include "lua_math.h"
#include "lua_table.h"
#include "stdlib.h"

static const TValue_t __str_ct______0 = {.tag = STR, .str_idx = 0};
static const TValue_t __str_ct_visible_1 = {.tag = STR, .str_idx = 1};
static const TValue_t __str_ct_visible2_2 = {.tag = STR, .str_idx = 2};
static const TValue_t __str_ct_also_vis_3 = {.tag = STR, .str_idx = 3};
static const TValue_t __str_ct_NOT_visi_4 = {.tag = STR, .str_idx = 4};
static const TValue_t __str_ct_also_NOT_5 = {.tag = STR, .str_idx = 5};
static const TValue_t __str_ct_AND_NOT__6 = {.tag = STR, .str_idx = 6};
static const TValue_t __str_ct_OR_NOT_V_7 = {.tag = STR, .str_idx = 7};
static const TValue_t __str_ct_yep_8 = {.tag = STR, .str_idx = 8};

static const Str_t __str_consts[] = {
    CONSTSTR("----"),
    CONSTSTR("visible"),
    CONSTSTR("visible2"),
    CONSTSTR("also visible"),
    CONSTSTR("NOT visible"),
    CONSTSTR("also NOT visible"),
    CONSTSTR("AND-NOT VISIBLE"),
    CONSTSTR("OR-NOT VISIBLE"),
    CONSTSTR("yep"),
};

TValue_t a;

TValue_t main(TVSlice_t args);
TValue_t _lua_main(TVSlice_t args);

TValue_t main(TVSlice_t args) {
    TValue_t gc _tmp0 = T_NULL;
    _set(&_tmp0, TINT(4));
    TValue_t gc _tmp1 = T_NULL;
    _set(&_tmp1, T_NULL);
    if (__bool_fast(_tmp0)) {
            _set(&_tmp1, TINT(5));
        } else {
            _set(&_tmp1, _tmp0);
        }
    TValue_t gc _tmp2 = T_NULL;
    _set(&_tmp2, _tmp1);
    TValue_t gc _tmp3 = T_NULL;
    _set(&_tmp3, T_NULL);
    if (__bool_fast(_tmp2)) {
            _set(&_tmp3, TINT(6));
        } else {
            _set(&_tmp3, _tmp2);
        }
    _set(&a, _tmp3);
    printh(a);
    TValue_t gc _tmp4 = T_NULL;
    _set(&_tmp4, T_NULL);
    TValue_t gc _tmp5 = T_NULL;
    _set(&_tmp5, T_NULL);
    if (__bool_fast(_tmp4)) {
            _set(&_tmp5, TINT(13));
        } else {
            _set(&_tmp5, _tmp4);
        }
    _set(&a, _tmp5);
    printh(a);
    TValue_t gc _tmp6 = T_NULL;
    _set(&_tmp6, T_FALSE);
    TValue_t gc _tmp7 = T_NULL;
    _set(&_tmp7, T_NULL);
    if (__bool_fast(_tmp6)) {
            _set(&_tmp7, TINT(13));
        } else {
            _set(&_tmp7, _tmp6);
        }
    _set(&a, _tmp7);
    printh(a);
    TValue_t gc _tmp8 = T_NULL;
    _set(&_tmp8, TINT(4));
    TValue_t gc _tmp9 = T_NULL;
    _set(&_tmp9, T_NULL);
    if (__bool_fast(_tmp8)) {
            _set(&_tmp9, _tmp8);
        } else {
            _set(&_tmp9, TINT(5));
        }
    _set(&a, _tmp9);
    printh(a);
    TValue_t gc _tmp10 = T_NULL;
    _set(&_tmp10, T_FALSE);
    TValue_t gc _tmp11 = T_NULL;
    _set(&_tmp11, T_NULL);
    if (__bool_fast(_tmp10)) {
            _set(&_tmp11, _tmp10);
        } else {
            _set(&_tmp11, TINT(5));
        }
    _set(&a, _tmp11);
    printh(a);
    printh(__str_ct______0);
    TValue_t gc _tmp12 = T_NULL;
    _set(&_tmp12, TINT(5));
    TValue_t gc _tmp13 = T_NULL;
    _set(&_tmp13, T_NULL);
    if (__bool_fast(_tmp12)) {
            _move(&_tmp13, printh(__str_ct_visible_1));
        } else {
            _set(&_tmp13, _tmp12);
        }
    _set(&a, _tmp13);
    TValue_t gc _tmp14 = T_NULL;
    _set(&_tmp14, TINT(5));
    TValue_t gc _tmp15 = T_NULL;
    _set(&_tmp15, T_NULL);
    if (__bool_fast(_tmp14)) {
            _move(&_tmp15, printh(__str_ct_visible2_2));
        } else {
            _set(&_tmp15, _tmp14);
        }
    TValue_t gc _tmp16 = T_NULL;
    _set(&_tmp16, _tmp15);
    TValue_t gc _tmp17 = T_NULL;
    _set(&_tmp17, T_NULL);
    if (__bool_fast(_tmp16)) {
            _move(&_tmp17, printh(__str_ct_also_vis_3));
        } else {
            _set(&_tmp17, _tmp16);
        }
    _set(&a, _tmp17);
    TValue_t gc _tmp18 = T_NULL;
    _set(&_tmp18, T_FALSE);
    TValue_t gc _tmp19 = T_NULL;
    _set(&_tmp19, T_NULL);
    if (__bool_fast(_tmp18)) {
            _move(&_tmp19, printh(__str_ct_NOT_visi_4));
        } else {
            _set(&_tmp19, _tmp18);
        }
    TValue_t gc _tmp20 = T_NULL;
    _set(&_tmp20, _tmp19);
    TValue_t gc _tmp21 = T_NULL;
    _set(&_tmp21, T_NULL);
    if (__bool_fast(_tmp20)) {
            _move(&_tmp21, printh(__str_ct_also_NOT_5));
        } else {
            _set(&_tmp21, _tmp20);
        }
    _set(&a, _tmp21);
    TValue_t gc _tmp22 = T_NULL;
    _set(&_tmp22, T_FALSE);
    TValue_t gc _tmp23 = T_NULL;
    _set(&_tmp23, T_NULL);
    if (__bool_fast(_tmp22)) {
            _move(&_tmp23, printh(__str_ct_AND_NOT__6));
        } else {
            _set(&_tmp23, _tmp22);
        }
    _set(&a, _tmp23);
    TValue_t gc _tmp24 = T_NULL;
    _set(&_tmp24, T_TRUE);
    TValue_t gc _tmp25 = T_NULL;
    _set(&_tmp25, T_NULL);
    if (__bool_fast(_tmp24)) {
            _set(&_tmp25, _tmp24);
        } else {
            _move(&_tmp25, printh(__str_ct_OR_NOT_V_7));
        }
    _set(&a, _tmp25);
    TValue_t gc _tmp26 = T_NULL;
    _set(&_tmp26, TINT(4));
    TValue_t gc _tmp27 = T_NULL;
    _set(&_tmp27, T_NULL);
    if (__bool_fast(_tmp26)) {
            _set(&_tmp27, TINT(5));
        } else {
            _set(&_tmp27, _tmp26);
        }
    TValue_t gc _tmp28 = T_NULL;
    _set(&_tmp28, _tmp27);
    TValue_t gc _tmp29 = T_NULL;
    _set(&_tmp29, T_NULL);
    if (__bool_fast(_tmp28)) {
            _set(&_tmp29, TINT(6));
        } else {
            _set(&_tmp29, _tmp28);
        }
    if (__bool_fast(_tmp29)) {
            printh(__str_ct_yep_8);
        }
    _return(TINT(0));
}

TValue_t _lua_main(TVSlice_t args) {
    _store_const_strs(__str_consts, 9);

    return T_NULL;
}