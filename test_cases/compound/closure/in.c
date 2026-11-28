#include "lua.h"
#include "lua_math.h"
#include "lua_table.h"
#include "stdlib.h"

TValue_t a;

TValue_t _anon_0(TVSlice_t args);
TValue_t b_fn(TVSlice_t args);
TValue_t main(TVSlice_t args);
TValue_t _lua_main(TVSlice_t args);

TValue_t _anon_0(TVSlice_t args) {
    TValue_t x = (args.num > 0) ? args.elems[0] : T_NULL;

    // Extract closure context
    TValue_t _closure_func = (args.num > 1) ? args.elems[args.num - 1] : T_NULL;
    TFunc_t* _func = GETTFUN(_closure_func);

    TValue_t* captured = &_captured.captured[_func->captured_indices[0]].value;

    _return(_mult_fast(x, *captured));
}

TValue_t b_fn(TVSlice_t args) {
    // Extract closure context
    TValue_t _closure_func = (args.num > 0) ? args.elems[args.num - 1] : T_NULL;
    TFunc_t* _func = GETTFUN(_closure_func);

    TValue_t* captured = &_captured.captured[_func->captured_indices[0]].value;

    _set(captured, TINT(2));
    return T_NULL;
}

TValue_t main(TVSlice_t args) {
    uint16_t _cap_idx_captured = _alloc_captured(TINT(7));
    TValue_t* captured = &_captured.captured[_cap_idx_captured].value;
    TValue_t _tmp0 = TCLOSURE(_anon_0, 1);
    set_closure_arg(_tmp0, 0, _cap_idx_captured);
    _set(&a, _tmp0);
    TValue_t gc _tmp1 = T_NULL;
    _move(&_tmp1, CALL(a, ((TVSlice_t){(TValue_t[]){TINT(5)}, 1})));
    printh(_tmp1);
    _set(captured, TINT(1));
    TValue_t gc _tmp2 = T_NULL;
    _move(&_tmp2, CALL(a, ((TVSlice_t){(TValue_t[]){TINT(5)}, 1})));
    printh(_tmp2);
    TValue_t b = TCLOSURE(b_fn, 1);
    set_closure_arg(b, 0, _cap_idx_captured);
    {
        TValue_t gc _tmp = T_NULL;
        _move(&_tmp, CALL(b, ((TVSlice_t){NULL, 0})));
    }
    TValue_t gc _tmp3 = T_NULL;
    _move(&_tmp3, CALL(a, ((TVSlice_t){(TValue_t[]){TINT(5)}, 1})));
    printh(_tmp3);
    _return(TINT(0));
}

TValue_t _lua_main(TVSlice_t args) {
    return T_NULL;
}