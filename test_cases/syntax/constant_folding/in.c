#include "lua.h"
#include "lua_math.h"
#include "lua_table.h"
#include "stdlib.h"

TValue_t main(TVSlice_t args);
TValue_t _lua_main(TVSlice_t args);

TValue_t main(TVSlice_t args) {
    TValue_t gc one = T_NULL;
    _set(&one, TINT(1));
    TValue_t gc two = T_NULL;
    _set(&two, TINT(2));
    TValue_t gc seven = T_NULL;
    _set(&seven, TINT(7));
    TValue_t gc zero = T_NULL;
    _set(&zero, TINT(0));
    printh(TFIX(0, 0x5555));
    printh(_div(one, TINT(3)));
    printh(TFIX(-1, 0xaaab));
    printh(_div(_invert_sign(one), TINT(3)));
    printh(TINT(-32768));
    printh(_add_fast(TINT(32767), one));
    printh(TINT(-25536));
    printh(_mult_fast(TINT(200), _mult_fast(two, TINT(100))));
    printh(TINT(2));
    printh(_mod(seven, TINT(5)));
    printh(TINT(2));
    printh(_floor_div(_add_fast(seven, TINT(4)), TINT(5)));
    printh(TFIX(32767, 0xffff));
    printh(_div(one, zero));
    printh(TFIX(0, 0x4ccc));
    printh(_add_fast(TFIX(0, 0x1999), _mult_fast(TFIX(0, 0x3333), one)));
    printh(TINT(-5));
    printh(_sub_fast(_invert_sign(_mult_fast(TFIX(1, 0x8000), _mult_fast(one, TINT(3)))), TFIX(0, 0x8000)));
    printh(T_TRUE);
    printh(_lt_fast(TINT(3), _mult_fast(TINT(4), one)));
    printh(T_FALSE);
    printh(_geq_fast(TFIX(-1, 0x8000), zero));
    printh(T_TRUE);
    printh(_equal_fast(_div(one, TINT(2)), TFIX(0, 0x8000)));
    _return(TINT(0));
}

TValue_t _lua_main(TVSlice_t args) {
    return T_NULL;
}