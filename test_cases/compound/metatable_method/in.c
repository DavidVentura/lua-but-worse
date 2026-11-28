#include "lua.h"
#include "lua_math.h"
#include "lua_table.h"
#include "stdlib.h"

static const TValue_t __str_ct___index_0 = {.tag = STR, .str_idx = 0};
static const TValue_t __str_ct_x_1 = {.tag = STR, .str_idx = 1};
static const TValue_t __str_ct_method_2 = {.tag = STR, .str_idx = 2};

static const Str_t __str_consts[] = {
    CONSTSTR("__index"),
    CONSTSTR("x"),
    CONSTSTR("method"),
};

TValue_t a;
TValue_t b;

TValue_t a_method(TVSlice_t args);
TValue_t main(TVSlice_t args);
TValue_t _lua_main(TVSlice_t args);

TValue_t a_method(TVSlice_t args) {
    TValue_t self = (args.num > 0) ? args.elems[0] : T_NULL;

    set_tabvalue(self, __str_ct_x_1, TINT(5));
    _return(T_NULL);
}

TValue_t main(TVSlice_t args) {
    TValue_t gc _tmp0 = T_NULL;
    _move(&_tmp0, TTAB(make_table(0)));
    _set(&a, _tmp0);
    set_tabvalue(a, __str_ct___index_0, a);
    set_tabvalue(a, __str_ct_method_2, TFUN(a_method));
    TValue_t gc _tmp1 = T_NULL;
    _move(&_tmp1, TTAB(make_table(0)));
    _set(&b, _tmp1);
    setmetatable(b, a);
    {
        TValue_t gc _tmp = T_NULL;
        _move(&_tmp, CALL(get_tabvalue(b, TSTR("method")), ((TVSlice_t){(TValue_t[]){b}, 1})));
    }
    printh(get_tabvalue(a, __str_ct_x_1));
    printh(get_tabvalue(b, __str_ct_x_1));
    {
        TValue_t gc _tmp = T_NULL;
        _move(&_tmp, CALL(get_tabvalue(a, TSTR("method")), ((TVSlice_t){(TValue_t[]){a}, 1})));
    }
    printh(get_tabvalue(a, __str_ct_x_1));
    printh(get_tabvalue(b, __str_ct_x_1));
    _return(TINT(0));
}

TValue_t _lua_main(TVSlice_t args) {
    _store_const_strs(__str_consts, 3);

    return T_NULL;
}