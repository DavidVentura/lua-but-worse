#include "lua.h"
#include "lua_math.h"
#include "lua_table.h"
#include "stdlib.h"

static const TValue_t __str_ct___index_0 = {.tag = STR, .str_idx = 0};
static const TValue_t __str_ct_x_1 = {.tag = STR, .str_idx = 1};
static const TValue_t __str_ct_y_2 = {.tag = STR, .str_idx = 2};
static const TValue_t __str_ct_new_3 = {.tag = STR, .str_idx = 3};
static const TValue_t __str_ct___add_4 = {.tag = STR, .str_idx = 4};
static const TValue_t __str_ct___sub_5 = {.tag = STR, .str_idx = 5};

static const Str_t __str_consts[] = {
    CONSTSTR("__index"),
    CONSTSTR("x"),
    CONSTSTR("y"),
    CONSTSTR("new"),
    CONSTSTR("__add"),
    CONSTSTR("__sub"),
};

TValue_t vector;

TValue_t vector_new(TVSlice_t args);
TValue_t vector___add(TVSlice_t args);
TValue_t vector___sub(TVSlice_t args);
TValue_t main(TVSlice_t args);
TValue_t _lua_main(TVSlice_t args);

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

TValue_t vector___add(TVSlice_t args) {
    TValue_t v0 = (args.num > 0) ? args.elems[0] : T_NULL;
    TValue_t v1 = (args.num > 1) ? args.elems[1] : T_NULL;

    TValue_t gc v = T_NULL;
    _move(&v, CALL(get_tabvalue(vector, __str_ct_new_3), ((TVSlice_t){(TValue_t[]){TINT(0), TINT(0)}, 2})));
    set_tabvalue(v, __str_ct_x_1, _add_fast(get_tabvalue(v0, __str_ct_x_1), get_tabvalue(v1, __str_ct_x_1)));
    set_tabvalue(v, __str_ct_y_2, _add_fast(get_tabvalue(v0, __str_ct_y_2), get_tabvalue(v1, __str_ct_y_2)));
    _return(v);
}

TValue_t vector___sub(TVSlice_t args) {
    TValue_t v0 = (args.num > 0) ? args.elems[0] : T_NULL;
    TValue_t v1 = (args.num > 1) ? args.elems[1] : T_NULL;

    TValue_t gc v = T_NULL;
    _move(&v, CALL(get_tabvalue(vector, __str_ct_new_3), ((TVSlice_t){(TValue_t[]){TINT(0), TINT(0)}, 2})));
    set_tabvalue(v, __str_ct_x_1, _sub_fast(get_tabvalue(v0, __str_ct_x_1), get_tabvalue(v1, __str_ct_x_1)));
    set_tabvalue(v, __str_ct_y_2, _sub_fast(get_tabvalue(v0, __str_ct_y_2), get_tabvalue(v1, __str_ct_y_2)));
    _return(v);
}

TValue_t main(TVSlice_t args) {
    TValue_t gc v1 = T_NULL;
    _move(&v1, CALL(get_tabvalue(vector, __str_ct_new_3), ((TVSlice_t){(TValue_t[]){TINT(5), TINT(3)}, 2})));
    TValue_t gc v2 = T_NULL;
    _move(&v2, CALL(get_tabvalue(vector, __str_ct_new_3), ((TVSlice_t){(TValue_t[]){TINT(1), TINT(2)}, 2})));
    TValue_t gc delta = T_NULL;
    _move(&delta, _sub_fast(v1, v2));
    printh(get_tabvalue(delta, __str_ct_x_1));
    printh(get_tabvalue(delta, __str_ct_y_2));
    TValue_t gc added = T_NULL;
    _move(&added, _add_fast(v1, v2));
    printh(get_tabvalue(added, __str_ct_x_1));
    printh(get_tabvalue(added, __str_ct_y_2));
    _return(TINT(0));
}

TValue_t _lua_main(TVSlice_t args) {
    _store_const_strs(__str_consts, 6);

    TValue_t gc _tmp0 = T_NULL;
    _move(&_tmp0, TTAB(make_table(0)));
    _set(&vector, _tmp0);
    set_tabvalue(vector, __str_ct___index_0, vector);
    set_tabvalue(vector, __str_ct_new_3, TFUN(vector_new));
    set_tabvalue(vector, __str_ct___add_4, TFUN(vector___add));
    set_tabvalue(vector, __str_ct___sub_5, TFUN(vector___sub));
    return T_NULL;
}