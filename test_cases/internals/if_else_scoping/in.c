#include "lua.h"
#include "lua_math.h"
#include "lua_table.h"
#include "stdlib.h"

static const TValue_t __str_ct_____0 = {.tag = STR, .str_idx = 0};

static const Str_t __str_consts[] = {
    CONSTSTR("---"),
};

TValue_t test_if_else_same_name(TVSlice_t args);
TValue_t test_if_else_outer_access(TVSlice_t args);
TValue_t test_nested_if(TVSlice_t args);
TValue_t test_elseif_scoping(TVSlice_t args);
TValue_t test_while_scoping(TVSlice_t args);
TValue_t main(TVSlice_t args);
TValue_t _lua_main(TVSlice_t args);

TValue_t test_if_else_same_name(TVSlice_t args) {
    TValue_t gc outer = T_NULL;
    _set(&outer, TINT(1));
    if (__bool_fast(T_TRUE)) {
            TValue_t gc x = T_NULL;
            _set(&x, TINT(10));
            printh(x);
        } else {
            TValue_t gc x = T_NULL;
            _set(&x, TINT(20));
            printh(x);
        }
    return T_NULL;
}

TValue_t test_if_else_outer_access(TVSlice_t args) {
    TValue_t gc a = T_NULL;
    _set(&a, TINT(100));
    if (__bool_fast(T_TRUE)) {
            TValue_t gc a = T_NULL;
            _set(&a, TINT(200));
            printh(a);
        } else {
            TValue_t gc a = T_NULL;
            _set(&a, TINT(300));
            printh(a);
        }
    printh(a);
    return T_NULL;
}

TValue_t test_nested_if(TVSlice_t args) {
    TValue_t gc val = T_NULL;
    _set(&val, TINT(1));
    if (__bool_fast(T_TRUE)) {
            TValue_t gc val = T_NULL;
            _set(&val, TINT(2));
            printh(val);
            if (__bool_fast(T_TRUE)) {
                        TValue_t gc val = T_NULL;
                        _set(&val, TINT(3));
                        printh(val);
                    }
            printh(val);
        }
    printh(val);
    return T_NULL;
}

TValue_t test_elseif_scoping(TVSlice_t args) {
    TValue_t gc x = T_NULL;
    _set(&x, TINT(0));
    if (__bool_fast(T_FALSE)) {
            TValue_t gc x = T_NULL;
            _set(&x, TINT(1));
            printh(x);
        } else {
            if (__bool_fast(T_FALSE)) {
                        TValue_t gc x = T_NULL;
                        _set(&x, TINT(2));
                        printh(x);
                    } else {
                        if (__bool_fast(T_TRUE)) {
                                        TValue_t gc x = T_NULL;
                                        _set(&x, TINT(3));
                                        printh(x);
                                    } else {
                                        TValue_t gc x = T_NULL;
                                        _set(&x, TINT(4));
                                        printh(x);
                                    }
                    }
        }
    printh(x);
    return T_NULL;
}

TValue_t test_while_scoping(TVSlice_t args) {
    TValue_t gc i = T_NULL;
    _set(&i, TINT(0));
    while (__bool_fast(_lt_fast(i, TINT(3)))) {
            TValue_t gc x = T_NULL;
            _move(&x, _mult_fast(i, TINT(10)));
            printh(x);
            _move(&i, _add_fast(i, TINT(1)));
        }
    printh(i);
    return T_NULL;
}

TValue_t main(TVSlice_t args) {
    {
        TValue_t gc _tmp = T_NULL;
        _move(&_tmp, CALL(test_if_else_same_name, ((TVSlice_t){NULL, 0})));
    }
    printh(__str_ct_____0);
    {
        TValue_t gc _tmp = T_NULL;
        _move(&_tmp, CALL(test_if_else_outer_access, ((TVSlice_t){NULL, 0})));
    }
    printh(__str_ct_____0);
    {
        TValue_t gc _tmp = T_NULL;
        _move(&_tmp, CALL(test_nested_if, ((TVSlice_t){NULL, 0})));
    }
    printh(__str_ct_____0);
    {
        TValue_t gc _tmp = T_NULL;
        _move(&_tmp, CALL(test_elseif_scoping, ((TVSlice_t){NULL, 0})));
    }
    printh(__str_ct_____0);
    {
        TValue_t gc _tmp = T_NULL;
        _move(&_tmp, CALL(test_while_scoping, ((TVSlice_t){NULL, 0})));
    }
    _return(TINT(0));
}

TValue_t _lua_main(TVSlice_t args) {
    _store_const_strs(__str_consts, 1);

    return T_NULL;
}