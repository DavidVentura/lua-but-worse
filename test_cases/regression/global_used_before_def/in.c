#include "lua.h"
#include "lua_math.h"
#include "lua_table.h"
#include "stdlib.h"

TValue_t first(TVSlice_t args);
TValue_t later(TVSlice_t args);
TValue_t main(TVSlice_t args);
TValue_t _lua_main(TVSlice_t args);

TValue_t first(TVSlice_t args) {
    _return(CALL(later, ((TVSlice_t){(TValue_t[]){TINT(1)}, 1})));
}

TValue_t later(TVSlice_t args) {
    TValue_t x = (args.num > 0) ? args.elems[0] : T_NULL;

    _return(_add_fast(x, TINT(1)));
}

TValue_t main(TVSlice_t args) {
    TValue_t gc _tmp0 = T_NULL;
    _move(&_tmp0, CALL(first, ((TVSlice_t){NULL, 0})));
    printh(_tmp0);
    TValue_t gc _tmp1 = T_NULL;
    _move(&_tmp1, CALL(later, ((TVSlice_t){(TValue_t[]){TINT(5)}, 1})));
    printh(_tmp1);
    _return(TINT(0));
}

TValue_t _lua_main(TVSlice_t args) {
    return T_NULL;
}