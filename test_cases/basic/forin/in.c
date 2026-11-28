#include "lua.h"
#include "lua_math.h"
#include "lua_table.h"
#include "stdlib.h"

TValue_t main(TVSlice_t args);
TValue_t _lua_main(TVSlice_t args);

TValue_t main(TVSlice_t args) {
    TValue_t gc a = T_NULL;
    _set(&a, TINT(5));
    TValue_t gc _tmp0 = T_NULL;
    _move(&_tmp0, TTAB(make_table(4)));
    set_tabvalue(_tmp0, TINT(1), TINT(1));
    set_tabvalue(_tmp0, TINT(2), TINT(2));
    set_tabvalue(_tmp0, TINT(3), TINT(3));
    set_tabvalue(_tmp0, TINT(4), TINT(4));
    TValue_t gc t = T_NULL;
    _set(&t, _tmp0);
    {
            TValue_t gc _iter = T_NULL;
            _set(&_iter, t);
            int16_t tmp_0 = _sequential_until(_iter);
            for (int16_t __i = 1; (__i <= tmp_0); __i++) {
                        TValue_t gc item = T_NULL;
                        _move(&item, get_tabvalue(_iter, TINT(__i)));
                        printh(item);
                    }
        }
    _return(TINT(0));
}

TValue_t _lua_main(TVSlice_t args) {
    return T_NULL;
}