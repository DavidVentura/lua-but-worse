#include "lua.h"
#include "lua_math.h"
#include "lua_table.h"
#include "stdlib.h"

static const TValue_t __str_ct_double_e_0 = {.tag = STR, .str_idx = 0};

static const Str_t __str_consts[] = {
    CONSTSTR("double_enclosing fornum iterator"),
};

TValue_t whatever_func_fn(TVSlice_t args);
TValue_t test_double_enclosing_fornum_iterator(TVSlice_t args);
TValue_t main(TVSlice_t args);
TValue_t _lua_main(TVSlice_t args);

TValue_t whatever_func_fn(TVSlice_t args) {
    // Extract closure context
    TValue_t _closure_func = (args.num > 0) ? args.elems[args.num - 1] : T_NULL;
    TFunc_t* _func = GETTFUN(_closure_func);

    TValue_t* x = &_captured.captured[_func->captured_indices[0]].value;
    TValue_t* y = &_captured.captured[_func->captured_indices[1]].value;

    printh(_mult_fast(*x, *y));
    return T_NULL;
}

TValue_t test_double_enclosing_fornum_iterator(TVSlice_t args) {
    printh(__str_ct_double_e_0);
    {
            uint16_t _cap_idx_x = _alloc_captured(TINT(1));
            TValue_t* x = &_captured.captured[_cap_idx_x].value;
            TValue_t gc tmp_0 = T_NULL;
            _set(&tmp_0, TINT(2));
            while (__bool_fast(_leq(*x, tmp_0))) {
                        {
                                        uint16_t _cap_idx_y = _alloc_captured(TINT(1));
                                        TValue_t* y = &_captured.captured[_cap_idx_y].value;
                                        TValue_t gc tmp_1 = T_NULL;
                                        _set(&tmp_1, TINT(2));
                                        while (__bool_fast(_leq(*y, tmp_1))) {
                                                            TValue_t whatever_func = TCLOSURE(whatever_func_fn, 2);
                                                            set_closure_arg(whatever_func, 0, _cap_idx_x);
                                                            set_closure_arg(whatever_func, 1, _cap_idx_y);
                                                            {
                                                                TValue_t gc _tmp = T_NULL;
                                                                _move(&_tmp, CALL(whatever_func, ((TVSlice_t){NULL, 0})));
                                                            }
                                                            _move(y, _add(*y, TNUM8(1)));
                                                        }
                                    }
                        _move(x, _add(*x, TNUM8(1)));
                    }
        }
    return T_NULL;
}

TValue_t main(TVSlice_t args) {
    {
        TValue_t gc _tmp = T_NULL;
        _move(&_tmp, CALL(test_double_enclosing_fornum_iterator, ((TVSlice_t){NULL, 0})));
    }
    return T_NULL;
}

TValue_t _lua_main(TVSlice_t args) {
    _store_const_strs(__str_consts, 1);

    return T_NULL;
}