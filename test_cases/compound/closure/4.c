#include "lua.h"
#include "lua_math.h"
#include "lua_table.h"
#include "stdlib.h"

static const TValue_t __str_ct_newCount_0 = {.tag = STR, .str_idx = 0};

static const Str_t __str_consts[] = {
    CONSTSTR("newCounter"),
};

TValue_t c1;
TValue_t c2;

TValue_t test_returning_lambda(TVSlice_t args);
TValue_t _anon_0(TVSlice_t args);
TValue_t newCounter(TVSlice_t args);
TValue_t main(TVSlice_t args);
TValue_t _lua_main(TVSlice_t args);

TValue_t test_returning_lambda(TVSlice_t args) {
    printh(__str_ct_newCount_0);
    _move(&c1, CALL(newCounter, ((TVSlice_t){NULL, 0})));
    TValue_t gc _tmp0 = T_NULL;
    _move(&_tmp0, CALL(c1, ((TVSlice_t){NULL, 0})));
    printh(_tmp0);
    TValue_t gc _tmp1 = T_NULL;
    _move(&_tmp1, CALL(c1, ((TVSlice_t){NULL, 0})));
    printh(_tmp1);
    _move(&c2, CALL(newCounter, ((TVSlice_t){NULL, 0})));
    TValue_t gc _tmp2 = T_NULL;
    _move(&_tmp2, CALL(c2, ((TVSlice_t){NULL, 0})));
    printh(_tmp2);
    TValue_t gc _tmp3 = T_NULL;
    _move(&_tmp3, CALL(c1, ((TVSlice_t){NULL, 0})));
    printh(_tmp3);
    TValue_t gc _tmp4 = T_NULL;
    _move(&_tmp4, CALL(c2, ((TVSlice_t){NULL, 0})));
    printh(_tmp4);
    return T_NULL;
}

TValue_t _anon_0(TVSlice_t args) {
    // Extract closure context
    TValue_t _closure_func = (args.num > 0) ? args.elems[args.num - 1] : T_NULL;
    TFunc_t* _func = GETTFUN(_closure_func);

    TValue_t* i = &_captured.captured[_func->captured_indices[0]].value;

    _move(i, _add_fast(*i, TINT(1)));
    _return(*i);
}

TValue_t newCounter(TVSlice_t args) {
    uint16_t _cap_idx_i = _alloc_captured(TINT(0));
    TValue_t* i = &_captured.captured[_cap_idx_i].value;
    TValue_t _tmp5 = TCLOSURE(_anon_0, 1);
    set_closure_arg(_tmp5, 0, _cap_idx_i);
    _return(_tmp5);
}

TValue_t main(TVSlice_t args) {
    {
        TValue_t gc _tmp = T_NULL;
        _move(&_tmp, CALL(test_returning_lambda, ((TVSlice_t){NULL, 0})));
    }
    return T_NULL;
}

TValue_t _lua_main(TVSlice_t args) {
    _store_const_strs(__str_consts, 1);

    return T_NULL;
}