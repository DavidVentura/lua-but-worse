#include "lua.h"
#include "lua_math.h"
#include "lua_table.h"
#include "stdlib.h"

static const TValue_t __str_ct_x_0 = {.tag = STR, .str_idx = 0};

static const Str_t __str_consts[] = {
    CONSTSTR("x"),
};

TValue_t member;
TValue_t empty;

TValue_t main(TVSlice_t args);
TValue_t _lua_main(TVSlice_t args);

TValue_t main(TVSlice_t args) {
    TValue_t gc _tmp0 = T_NULL;
    _move(&_tmp0, TTAB(make_table(1)));
    set_tabvalue(_tmp0, __str_ct_x_0, TINT(1));
    _set(&member, _tmp0);
    TValue_t gc _tmp1 = T_NULL;
    _move(&_tmp1, TTAB(make_table(0)));
    _set(&empty, _tmp1);
    set_tabvalue(member, empty, TINT(5));
    printh(get_tabvalue(member, empty));
    _return(TINT(0));
}

TValue_t _lua_main(TVSlice_t args) {
    _store_const_strs(__str_consts, 1);

    return T_NULL;
}