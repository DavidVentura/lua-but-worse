#include "lua.h"
#include "lua_math.h"
#include "lua_table.h"
#include "stdlib.h"

static const TValue_t __str_ct_a_0 = {.tag = STR, .str_idx = 0};

static const Str_t __str_consts[] = {
    CONSTSTR("a"),
};

TValue_t a;
TValue_t b;
TValue_t c;
TValue_t d;
TValue_t e;
TValue_t o;
TValue_t u;

TValue_t main(TVSlice_t args);
TValue_t _lua_main(TVSlice_t args);

TValue_t main(TVSlice_t args) {
    TValue_t gc y = T_NULL;
    _set(&y, T_NULL);
    TValue_t gc x = T_NULL;
    _set(&x, TINT(1));
    _move(&x, _add_fast(x, TINT(2)));
    _set(&a, TINT(1));
    _set(&b, TINT(2));
    _move(&c, flr(TFIX(1, 0x8000)));
    _move(&d, flr(TFIX(2, 0x8000)));
    _set(&e, TINT(1));
    _set(&e, TINT(2));
    TValue_t gc _tmp0 = T_NULL;
    _move(&_tmp0, TTAB(make_table(0)));
    _set(&o, _tmp0);
    TValue_t gc _tmp1 = T_NULL;
    _move(&_tmp1, TTAB(make_table(1)));
    set_tabvalue(_tmp1, __str_ct_a_0, TINT(123));
    _set(&u, _tmp1);
    set_tabvalue(o, __str_ct_a_0, TINT(333));
    TValue_t gc oof = T_NULL;
    _set(&oof, TFIX(0, 0x8000));
    printh(_mult_fast(a, c));
    printh(_mult_fast(b, d));
    printh(e);
    printh(get_tabvalue(u, __str_ct_a_0));
    printh(get_tabvalue(o, __str_ct_a_0));
    printh(y);
    _return(TINT(0));
}

TValue_t _lua_main(TVSlice_t args) {
    _store_const_strs(__str_consts, 1);

    return T_NULL;
}