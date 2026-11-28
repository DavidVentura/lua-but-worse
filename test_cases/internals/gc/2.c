#include "lua.h"
#include "lua_math.h"
#include "lua_table.h"
#include "stdlib.h"

static const TValue_t __str_ct_field_0 = {.tag = STR, .str_idx = 0};

static const Str_t __str_consts[] = {
    CONSTSTR("field"),
};

TValue_t returned_tables_1(TVSlice_t args);
TValue_t _nested_returned_tables(TVSlice_t args);
TValue_t nested_returned_tables(TVSlice_t args);
TValue_t main(TVSlice_t args);
TValue_t _lua_main(TVSlice_t args);

TValue_t returned_tables_1(TVSlice_t args) {
    TValue_t gc _tmp0 = T_NULL;
    _move(&_tmp0, TTAB(make_table(1)));
    set_tabvalue(_tmp0, __str_ct_field_0, TINT(1));
    TValue_t gc var = T_NULL;
    _set(&var, _tmp0);
    _return(var);
}

TValue_t _nested_returned_tables(TVSlice_t args) {
    TValue_t gc _tmp1 = T_NULL;
    _move(&_tmp1, __internal_debug_tables_used());
    __internal_debug_assert_eq(_tmp1, TINT(0));
    TValue_t gc t = T_NULL;
    _move(&t, CALL(returned_tables_1, ((TVSlice_t){NULL, 0})));
    TValue_t gc _tmp2 = T_NULL;
    _move(&_tmp2, __internal_debug_tables_used());
    __internal_debug_assert_eq(_tmp2, TINT(1));
    return T_NULL;
}

TValue_t nested_returned_tables(TVSlice_t args) {
    TValue_t gc _tmp3 = T_NULL;
    _move(&_tmp3, __internal_debug_tables_used());
    __internal_debug_assert_eq(_tmp3, TINT(0));
    {
        TValue_t gc _tmp = T_NULL;
        _move(&_tmp, CALL(_nested_returned_tables, ((TVSlice_t){NULL, 0})));
    }
    TValue_t gc _tmp4 = T_NULL;
    _move(&_tmp4, __internal_debug_tables_used());
    __internal_debug_assert_eq(_tmp4, TINT(0));
    return T_NULL;
}

TValue_t main(TVSlice_t args) {
    {
        TValue_t gc _tmp = T_NULL;
        _move(&_tmp, CALL(nested_returned_tables, ((TVSlice_t){NULL, 0})));
    }
    return T_NULL;
}

TValue_t _lua_main(TVSlice_t args) {
    _store_const_strs(__str_consts, 1);

    return T_NULL;
}