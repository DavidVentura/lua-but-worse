#ifndef RT_CART_H
#define RT_CART_H
#include <stdbool.h>
#include <stdint.h>

// What a compiled cart offers the engine. Entry points are indices: 0=_init 1=_update 2=_update60 3=_draw.
typedef struct {
    void (*run_main)(void);                 // registers the cart's constants and runs its top-level code
    bool (*has_entry)(uint8_t entry);
    void (*call_entry)(uint8_t entry);
    void (*call_global)(const char* name);  // only in carts compiled with test hooks, NULL otherwise
} rt_cart;

#endif
