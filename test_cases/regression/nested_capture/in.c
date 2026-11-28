#include "lua.h"
#include "lua_math.h"
#include "lua_table.h"
#include "stdlib.h"

TValue_t _anon_1(TVSlice_t args);
TValue_t _anon_0(TVSlice_t args);
TValue_t main(TVSlice_t args);
TValue_t _lua_main(TVSlice_t args);

TValue_t _anon_1(TVSlice_t args) {
    TValue_t b = (args.num > 0) ? args.elems[0] : T_NULL;

    // Extract closure context
    TValue_t _closure_func = (args.num > 1) ? args.elems[args.num - 1] : T_NULL;
    TFunc_t* _func = GETTFUN(_closure_func);

    TValue_t* out = &_captured.captured[_func->captured_indices[0]].value;
    TValue_t* a = &_captured.captured[_func->captured_indices[1]].value;

    {
        TValue_t gc _tmp = T_NULL;
        _move(&_tmp, add(*out, _add_fast(_mult_fast(*a, TINT(10)), b)));
    }
    return T_NULL;
}

TValue_t _anon_0(TVSlice_t args) {
    // Extract closure context
    TValue_t _closure_func = (args.num > 1) ? args.elems[args.num - 1] : T_NULL;
    TFunc_t* _func = GETTFUN(_closure_func);

    TValue_t* items = &_captured.captured[_func->captured_indices[0]].value;
    TValue_t* out = &_captured.captured[_func->captured_indices[1]].value;

    uint16_t _cap_idx_a = _alloc_captured((args.num > 0) ? args.elems[0] : T_NULL);
    TValue_t* a = &_captured.captured[_cap_idx_a].value;
    TValue_t _tmp2 = TCLOSURE(_anon_1, 2);
    set_closure_arg(_tmp2, 0, _func->captured_indices[1]);
    set_closure_arg(_tmp2, 1, _cap_idx_a);
    foreach(*items, _tmp2);
    return T_NULL;
}

TValue_t main(TVSlice_t args) {
    TValue_t gc _tmp0 = T_NULL;
    _move(&_tmp0, TTAB(make_table(0)));
    uint16_t _cap_idx_out = _alloc_captured(_tmp0);
    TValue_t* out = &_captured.captured[_cap_idx_out].value;
    TValue_t gc _tmp1 = T_NULL;
    _move(&_tmp1, TTAB(make_table(2)));
    set_tabvalue(_tmp1, TINT(1), TINT(1));
    set_tabvalue(_tmp1, TINT(2), TINT(2));
    uint16_t _cap_idx_items = _alloc_captured(_tmp1);
    TValue_t* items = &_captured.captured[_cap_idx_items].value;
    TValue_t _tmp3 = TCLOSURE(_anon_0, 2);
    set_closure_arg(_tmp3, 0, _cap_idx_items);
    set_closure_arg(_tmp3, 1, _cap_idx_out);
    foreach(*items, _tmp3);
    printh(_length(*out));
    printh(get_tabvalue(*out, TINT(1)));
    printh(get_tabvalue(*out, TINT(4)));
    _return(TINT(0));
}

TValue_t _lua_main(TVSlice_t args) {
    return T_NULL;
}