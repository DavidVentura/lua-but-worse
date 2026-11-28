#include "lua.h"
#include "lua_math.h"
#include "lua_table.h"
#include "stdlib.h"

TValue_t c;

TValue_t main(TVSlice_t args);
TValue_t _lua_main(TVSlice_t args);

TValue_t main(TVSlice_t args) {
    TValue_t gc a = T_NULL;
    _set(&a, TINT(5));
    TValue_t gc b = T_NULL;
    _set(&b, TINT(7));
    _move(&c, _mult_fast(a, b));
    printh(c);
    _return(TINT(0));
}

TValue_t _lua_main(TVSlice_t args) {
    return T_NULL;
}