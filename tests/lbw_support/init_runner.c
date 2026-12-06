#include <stdio.h>
#include "rt.h"
#include "cart.h"
const rt_cart* cart_exports(void);
uint8_t rt_peek(uint16_t addr) { (void)addr; return 0; }
int main(void) {
    setvbuf(stdout, NULL, _IONBF, 0);
    const rt_cart* cart = cart_exports();
    cart->run_main();
    // as the engine starts a cart: _init once, after the main chunk
    if (cart->has_entry(0)) cart->call_entry(0);
    cart->call_global("main");
    return 0;
}
