// The runtime inside the compiler, which works out calls of builtins on constants exactly as a cart would. An error
// there means the call isn't worked out at compile time: the cart makes it when it runs, and errors then.
#include <setjmp.h>
#include <stdbool.h>
#include "rt.h"

static jmp_buf* failing;

_Noreturn void rt_error(const char* fmt, ...) {
    (void)fmt;
    longjmp(*failing, 1);
}

// no builtin that reads the engine's memory is worked out at compile time
uint8_t rt_peek(uint16_t addr) {
    (void)addr;
    rt_error("peek");
}

typedef void (*lbw_builtin)(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs);

static rt_value inline_results[RT_EXPAND_INLINE];

// every result of the call, which the caller hands back to lbw_release
bool lbw_evaluate(lbw_builtin call, const rt_value* args, uint16_t nargs, rt_value** results, uint16_t* count) {
    jmp_buf here;
    failing = &here;
    if (setjmp(here)) return false;
    call(NULL, RT_MULTRET, args, nargs);
    *results = rt_expand_results(inline_results, 0, count);
    return true;
}

void lbw_release(rt_value* results, uint16_t count) {
    for (uint16_t i = 0; i < count; i++) rt_release(&results[i]);
    rt_scratch_free(results, inline_results);
}

// the compiler's own references to values it hands in and reads back
void lbw_hold(rt_value v) {
    rt_incref(v);
}

void lbw_drop(rt_value v) {
    rt_decref(v);
}
