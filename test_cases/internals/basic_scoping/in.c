#include "lua.h"
#include "lua_math.h"
#include "lua_table.h"
#include "stdlib.h"

TValue_t main(TVSlice_t args);
TValue_t _lua_main(TVSlice_t args);

TValue_t main(TVSlice_t args) {
    TValue_t gc b = T_NULL;
    _set(&b, TINT(1));
    TValue_t gc a = T_NULL;
    _set(&a, TINT(1));
    TValue_t gc _tmp0 = T_NULL;
    _move(&_tmp0, _add_fast(a, TINT(1)));
    TValue_t gc _tmp1 = T_NULL;
    _set(&_tmp1, T_NULL);
    if (__bool_fast(_tmp0)) {
            _move(&_tmp1, _add_fast(b, TINT(1)));
        } else {
            _set(&_tmp1, _tmp0);
        }
    if (__bool_fast(_tmp1)) {
            _set(&a, TINT(2));
        }
    _return(TINT(0));
}

TValue_t _lua_main(TVSlice_t args) {
    return T_NULL;
}