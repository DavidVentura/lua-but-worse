#include "lua.h"
#include "lua_math.h"
#include "lua_table.h"
#include "stdlib.h"

TValue_t a;

TValue_t main(TVSlice_t args);
TValue_t _lua_main(TVSlice_t args);

TValue_t main(TVSlice_t args) {
    printh(a);
    _return(TINT(0));
}

TValue_t _lua_main(TVSlice_t args) {
    _set(&a, TINT(5));
    _move(&a, _add_fast(a, TINT(1)));
    if (__bool_fast(_lt_fast(a, TINT(3)))) {
            _set(&a, TINT(7));
        }
    return T_NULL;
}