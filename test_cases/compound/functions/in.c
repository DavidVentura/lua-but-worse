#include "lua.h"
#include "lua_math.h"
#include "lua_table.h"
#include "stdlib.h"

static const TValue_t __str_ct_works_in_0 = {.tag = STR, .str_idx = 0};
static const TValue_t __str_ct_f_1 = {.tag = STR, .str_idx = 1};
static const TValue_t __str_ct_index_2 = {.tag = STR, .str_idx = 2};
static const TValue_t __str_ct_works_in_3 = {.tag = STR, .str_idx = 3};

static const Str_t __str_consts[] = {
    CONSTSTR("works inside a table"),
    CONSTSTR("f"),
    CONSTSTR("index"),
    CONSTSTR("works inside a table, via hashmap"),
};

TValue_t g;
TValue_t captured;
TValue_t a;
TValue_t b;
TValue_t c;
TValue_t v;

TValue_t _anon_0(TVSlice_t args);
TValue_t _anon_1(TVSlice_t args);
TValue_t _anon_2(TVSlice_t args);
TValue_t _anon_3(TVSlice_t args);
TValue_t _anon_4(TVSlice_t args);
TValue_t main(TVSlice_t args);
TValue_t _lua_main(TVSlice_t args);

TValue_t _anon_0(TVSlice_t args) {
    TValue_t par = (args.num > 0) ? args.elems[0] : T_NULL;

    printh(par);
    return T_NULL;
}

TValue_t _anon_1(TVSlice_t args) {
    TValue_t x = (args.num > 0) ? args.elems[0] : T_NULL;

    _return(_mult_fast(x, captured));
}

TValue_t _anon_2(TVSlice_t args) {
    TValue_t x = (args.num > 0) ? args.elems[0] : T_NULL;
    TValue_t y = (args.num > 1) ? args.elems[1] : T_NULL;

    _return(_mult_fast(x, y));
}

TValue_t _anon_3(TVSlice_t args) {
    _return(__str_ct_works_in_0);
}

TValue_t _anon_4(TVSlice_t args) {
    _return(__str_ct_works_in_3);
}

TValue_t main(TVSlice_t args) {
    _set(&captured, TINT(7));
    _set(&a, TFUN(_anon_1));
    TValue_t gc _tmp0 = T_NULL;
    _move(&_tmp0, CALL(a, ((TVSlice_t){(TValue_t[]){TINT(5)}, 1})));
    printh(_tmp0);
    _set(&b, TFUN(_anon_2));
    TValue_t gc _tmp1 = T_NULL;
    _move(&_tmp1, CALL(b, ((TVSlice_t){(TValue_t[]){TINT(5), TINT(6)}, 2})));
    printh(_tmp1);
    TValue_t gc _tmp2 = T_NULL;
    _move(&_tmp2, TTAB(make_table(0)));
    _set(&c, _tmp2);
    set_tabvalue(c, __str_ct_f_1, TFUN(_anon_3));
    TValue_t gc _tmp3 = T_NULL;
    _move(&_tmp3, CALL(get_tabvalue(c, __str_ct_f_1), ((TVSlice_t){NULL, 0})));
    printh(_tmp3);
    _set(&v, __str_ct_index_2);
    set_tabvalue(c, v, TFUN(_anon_4));
    TValue_t gc _tmp4 = T_NULL;
    _move(&_tmp4, CALL(get_tabvalue(c, v), ((TVSlice_t){NULL, 0})));
    printh(_tmp4);
    {
        TValue_t gc _tmp = T_NULL;
        _move(&_tmp, CALL(g, ((TVSlice_t){(TValue_t[]){TINT(55)}, 1})));
    }
    _return(TINT(0));
}

TValue_t _lua_main(TVSlice_t args) {
    _store_const_strs(__str_consts, 4);

    _set(&g, TFUN(_anon_0));
    return T_NULL;
}