#include "lua.h"
#include "lua_math.h"
#include "lua_table.h"
#include "stdlib.h"

static const TValue_t __str_ct_x_0 = {.tag = STR, .str_idx = 0};
static const TValue_t __str_ct_y_1 = {.tag = STR, .str_idx = 1};

static const Str_t __str_consts[] = {
    CONSTSTR("x"),
    CONSTSTR("y"),
};

TValue_t particles;

TValue_t add_particle(TVSlice_t args);
TValue_t _anon_0(TVSlice_t args);
TValue_t main(TVSlice_t args);
TValue_t _lua_main(TVSlice_t args);

TValue_t add_particle(TVSlice_t args) {
    TValue_t x = (args.num > 0) ? args.elems[0] : T_NULL;
    TValue_t y = (args.num > 1) ? args.elems[1] : T_NULL;

    TValue_t gc _tmp1 = T_NULL;
    _move(&_tmp1, TTAB(make_table(2)));
    set_tabvalue(_tmp1, __str_ct_x_0, x);
    set_tabvalue(_tmp1, __str_ct_y_1, y);
    {
        TValue_t gc _tmp = T_NULL;
        _move(&_tmp, add(particles, _tmp1));
    }
    return T_NULL;
}

TValue_t _anon_0(TVSlice_t args) {
    TValue_t particle = (args.num > 0) ? args.elems[0] : T_NULL;

    printh(get_tabvalue(particle, __str_ct_x_0));
    printh(get_tabvalue(particle, __str_ct_y_1));
    return T_NULL;
}

TValue_t main(TVSlice_t args) {
    {
        TValue_t gc _tmp = T_NULL;
        _move(&_tmp, CALL(add_particle, ((TVSlice_t){(TValue_t[]){TINT(1), TINT(5)}, 2})));
    }
    foreach(particles, TFUN(_anon_0));
    _return(TINT(0));
}

TValue_t _lua_main(TVSlice_t args) {
    _store_const_strs(__str_consts, 2);

    TValue_t gc _tmp0 = T_NULL;
    _move(&_tmp0, TTAB(make_table(0)));
    _set(&particles, _tmp0);
    return T_NULL;
}