#include "lua.h"
#include "lua_math.h"
#include "lua_table.h"
#include "stdlib.h"

static const TValue_t __str_ct_x_0 = {.tag = STR, .str_idx = 0};
static const TValue_t __str_ct_method_1 = {.tag = STR, .str_idx = 1};

static const Str_t __str_consts[] = {
    CONSTSTR("x"),
    CONSTSTR("method"),
};

TValue_t a;

TValue_t a_method(TVSlice_t args);
TValue_t main(TVSlice_t args);
TValue_t _lua_main(TVSlice_t args);

TValue_t a_method(TVSlice_t args) {
    TValue_t self = (args.num > 0) ? args.elems[0] : T_NULL;
    TValue_t value = (args.num > 1) ? args.elems[1] : T_NULL;

    set_tabvalue(self, __str_ct_x_0, value);
    _return(T_NULL);
}

TValue_t main(TVSlice_t args) {
    TValue_t gc _tmp0 = T_NULL;
    _move(&_tmp0, TTAB(make_table(0)));
    _set(&a, _tmp0);
    set_tabvalue(a, __str_ct_method_1, TFUN(a_method));
    printh(get_tabvalue(a, __str_ct_x_0));
    {
        TValue_t gc _tmp = T_NULL;
        _move(&_tmp, CALL(get_tabvalue(a, TSTR("method")), ((TVSlice_t){(TValue_t[]){a, TINT(5)}, 2})));
    }
    printh(get_tabvalue(a, __str_ct_x_0));
    _return(TINT(0));
}

TValue_t _lua_main(TVSlice_t args) {
    _store_const_strs(__str_consts, 2);

    return T_NULL;
}