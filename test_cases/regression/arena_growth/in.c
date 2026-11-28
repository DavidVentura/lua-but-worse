#include "lua.h"
#include "lua_math.h"
#include "lua_table.h"
#include "stdlib.h"

TValue_t _anon_1(TVSlice_t args);
TValue_t main(TVSlice_t args);
TValue_t _lua_main(TVSlice_t args);

TValue_t _anon_1(TVSlice_t args) {
    // Extract closure context
    TValue_t _closure_func = (args.num > 0) ? args.elems[args.num - 1] : T_NULL;
    TFunc_t* _func = GETTFUN(_closure_func);

    TValue_t* captured = &_captured.captured[_func->captured_indices[0]].value;

    _return(*captured);
}

TValue_t main(TVSlice_t args) {
    TValue_t gc _tmp0 = T_NULL;
    _move(&_tmp0, TTAB(make_table(0)));
    TValue_t gc fns = T_NULL;
    _set(&fns, _tmp0);
    {
            TValue_t gc i = T_NULL;
            _set(&i, TINT(1));
            TValue_t gc tmp_0 = T_NULL;
            _set(&tmp_0, TINT(40));
            while (__bool_fast(_leq(i, tmp_0))) {
                        uint16_t _cap_idx_captured = _alloc_captured(_mult_fast(i, TINT(2)));
                        TValue_t* captured = &_captured.captured[_cap_idx_captured].value;
                        TValue_t _tmp1 = TCLOSURE(_anon_1, 1);
                        set_closure_arg(_tmp1, 0, _cap_idx_captured);
                        {
                            TValue_t gc _tmp = T_NULL;
                            _move(&_tmp, add(fns, _tmp1));
                        }
                        _move(&i, _add(i, TNUM8(1)));
                    }
        }
    TValue_t gc sum = T_NULL;
    _set(&sum, TINT(0));
    {
            TValue_t gc i = T_NULL;
            _set(&i, TINT(1));
            TValue_t gc tmp_2 = T_NULL;
            _set(&tmp_2, TINT(40));
            while (__bool_fast(_leq(i, tmp_2))) {
                        _move(&sum, _add_fast(sum, CALL(get_tabvalue(fns, i), ((TVSlice_t){NULL, 0}))));
                        _move(&i, _add(i, TNUM8(1)));
                    }
        }
    printh(sum);
    TValue_t gc _tmp2 = T_NULL;
    _move(&_tmp2, CALL(get_tabvalue(fns, TINT(1)), ((TVSlice_t){NULL, 0})));
    printh(_tmp2);
    TValue_t gc _tmp3 = T_NULL;
    _move(&_tmp3, CALL(get_tabvalue(fns, TINT(40)), ((TVSlice_t){NULL, 0})));
    printh(_tmp3);
    _return(TINT(0));
}

TValue_t _lua_main(TVSlice_t args) {
    return T_NULL;
}