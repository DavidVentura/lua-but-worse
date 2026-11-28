#include "lua.h"
#include "lua_math.h"
#include "lua_table.h"
#include "stdlib.h"

TValue_t main(TVSlice_t args);
TValue_t _lua_main(TVSlice_t args);

TValue_t main(TVSlice_t args) {
    printh(TFIX(0, 0x7fff));
    printh(TFIX(-1, 0x8000));
    printh(TFIX(1, 0x8000));
    printh(TFIX(-2, 0xc000));
    printh(TFIX(1, 0x8000));
    printh(TFIX(-1, 0xc000));
    _return(TINT(0));
}

TValue_t _lua_main(TVSlice_t args) {
    return T_NULL;
}