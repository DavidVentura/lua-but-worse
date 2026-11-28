#include "lua.h"
#include "lua_math.h"
#include "lua_table.h"
#include "stdlib.h"

TValue_t deleted_tables(TVSlice_t args);
TValue_t main(TVSlice_t args);
TValue_t _lua_main(TVSlice_t args);

TValue_t deleted_tables(TVSlice_t args) {
    TValue_t gc _tmp0 = T_NULL;
    _move(&_tmp0, __internal_debug_tables_used());
    __internal_debug_assert_eq(_tmp0, TINT(0));
    TValue_t gc _tmp1 = T_NULL;
    _move(&_tmp1, TTAB(make_table(0)));
    TValue_t gc tab = T_NULL;
    _set(&tab, _tmp1);
    TValue_t gc _tmp2 = T_NULL;
    _move(&_tmp2, __internal_debug_tables_used());
    __internal_debug_assert_eq(_tmp2, TINT(1));
    {
            TValue_t gc i = T_NULL;
            _set(&i, TINT(1));
            TValue_t gc tmp_0 = T_NULL;
            _set(&tmp_0, TINT(5));
            while (__bool_fast(_leq(i, tmp_0))) {
                        TValue_t gc _tmp3 = T_NULL;
                        _move(&_tmp3, TTAB(make_table(0)));
                        set_tabvalue(tab, i, _tmp3);
                        _move(&i, _add(i, TNUM8(1)));
                    }
        }
    TValue_t gc _tmp4 = T_NULL;
    _move(&_tmp4, __internal_debug_tables_used());
    __internal_debug_assert_eq(_tmp4, TINT(6));
    {
            TValue_t gc i = T_NULL;
            _set(&i, TINT(1));
            TValue_t gc tmp_1 = T_NULL;
            _set(&tmp_1, TINT(5));
            while (__bool_fast(_leq(i, tmp_1))) {
                        {
                            TValue_t gc _tmp = T_NULL;
                            _move(&_tmp, CALL(deli, ((TVSlice_t){(TValue_t[]){tab, TINT(1)}, 2})));
                        }
                        _move(&i, _add(i, TNUM8(1)));
                    }
        }
    TValue_t gc _tmp5 = T_NULL;
    _move(&_tmp5, __internal_debug_tables_used());
    __internal_debug_assert_eq(_tmp5, TINT(1));
    return T_NULL;
}

TValue_t main(TVSlice_t args) {
    TValue_t gc _tmp6 = T_NULL;
    _move(&_tmp6, __internal_debug_tables_used());
    __internal_debug_assert_eq(_tmp6, TINT(0));
    {
        TValue_t gc _tmp = T_NULL;
        _move(&_tmp, CALL(deleted_tables, ((TVSlice_t){NULL, 0})));
    }
    TValue_t gc _tmp7 = T_NULL;
    _move(&_tmp7, __internal_debug_tables_used());
    __internal_debug_assert_eq(_tmp7, TINT(0));
    return T_NULL;
}

TValue_t _lua_main(TVSlice_t args) {
    return T_NULL;
}