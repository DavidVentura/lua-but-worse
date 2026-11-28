#include "lua.h"
#include "lua_math.h"
#include "lua_table.h"
#include "stdlib.h"

static const TValue_t __str_ct___index_0 = {.tag = STR, .str_idx = 0};
static const TValue_t __str_ct_x_1 = {.tag = STR, .str_idx = 1};
static const TValue_t __str_ct_y_2 = {.tag = STR, .str_idx = 2};
static const TValue_t __str_ct_len_3 = {.tag = STR, .str_idx = 3};
static const TValue_t __str_ct_a_4 = {.tag = STR, .str_idx = 4};
static const TValue_t __str_ct_normal_5 = {.tag = STR, .str_idx = 5};
static const TValue_t __str_ct_new_6 = {.tag = STR, .str_idx = 6};

static const Str_t __str_consts[] = {
    CONSTSTR("__index"),
    CONSTSTR("x"),
    CONSTSTR("y"),
    CONSTSTR("len"),
    CONSTSTR("a"),
    CONSTSTR("normal"),
    CONSTSTR("new"),
};

TValue_t vector;

TValue_t vector_len(TVSlice_t args);
TValue_t vector_normal(TVSlice_t args);
TValue_t vector_new(TVSlice_t args);
TValue_t main(TVSlice_t args);
TValue_t _lua_main(TVSlice_t args);

TValue_t vector_len(TVSlice_t args) {
    TValue_t self = (args.num > 0) ? args.elems[0] : T_NULL;

    _return(_sqrt(_add_fast(_mult_fast(get_tabvalue(self, __str_ct_x_1), get_tabvalue(self, __str_ct_x_1)), _mult_fast(get_tabvalue(self, __str_ct_y_2), get_tabvalue(self, __str_ct_y_2)))));
}

TValue_t vector_normal(TVSlice_t args) {
    TValue_t self = (args.num > 0) ? args.elems[0] : T_NULL;

    set_tabvalue(self, __str_ct_a_4, CALL(get_tabvalue(self, TSTR("len")), ((TVSlice_t){(TValue_t[]){self}, 1})));
    set_tabvalue(self, __str_ct_x_1, _div(get_tabvalue(self, __str_ct_x_1), CALL(get_tabvalue(self, TSTR("len")), ((TVSlice_t){(TValue_t[]){self}, 1}))));
    set_tabvalue(self, __str_ct_y_2, _div(get_tabvalue(self, __str_ct_y_2), CALL(get_tabvalue(self, TSTR("len")), ((TVSlice_t){(TValue_t[]){self}, 1}))));
    return T_NULL;
}

TValue_t vector_new(TVSlice_t args) {
    TValue_t x = (args.num > 0) ? args.elems[0] : T_NULL;
    TValue_t y = (args.num > 1) ? args.elems[1] : T_NULL;

    TValue_t gc _tmp1 = T_NULL;
    _move(&_tmp1, TTAB(make_table(2)));
    set_tabvalue(_tmp1, __str_ct_x_1, x);
    set_tabvalue(_tmp1, __str_ct_y_2, y);
    TValue_t gc o = T_NULL;
    _set(&o, _tmp1);
    setmetatable(o, vector);
    _return(o);
}

TValue_t main(TVSlice_t args) {
    TValue_t gc zero = T_NULL;
    _move(&zero, CALL(get_tabvalue(vector, __str_ct_new_6), ((TVSlice_t){(TValue_t[]){TINT(0), TINT(0)}, 2})));
    TValue_t gc _tmp2 = T_NULL;
    _move(&_tmp2, CALL(get_tabvalue(zero, TSTR("len")), ((TVSlice_t){(TValue_t[]){zero}, 1})));
    printh(_tmp2);
    TValue_t gc one = T_NULL;
    _move(&one, CALL(get_tabvalue(vector, __str_ct_new_6), ((TVSlice_t){(TValue_t[]){TINT(1), TINT(1)}, 2})));
    TValue_t gc _tmp3 = T_NULL;
    _move(&_tmp3, CALL(get_tabvalue(one, TSTR("len")), ((TVSlice_t){(TValue_t[]){one}, 1})));
    printh(_tmp3);
    _return(TINT(0));
}

TValue_t _lua_main(TVSlice_t args) {
    _store_const_strs(__str_consts, 7);

    TValue_t gc _tmp0 = T_NULL;
    _move(&_tmp0, TTAB(make_table(0)));
    _set(&vector, _tmp0);
    set_tabvalue(vector, __str_ct___index_0, vector);
    set_tabvalue(vector, __str_ct_len_3, TFUN(vector_len));
    set_tabvalue(vector, __str_ct_normal_5, TFUN(vector_normal));
    set_tabvalue(vector, __str_ct_new_6, TFUN(vector_new));
    return T_NULL;
}