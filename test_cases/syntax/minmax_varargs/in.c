#include "lua.h"
#include "lua_math.h"
#include "lua_table.h"
#include "stdlib.h"

TValue_t main(TVSlice_t args);
TValue_t _lua_main(TVSlice_t args);

TValue_t main(TVSlice_t args) {
    TValue_t gc _tmp0 = T_NULL;
    _move(&_tmp0, CALL(_min, ((TVSlice_t){(TValue_t[]){TINT(3), TINT(1)}, 2})));
    printh(_tmp0);
    TValue_t gc _tmp1 = T_NULL;
    _move(&_tmp1, CALL(_max, ((TVSlice_t){(TValue_t[]){TINT(3), TINT(1)}, 2})));
    printh(_tmp1);
    TValue_t gc _tmp2 = T_NULL;
    _move(&_tmp2, CALL(_min, ((TVSlice_t){(TValue_t[]){TFIX(0, 0x7fff), TINT(2)}, 2})));
    printh(_tmp2);
    _return(TINT(0));
}

TValue_t _lua_main(TVSlice_t args) {
    return T_NULL;
}