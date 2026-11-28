#include "lua.h"
#include "lua_math.h"
#include "lua_table.h"
#include "stdlib.h"

static const TValue_t __str_ct_x_0 = {.tag = STR, .str_idx = 0};
static const TValue_t __str_ct_y_1 = {.tag = STR, .str_idx = 1};
static const TValue_t __str_ct_new_2 = {.tag = STR, .str_idx = 2};

static const Str_t __str_consts[] = {
    CONSTSTR("x"),
    CONSTSTR("y"),
    CONSTSTR("new"),
};

TValue_t vector;

TValue_t vector_new(TVSlice_t args);
TValue_t main(TVSlice_t args);
TValue_t _lua_main(TVSlice_t args);

TValue_t vector_new(TVSlice_t args) {
    TValue_t x = (args.num > 0) ? args.elems[0] : T_NULL;
    TValue_t y = (args.num > 1) ? args.elems[1] : T_NULL;

    TValue_t gc _tmp1 = T_NULL;
    _move(&_tmp1, TTAB(make_table(2)));
    set_tabvalue(_tmp1, __str_ct_x_0, x);
    set_tabvalue(_tmp1, __str_ct_y_1, y);
    TValue_t gc o = T_NULL;
    _set(&o, _tmp1);
    setmetatable(o, vector);
    _return(o);
}

TValue_t main(TVSlice_t args) {
    TValue_t gc zero = T_NULL;
    _move(&zero, CALL(get_tabvalue(vector, __str_ct_new_2), ((TVSlice_t){(TValue_t[]){TINT(0), TINT(0)}, 2})));
    TValue_t gc one = T_NULL;
    _move(&one, CALL(get_tabvalue(vector, __str_ct_new_2), ((TVSlice_t){(TValue_t[]){TINT(1), TINT(1)}, 2})));
    printh(get_tabvalue(zero, __str_ct_x_0));
    printh(get_tabvalue(one, __str_ct_x_0));
    _return(TINT(0));
}

TValue_t _lua_main(TVSlice_t args) {
    _store_const_strs(__str_consts, 3);

    TValue_t gc _tmp0 = T_NULL;
    _move(&_tmp0, TTAB(make_table(0)));
    _set(&vector, _tmp0);
    set_tabvalue(vector, __str_ct_new_2, TFUN(vector_new));
    return T_NULL;
}