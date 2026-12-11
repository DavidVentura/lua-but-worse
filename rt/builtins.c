// The pico-8 / Lua standard library that carts call directly. Console functions that need the engine
// (drawing, input, sound, time) are implemented by the engine with the same calling convention.
#include "builtins.h"

#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static void ret1(rt_value* out, uint8_t nout, rt_value v) {
    rt_return(out, nout, &v, 1);
}

// returns an owned value
static void ret1_owned(rt_value* out, uint8_t nout, rt_value owned) {
    rt_return(out, nout, &owned, 1);
    rt_decref(owned);
}

static rt_value arg_table(const rt_value* args, uint16_t nargs, uint8_t i, const char* fname) {
    rt_value t = rt_arg(args, nargs, i);
    if (!rt_is_table(t)) rt_raise("bad argument #%u to '%s' (table expected, got %s)", i + 1, fname, rt_typename(t));
    return t;
}

// Lua's raw functions read every argument they take, nil among them, and a call passing fewer is an error
static void args_passed(uint16_t nargs, uint16_t wanted, const char* fname) {
    if (nargs < wanted) rt_raise("bad argument #%u to '%s' (value expected)", nargs + 1, fname);
}

static rt_value get(rt_value t, int16_t i) {
    rt_value v = RT_NIL_V;
    rt_rawget(&v, t, RT_INT(i));
    return v;   // owned
}

typedef struct {
    rt_unwind base;
    rt_value element;
} held_element;

static void held_element_release(rt_unwind* unwind) {
    rt_release(&((held_element*)unwind)->element);
}

// whether an owned element that is a table equals the table v, whose __eq runs the cart's code, an error in which
// releases the element for the caller
static __attribute__((noinline)) bool owned_table_equals(rt_value owned, rt_value v) {
    held_element held = {.element = owned};
    rt_unwind** head = rt_unwind_head();
    rt_unwind_push(head, &held.base, held_element_release);
    bool equal = rt_eq(owned, v);
    rt_unwind_pop(head, &held.base);
    return equal;
}

// ---- output and conversion ----

RT_COLD void rt_bi_printh(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    // printh() prints nothing at all, printh(nil) the text of nil
    if (nargs > 0) rt_print_value(args[0]);
    rt_return(out, nout, NULL, 0);
}

void rt_bi_tostring(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_value s = RT_NIL_V;
    rt_tostring(&s, rt_arg(args, nargs, 0));
    ret1_owned(out, nout, s);
}

// trace([coroutine,] [message [, level]]), pico-8's debug.traceback: the message and a line under it, then the stack
// traceback's heading. Compiled code keeps no record of the calls it's in, so the heading has no frames under it. A
// message that is neither a string, a number nor nil comes back as it is.
RT_COLD void rt_bi_trace(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    uint16_t first = nargs > 0 && args[0].tag == RT_THREAD ? 1 : 0;
    rt_value message = rt_arg(args, nargs, first);
    if (message.tag != RT_NIL && !rt_is_str(message) && message.tag != RT_NUM) {
        ret1(out, nout, message);
        return;
    }
    static const char heading[] = "stack traceback:";
    if (message.tag == RT_NIL) {
        ret1_owned(out, nout, rt_str_new((const uint8_t*)heading, sizeof(heading) - 1));
        return;
    }
    rt_value text = RT_NIL_V;
    rt_tostring(&text, message);
    uint16_t len = rt_str_len(text);
    uint8_t* joined = malloc(len + 1 + sizeof(heading) - 1);
    if (joined == NULL) rt_error("out of memory");
    memcpy(joined, rt_str_data(text), len);
    joined[len] = '\n';
    memcpy(joined + len + 1, heading, sizeof(heading) - 1);
    rt_value traced = rt_str_new(joined, len + 1 + sizeof(heading) - 1);
    free(joined);
    rt_decref(text);
    ret1_owned(out, nout, traced);
}

void rt_bi_tostr(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_value v = rt_arg(args, nargs, 0);
    char buf[32];
    // the format flags: 0x1 the raw bits in hex, 0x2 the bits as a 32-bit integer, both 8 hex digits; true is 0x1
    rt_value format = rt_arg(args, nargs, 1);
    uint16_t flags = format.tag == RT_BOOL ? format.b : (uint16_t)rt_num_value(format, __ZERO).i;
    if (v.tag == RT_NUM && (flags & 0x3)) {
        if ((flags & 0x3) == 0x3) snprintf(buf, sizeof(buf), "0x%08" PRIx32, (uint32_t)v.num.bits);
        else if (flags & 0x1) snprintf(buf, sizeof(buf), "0x%04x.%04x", (uint16_t)v.num.i, v.num.f);
        else snprintf(buf, sizeof(buf), "%" PRId32, v.num.bits);
        ret1_owned(out, nout, rt_str_new((const uint8_t*)buf, strlen(buf)));
        return;
    }
    // tostr() is empty, while tostr(nil) is the text of nil
    if (nargs == 0) {
        ret1_owned(out, nout, rt_str_new((const uint8_t*)"", 0));
        return;
    }
    if (rt_is_str(v)) {
        ret1(out, nout, v);
        return;
    }
    rt_tostr_text(v, buf);
    ret1_owned(out, nout, rt_str_new((const uint8_t*)buf, strlen(buf)));
}

// parses a pico-8 number literal (decimal, 0x hex, 0b binary, with optional fraction and sign)
// Lua's whitespace around a number: carts split multi-line strings, whose pieces start with a line break
static bool number_space(uint8_t c) {
    return c == ' ' || c == '\t' || c == '\n' || c == '\v' || c == '\f' || c == '\r';
}

// The 16.16 bits of integer + digits/scale as pico-8 reads a decimal: the exact value truncated, keeping the low
// 32 bits. The fraction's 16 bits come by long division, so nothing is rounded on the way.
static int32_t decimal_bits(uint32_t integer, uint64_t digits, uint64_t scale) {
    uint32_t fraction = 0;
    uint64_t r = digits;
    for (uint8_t bit = 0; bit < 16; bit++) {
        r <<= 1;
        fraction <<= 1;
        if (r >= scale) {
            r -= scale;
            fraction |= 1;
        }
    }
    return (int32_t)((integer << 16) | fraction);
}

bool rt_parse_number(const uint8_t* s, uint16_t len, fix32_t* result) {
    uint16_t i = 0;
    while (i < len && number_space(s[i])) i++;
    bool neg = false;
    if (i < len && (s[i] == '-' || s[i] == '+')) neg = s[i++] == '-';
    uint32_t base = 10;
    if (i + 1 < len && s[i] == '0' && (s[i + 1] == 'x' || s[i + 1] == 'X')) { base = 16; i += 2; }
    else if (i + 1 < len && s[i] == '0' && (s[i + 1] == 'b' || s[i + 1] == 'B')) { base = 2; i += 2; }
    uint32_t integer = 0;
    bool any = false;
    for (; i < len; i++) {
        int d;
        uint8_t c = s[i];
        if (c >= '0' && c <= '9') d = c - '0';
        else if (c >= 'a' && c <= 'f') d = c - 'a' + 10;
        else if (c >= 'A' && c <= 'F') d = c - 'A' + 10;
        else break;
        if ((uint32_t)d >= base) break;
        integer = integer * base + d;
        any = true;
    }
    uint64_t frac = 0;   // in units of 2^-32
    // decimal fraction digits, kept exactly: a power of ten doesn't divide 2^32
    uint64_t dec_digits = 0, dec_scale = 1;
    if (i < len && s[i] == '.') {
        i++;
        uint64_t scale = 1ull << 32;
        for (; i < len; i++) {
            int d;
            uint8_t c = s[i];
            if (c >= '0' && c <= '9') d = c - '0';
            else if (c >= 'a' && c <= 'f') d = c - 'a' + 10;
            else if (c >= 'A' && c <= 'F') d = c - 'A' + 10;
            else break;
            if ((uint32_t)d >= base) break;
            any = true;
            if (base == 10) {
                // digits past 18 can't change a 16-bit fraction, and would overflow
                if (dec_scale < 1000000000000000000ull) {
                    dec_digits = dec_digits * 10 + d;
                    dec_scale *= 10;
                }
                continue;
            }
            scale /= base;
            frac += d * scale;
        }
    }

    // tonum takes an exponent on a decimal (source literals can't have one): the digits move between the integer
    // and the fraction, which keeps the value exact
    bool exponent = false;
    if (any && base == 10 && i < len && (s[i] == 'e' || s[i] == 'E')) {
        i++;
        bool down = false;
        if (i < len && (s[i] == '-' || s[i] == '+')) down = s[i++] == '-';
        uint16_t e = 0;
        bool digits = false;
        for (; i < len && s[i] >= '0' && s[i] <= '9'; i++) {
            digits = true;
            // past any number's digits, more only wraps the same zeros through
            if (e < 1000) e = e * 10 + (s[i] - '0');
        }
        if (!digits) return false;
        exponent = true;
        for (uint16_t k = 0; k < e && !down; k++) {
            uint64_t shifted = dec_digits * 10;
            integer = integer * 10 + (uint32_t)(shifted / dec_scale);
            dec_digits = shifted % dec_scale;
        }
        for (uint16_t k = 0; k < e && down; k++) {
            uint64_t carried = (integer % 10) * dec_scale + dec_digits;
            integer /= 10;
            // digits past 18 can't change a 16-bit fraction, so a full scale drops the last one instead of growing
            if (dec_scale < 1000000000000000000ull) {
                dec_scale *= 10;
                dec_digits = carried;
            } else {
                dec_digits = carried / 10;
            }
        }
    }
    while (i < len && number_space(s[i])) i++;
    if (!any || i != len) return false;
    int32_t bits = (int32_t)((integer << 16) | (uint32_t)(frac >> 16));
    if (dec_scale > 1 || exponent) bits = decimal_bits(integer, dec_digits, dec_scale);
    // in unsigned arithmetic, since -0x8000 is a number and negating its bits as an int overflows
    result->bits = neg ? (int32_t)(0u - (uint32_t)bits) : bits;
    return true;
}

rt_value rt_std_tonum(rt_value v) {
    if (v.tag == RT_NUM) return v;
    // pico-8 converts booleans to 1 and 0, which carts use to turn button states into numbers
    if (v.tag == RT_BOOL) return RT_INT(v.b ? 1 : 0);
    fix32_t n;
    if (rt_is_str(v) && rt_parse_number(rt_str_data(v), rt_str_len(v), &n)) return RT_NUM_V(n);
    return RT_NIL_V;
}

// tonum's format flags: 0x1 reads text as hex digits, without 0x, and 0x2 as the bits of an integer; with either,
// text always reads as a number
#define TONUM_HEX 0x1
#define TONUM_BITS 0x2
// 0x4 gives 0 for text that isn't a number, where without it tonum gives nothing
#define TONUM_ZERO 0x4

// Text read as tonum(text, flags) reads it with TONUM_HEX or TONUM_BITS. As hex, every character is a digit, those
// that aren't hex digits 0. As an integer's bits, the decimal digits after an optional minus, up to anything else.
static int32_t tonum_text_bits(const uint8_t* text, uint16_t len, uint8_t flags) {
    uint32_t v = 0;
    if (flags & TONUM_HEX) {
        for (uint16_t i = 0; i < len; i++) {
            uint8_t c = text[i];
            uint32_t d = c >= '0' && c <= '9' ? c - '0' : c >= 'a' && c <= 'f' ? c - 'a' + 10
                       : c >= 'A' && c <= 'F' ? c - 'A' + 10 : 0;
            v = v * 16 + d;
        }
        return (int32_t)((flags & TONUM_BITS) ? v : v << 16);
    }
    uint16_t i = 0;
    bool neg = len > 0 && text[0] == '-';
    for (i = neg; i < len && text[i] >= '0' && text[i] <= '9'; i++) v = v * 10 + (text[i] - '0');
    return (int32_t)(neg ? 0u - v : v);
}

void rt_bi_tonum(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_value v = rt_arg(args, nargs, 0);
    uint8_t flags = (uint8_t)rt_arg_int(args, nargs, 1);
    if (rt_is_str(v) && (flags & (TONUM_HEX | TONUM_BITS))) {
        rt_value n = RT_NUM_BITS(tonum_text_bits(rt_str_data(v), rt_str_len(v), flags));
        rt_return(out, nout, &n, 1);
        return;
    }
    rt_value n = rt_std_tonum(v);
    if (n.tag == RT_NIL && rt_is_str(v) && (flags & TONUM_ZERO)) n = RT_INT(0);
    // pico-8 returns no value for what isn't a number
    rt_return(out, nout, &n, n.tag != RT_NIL);
}

void rt_bi_type(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    // type() gives nothing, where type(nil) is "nil"
    if (nargs == 0) {
        rt_return(out, nout, NULL, 0);
        return;
    }
    ret1(out, nout, rt_type_name(args[0]));
}

// pico-8's message is the one given, a number as its text, without a prefix of its own
void rt_bi_assert(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    if (rt_truthy(rt_arg(args, nargs, 0))) {
        rt_return(out, nout, args, nargs);
        return;
    }
    rt_value msg = rt_arg(args, nargs, 1);
    if (msg.tag == RT_NIL) rt_raise("assertion failed!");
    if (rt_is_str(msg)) rt_raise("%.*s", rt_str_len(msg), rt_str_data(msg));
    if (msg.tag != RT_NUM) rt_raise("bad argument #0 to 'assert' (string expected, got %s)", rt_typename(msg));
    char text[32];
    rt_tostr_text(msg, text);
    rt_raise("%s", text);
}

// ---- tables ----

rt_value rt_std_add(rt_value t, rt_value v) {
    // pico-8 quietly ignores add() on anything but a table, and gives nothing back, which is nil where one value is
    // wanted
    if (!rt_is_table(t)) return RT_NIL_V;
    rt_rawseti(t, rt_rawlen(t) + 1u, v);
    return v;
}

rt_value rt_std_insert(rt_value t, rt_value v, rt_value position) {
    if (!rt_is_table(t)) return RT_NIL_V;
    // a nil position is no position
    if (position.tag == RT_NIL) return rt_std_add(t, v);
    // # as the number it is, negative from 32768 on, which leaves no position in bounds
    int16_t len = (int16_t)rt_rawlen(t);
    int16_t at = rt_num_value(position, __ZERO).i;
    if (at < 1 || at > len + 1) rt_raise("position out of bounds");
    for (int16_t i = len; i >= at; i--) {
        rt_value moved = get(t, i);
        rt_rawseti(t, (uint32_t)i + 1u, moved);
        rt_decref(moved);
    }
    rt_rawset(t, RT_INT(at), v);
    return v;
}

rt_value rt_std_add_args(const rt_value* args, uint16_t nargs) {
    rt_value t = rt_arg(args, nargs, 0), v = rt_arg(args, nargs, 1);
    return nargs < 3 ? rt_std_add(t, v) : rt_std_insert(t, v, args[2]);
}

void rt_bi_add(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_value added = rt_std_add_args(args, nargs);
    // pico-8 gives nothing back when there's no table or no value to add
    if (nargs < 2 || !rt_is_table(args[0])) rt_return(out, nout, NULL, 0);
    else ret1(out, nout, added);
}


void rt_bi_del(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_value t = rt_arg(args, nargs, 0);
    rt_value v = rt_arg(args, nargs, 1);
    // like add, nothing on anything but a table
    if (!rt_is_table(t)) {
        rt_return(out, nout, NULL, 0);
        return;
    }
    // # as the number it is, negative from 32768 on, when there is nothing to search
    int16_t len = (int16_t)rt_rawlen(t);
    for (int32_t i = 1; i <= len; i++) {
        rt_value e = get(t, (int16_t)i);
        bool found = rt_is_table(e) && rt_is_table(v) ? owned_table_equals(e, v) : rt_eq(e, v);
        if (!found) {
            rt_decref(e);
            continue;
        }
        rt_array_remove(t, i);
        ret1_owned(out, nout, e);
        return;
    }
    rt_return(out, nout, NULL, 0);
}

void rt_bi_deli(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_value t = rt_arg(args, nargs, 0);
    // like add and del, nothing on anything but a table
    if (!rt_is_table(t)) {
        rt_return(out, nout, NULL, 0);
        return;
    }
    // # as the number it is, negative from 32768 on, which leaves no position to remove
    int16_t len = (int16_t)rt_rawlen(t);
    // a nil position is 0, which removes nothing
    int16_t at = rt_arg_int_or(args, nargs, 1, len);
    if (at < 1 || at > len) {
        rt_return(out, nout, NULL, 0);
        return;
    }
    rt_value removed = get(t, at);
    rt_array_remove(t, at);
    ret1_owned(out, nout, removed);
}

void rt_bi_count(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_value t = rt_arg(args, nargs, 0);
    // like add and del, nothing on anything but a table
    if (!rt_is_table(t)) {
        rt_return(out, nout, NULL, 0);
        return;
    }
    // # as the number it is, negative from 32768 on, when there is nothing to count
    int16_t len = (int16_t)rt_rawlen(t);
    if (nargs < 2) {
        ret1(out, nout, RT_INT(len));
        return;
    }
    int16_t n = 0;
    for (int32_t i = 1; i <= len; i++) {
        rt_value e = get(t, (int16_t)i);
        n += rt_is_table(e) && rt_is_table(args[1]) ? owned_table_equals(e, args[1]) : rt_eq(e, args[1]);
        rt_decref(e);
    }
    ret1(out, nout, RT_INT(n));
}

static rt_value all_step(rt_value t, int16_t* i, rt_value* last) {
    int32_t cursor = *i;
    rt_value value = rt_all_next(t, &cursor, last);
    *i = (int16_t)cursor;
    return value;
}

// pico-8's all walks 1 to #t reading t[i], so nil (taken as empty) and strings walk as well as tables do
void rt_all_check(rt_value t) {
    if (t.tag != RT_NIL && !rt_is_str(t)) arg_table(&t, 1, 0, "all");
}

// pico-8's pairs and ipairs take nil, giving a function that gives nothing, and a table, and refuse anything else
static void iterated_check(rt_value t, const char* fname) {
    if (t.tag != RT_NIL && !rt_is_table(t)) {
        rt_raise("bad argument #0 to '%s' (table expected, got %s)", fname, rt_typename(t));
    }
}

// pairs(t) as a loop compiled to iterate t itself: nil ends at once, and anything else that isn't a table is what
// pairs refuses
void rt_pairs_check(rt_value t) {
    iterated_check(t, "_pairs");
}

// ipairs(t) as a loop compiled to walk t itself: nil ends at once, and anything else that isn't a table is what
// ipairs refuses
void rt_ipairs_check(rt_value t) {
    iterated_check(t, "_ipairs");
}

// `for k, v in next, t` and `inext, t` compiled to walk t itself: their first step refuses nil too
void rt_next_check(rt_value t) {
    arg_table(&t, 1, 0, "next");
}

void rt_inext_check(rt_value t) {
    arg_table(&t, 1, 0, "inext");
}

// what foreach holds while its callback runs, released if an error ends the callback
typedef struct {
    rt_unwind base;
    rt_value walked;
    rt_value callback;
    rt_value last;
} held_walk;

static void held_walk_release(rt_unwind* unwind) {
    held_walk* held = (held_walk*)unwind;
    rt_release(&held->last);
    rt_decref(held->callback);
    rt_decref(held->walked);
}

void rt_bi_foreach(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_value t = rt_arg(args, nargs, 0);
    rt_value f = rt_arg(args, nargs, 1);
    if (t.tag == RT_NIL) {
        rt_return(out, nout, NULL, 0);
        return;
    }
    // foreach walks what all() would, a string by its characters
    if (!rt_is_str(t)) t = arg_table(args, nargs, 0, "foreach");
    // keep the table and callback alive even if the callback drops the last other reference
    rt_incref(t);
    rt_incref(f);
    held_walk held = {.walked = t, .callback = f, .last = RT_NIL_V};
    rt_unwind** head = rt_unwind_head();
    rt_unwind_push(head, &held.base, held_walk_release);
    int16_t i = 1;
    while (true) {
        rt_value v = all_step(t, &i, &held.last);
        if (v.tag == RT_NIL) break;
        rt_call(NULL, 0, f, &v, 1);
    }
    rt_unwind_pop(head, &held.base);
    held_walk_release(&held.base);
    rt_return(out, nout, NULL, 0);
}

// upvalues: 0 = table, 1 = current index, 2 = element returned last
static void all_iter(rt_closure* self, rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    int16_t i = self->up[1].v.num.i;
    rt_value v = all_step(self->up[0].v, &i, &self->up[2].v);
    self->up[1].v = RT_INT(i);
    ret1(out, nout, v);
}

static void empty_iter(rt_closure* self, rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_return(out, nout, NULL, 0);
}

rt_value rt_std_all(rt_value t) {
    rt_all_check(t);
    if (t.tag == RT_NIL) {
        rt_value f = RT_NIL_V;
        rt_closure_static(&f, empty_iter, RT_CLOSURE_ALL_EMPTY);
        return f;
    }
    static const uint32_t unboxed[1] = {0};
    rt_value f = rt_closure_new(all_iter, 3, unboxed);
    rt_closure* c = rt_closure_get(f);
    rt_incref(t);
    c->up[0].v = t;
    c->up[1].v = RT_INT(1);
    c->up[2].v = RT_NIL_V;
    return f;
}

void rt_bi_all(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    ret1_owned(out, nout, rt_std_all(rt_arg(args, nargs, 0)));
}

void rt_bi_next(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_value t = arg_table(args, nargs, 0, "next");
    rt_value kv[2] = {RT_NIL_V, RT_NIL_V};
    if (rt_next(t, rt_arg(args, nargs, 1), &kv[0], &kv[1])) {
        rt_return(out, nout, kv, 2);
    } else {
        rt_return(out, nout, NULL, 0);
    }
    rt_release(&kv[0]);
    rt_release(&kv[1]);
}

// `next` as a function value, for the iterator pairs() returns
static void next_closure(rt_closure* self, rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_bi_next(out, nout, args, nargs);
}

void rt_bi_pairs(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    if (rt_iteration_mm(out, nout, rt_arg(args, nargs, 0), RT_ITERATE_PAIRS)) return;
    rt_value results[3] = {RT_NIL_V, rt_arg(args, nargs, 0), RT_NIL_V};
    rt_pairs_check(results[1]);
    // pico-8's pairs(nil) gives only an iterator that ends at once, which isn't next: next(nil) is an error
    if (results[1].tag == RT_NIL) {
        rt_closure_static(&results[0], empty_iter, RT_CLOSURE_PAIRS_EMPTY);
        rt_return(out, nout, results, 1);
        return;
    }
    rt_closure_static(&results[0], next_closure, RT_CLOSURE_NEXT);
    rt_return(out, nout, results, 3);
}

// the entry after index i of t's sequence, and that index; `for k, v in inext, t` starts it from nil. ipairs
// iterates with it too.
void rt_bi_inext(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    // read raw, as pico-8's is, without __index
    rt_value t = arg_table(args, nargs, 0, "inext");
    // the position after the key, in C's integers, so 32767 is followed by 32768, which has no key and is given as
    // -32768
    int32_t pos = rt_arg_opt_int(args, nargs, 1, 0) + 1;
    rt_value kv[2] = {RT_INT(pos), RT_NIL_V};
    rt_rawgeti(&kv[1], t, pos);
    // past the end it's one nil, as pico-8 gives, not nothing
    if (kv[1].tag == RT_NIL) {
        ret1(out, nout, RT_NIL_V);
    } else {
        rt_return(out, nout, kv, 2);
    }
    rt_release(&kv[1]);
}

// `inext` as a function value, for the iterator ipairs() returns
static void inext_closure(rt_closure* self, rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_bi_inext(out, nout, args, nargs);
}

void rt_bi_ipairs(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    if (rt_iteration_mm(out, nout, rt_arg(args, nargs, 0), RT_ITERATE_IPAIRS)) return;
    rt_value results[3] = {RT_NIL_V, rt_arg(args, nargs, 0), RT_INT(0)};
    rt_ipairs_check(results[1]);
    // pico-8's ipairs(nil) gives only an iterator that ends at once, which isn't inext: inext(nil) is an error
    if (results[1].tag == RT_NIL) {
        rt_closure_static(&results[0], empty_iter, RT_CLOSURE_IPAIRS_EMPTY);
        rt_return(out, nout, results, 1);
        return;
    }
    rt_closure_static(&results[0], inext_closure, RT_CLOSURE_INEXT);
    rt_return(out, nout, results, 3);
}

// unpack's first and last as Lua reads them: nil is the default, and anything but a number or its text an error
static int16_t unpack_bound(rt_value v, int16_t absent) {
    if (v.tag == RT_NIL) return absent;
    if (v.tag == RT_NUM) return v.num.i;
    fix32_t n;
    if (rt_is_str(v) && rt_parse_number(rt_str_data(v), rt_str_len(v), &n)) return n.i;
    rt_raise("bad argument #0 to 'unpack' (number expected, got %s)", rt_typename(v));
}

void rt_bi_unpack(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_value t = arg_table(args, nargs, 0, "unpack");
    int16_t first = unpack_bound(rt_arg(args, nargs, 1), 1);
    int16_t last = unpack_bound(rt_arg(args, nargs, 2), (int16_t)rt_rawlen(t));
    if (last < first) {
        rt_return(out, nout, NULL, 0);
        return;
    }
    uint16_t n = last - first + 1;
    // a sequence is usually all in the array part, and returns straight from it
    const rt_value* span = rt_array_span(t, first, last);
    if (span != NULL) {
        rt_return(out, nout, span, n);
        return;
    }
    rt_value inline_buf[RT_EXPAND_INLINE];
    rt_value* values = rt_scratch(inline_buf, RT_EXPAND_INLINE, n);
    // an array part of unboxed elements, read out as values in one pass
    if (rt_array_values(t, first, last, values)) {
        rt_return(out, nout, values, n);
        rt_scratch_free(values, inline_buf);
        return;
    }
    for (uint16_t i = 0; i < n; i++) values[i] = get(t, first + i);
    rt_return(out, nout, values, n);
    for (uint16_t i = 0; i < n; i++) rt_decref(values[i]);
    rt_scratch_free(values, inline_buf);
}

rt_value rt_std_pack(const rt_value* args, uint16_t nargs) {
    rt_value t = rt_table_new(nargs, 1);
    rt_table_setlist(t, 1, args, nargs);
    rt_rawset(t, rt_str_char('n'), RT_INT(nargs));
    return t;
}

void rt_bi_pack(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    ret1_owned(out, nout, rt_std_pack(args, nargs));
}

void rt_bi_select(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_value n = rt_arg(args, nargs, 0);
    if (rt_is_str(n) && rt_str_len(n) == 1 && rt_str_data(n)[0] == '#') {
        ret1(out, nout, RT_INT(nargs - 1));
        return;
    }
    // select is lua's own, which refuses what isn't a number where the console's functions read it as 0
    if (n.tag != RT_NUM && !rt_is_str(n)) rt_raise("bad argument #1 to 'select' (number expected, got %s)", rt_typename(n));
    int16_t i = rt_arg_int(args, nargs, 0);
    if (i < 0) i = nargs + i;
    if (i < 1) rt_raise("bad argument #1 to 'select' (index out of range)");
    if (i >= nargs) {
        rt_return(out, nout, NULL, 0);
        return;
    }
    rt_return(out, nout, args + i, nargs - i);
}

rt_value rt_std_setmetatable(rt_value t, rt_value meta) {
    rt_setmetatable(t, meta);
    rt_incref(t);
    return t;
}

void rt_bi_setmetatable(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    args_passed(nargs, 2, "setmetatable");
    ret1_owned(out, nout, rt_std_setmetatable(rt_arg(args, nargs, 0), rt_arg(args, nargs, 1)));
}

void rt_bi_getmetatable(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    args_passed(nargs, 1, "getmetatable");
    ret1_owned(out, nout, rt_std_getmetatable(rt_arg(args, nargs, 0)));
}

rt_value rt_std_rawget(rt_value t, rt_value key) {
    rt_value v = RT_NIL_V;
    if (rt_is_env(t)) {
        rt_init(&v, rt_get(t, key));
        return v;
    }
    rt_rawget(&v, arg_table(&t, 1, 0, "rawget"), key);
    return v;
}

void rt_bi_rawget(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    args_passed(nargs, 2, "rawget");
    ret1_owned(out, nout, rt_std_rawget(rt_arg(args, nargs, 0), rt_arg(args, nargs, 1)));
}

rt_value rt_std_rawset(rt_value t, rt_value key, rt_value value) {
    if (rt_is_env(t)) {
        rt_setindex(t, key, value);
    } else {
        rt_rawset(arg_table(&t, 1, 0, "rawset"), key, value);
    }
    rt_incref(t);
    return t;
}

void rt_bi_rawset(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    args_passed(nargs, 3, "rawset");
    ret1_owned(out, nout, rt_std_rawset(rt_arg(args, nargs, 0), rt_arg(args, nargs, 1), rt_arg(args, nargs, 2)));
}

rt_value rt_std_rawequal(rt_value a, rt_value b) {
    return RT_BOOL_V(a.tag == b.tag && (a.tag & RT_LOCAL ? a.local == b.local : a.idx == b.idx));
}

void rt_bi_rawequal(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    args_passed(nargs, 2, "rawequal");
    ret1(out, nout, rt_std_rawequal(rt_arg(args, nargs, 0), rt_arg(args, nargs, 1)));
}

int32_t rt_std_rawlen(rt_value v) {
    return RT_INT(rt_is_str(v) ? rt_str_len(v) : rt_rawlen(arg_table(&v, 1, 0, "rawlen"))).num.bits;
}

void rt_bi_rawlen(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    ret1(out, nout, RT_NUM_BITS(rt_std_rawlen(rt_arg(args, nargs, 0))));
}

// ---- strings ----

rt_value rt_std_sub(rt_value s, rt_value first, rt_value last) {
    if (s.tag == RT_NUM) {
        rt_value as_str = RT_NIL_V;
        rt_tostring(&as_str, s);
        rt_value part = rt_std_sub(as_str, first, last);
        rt_release(&as_str);
        return part;
    }
    if (!rt_is_str(s)) return RT_NIL_V;
    int32_t len = rt_str_len(s);
    int32_t i = rt_num_value(first, fix32_from_int16(1)).i;
    // the end must be a number: pico-8 ignores anything else, even a string that spells one
    int32_t j = last.tag == RT_NUM ? last.num.i : -1;
    if (i < 0) i = len + i + 1;
    if (j < 0) j = len + j + 1;
    if (i < 1) i = 1;
    if (j > len) j = len;
    if (i > j) return rt_str_new(NULL, 0);
    if (i == j) return rt_str_char(rt_str_data(s)[i - 1]);
    return rt_str_new(rt_str_data(s) + i - 1, j - i + 1);
}

void rt_bi_sub(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_value s = rt_arg(args, nargs, 0);
    // pico-8 gives nothing for anything else, rather than an error
    if (!rt_is_str(s) && s.tag != RT_NUM) {
        rt_return(out, nout, NULL, 0);
        return;
    }
    ret1_owned(out, nout, rt_std_sub(s, rt_arg(args, nargs, 1), rt_arg(args, nargs, 2)));
}

rt_value rt_std_chr(rt_value code) {
    return rt_str_char((uint8_t)rt_arg_int(&code, 1, 0));
}

void rt_bi_chr(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    // Carts call chr a character at a time, often thousands of times at startup, so that case builds its byte in
    // place; chr(unpack(codes)) decodes whole strings, which take a block of their own.
    if (nargs == 1) {
        ret1_owned(out, nout, rt_std_chr(args[0]));
        return;
    }
    uint8_t* buf = malloc(nargs > 0 ? nargs : 1);
    if (buf == NULL) rt_error("out of memory for chr");
    for (uint16_t i = 0; i < nargs; i++) {
        buf[i] = (uint8_t)rt_arg_int(args, nargs, i);
    }
    rt_value s = rt_str_new(buf, nargs);
    free(buf);
    ret1_owned(out, nout, s);
}

// the code of a string's byte at pos, nil outside it, and for anything that isn't a string
static rt_value ord_code(rt_value s, int32_t pos) {
    int32_t len = rt_is_str(s) ? rt_str_len(s) : 0;
    return pos >= 1 && pos <= len ? RT_INT(rt_str_data(s)[pos - 1]) : RT_NIL_V;
}

rt_value rt_std_ord(rt_value s, int32_t at, int32_t count) {
    if ((fix32_t){.bits = count}.i <= 0) return RT_NIL_V;
    int32_t pos = (fix32_t){.bits = at}.i;
    if (s.tag != RT_NUM) return ord_code(s, pos);
    rt_value as_str = RT_NIL_V;
    rt_tostring(&as_str, s);
    rt_value code = ord_code(as_str, pos);
    rt_release(&as_str);
    return code;
}

void rt_bi_ord(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_value s = rt_arg(args, nargs, 0);
    if (s.tag == RT_NUM) {
        rt_value as_str = RT_NIL_V;
        rt_tostring(&as_str, s);
        rt_value with_str[3] = {as_str, rt_arg(args, nargs, 1), rt_arg(args, nargs, 2)};
        rt_bi_ord(out, nout, with_str, nargs < 3 ? nargs : 3);
        rt_release(&as_str);
        return;
    }
    // a position or count given as nil, or as anything that isn't a number, is 0 in pico-8; only a missing one is 1
    int32_t i = nargs > 1 ? rt_arg_num(args, nargs, 1, fix32_from_int16(0)).i : 1;
    int32_t n = nargs > 2 ? rt_arg_num(args, nargs, 2, fix32_from_int16(0)).i : 1;
    if (n <= 0) {
        rt_return(out, nout, NULL, 0);
        return;
    }
    // exactly n results, nil for each position outside the string, and for anything that isn't one
    rt_value inline_buf[RT_EXPAND_INLINE];
    rt_value* codes = rt_scratch(inline_buf, RT_EXPAND_INLINE, (uint16_t)n);
    for (int32_t k = 0; k < n; k++) codes[k] = ord_code(s, i + k);
    rt_return(out, nout, codes, (uint16_t)n);
    rt_scratch_free(codes, inline_buf);
}

// one piece of a split: a number when it reads as one and conversion is on, otherwise a string
static void split_piece(rt_value t, uint16_t n, const uint8_t* data, uint16_t len, bool convert) {
    fix32_t num;
    rt_value part = convert && rt_parse_number(data, len, &num) ? RT_NUM_V(num) : rt_str_new(data, len);
    rt_rawseti(t, n, part);
    rt_decref(part);
}

void rt_bi_split(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_value arg = rt_arg(args, nargs, 0);
    // pico-8 gives nothing for anything but text or a number, which carts pass for "no list"
    if (!rt_is_str(arg) && arg.tag != RT_NUM) {
        rt_return(out, nout, NULL, 0);
        return;
    }
    // pico-8 splits a number's text
    rt_value s = RT_NIL_V;
    rt_tostring(&s, arg);
    rt_value sep = rt_arg(args, nargs, 1);
    // only a call that doesn't pass it converts by default; a nil it passes is false
    bool convert = nargs > 2 ? rt_truthy(args[2]) : true;
    const uint8_t* data = rt_str_data(s);
    uint16_t len = rt_str_len(s);
    // pico-8 adds the pieces one by one to an empty table
    rt_value t = rt_table_new(0, 0);
    uint16_t n = 0;
    // a number separator splits into pieces of that many characters, and an empty one into single characters
    bool chunked = sep.tag == RT_NUM || (rt_is_str(sep) && rt_str_len(sep) == 0);
    if (chunked) {
        uint16_t size = sep.tag == RT_NUM && sep.num.i > 0 ? sep.num.i : 1;
        for (uint32_t at = 0; at < len; at += size) split_piece(t, ++n, data + at, len - at < size ? len - at : size, convert);
        rt_release(&s);
        ret1_owned(out, nout, t);
        return;
    }
    uint8_t sep_char = rt_is_str(sep) ? rt_str_data(sep)[0] : ',';
    uint16_t start = 0;
    for (uint32_t at = 0; at <= len; at++) {
        if (at < len && data[at] != sep_char) continue;
        split_piece(t, ++n, data + start, at - start, convert);
        start = at + 1;
    }
    rt_release(&s);
    ret1_owned(out, nout, t);
}

// ---- math ----

void rt_bi_flr(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    ret1(out, nout, RT_NUM_BITS(rt_std_flr(rt_arg(args, nargs, 0))));
}

void rt_bi_ceil(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    ret1(out, nout, RT_NUM_BITS(rt_std_ceil(rt_arg(args, nargs, 0))));
}

void rt_bi_abs(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    ret1(out, nout, RT_NUM_BITS(rt_std_abs(rt_arg(args, nargs, 0))));
}

void rt_bi_sgn(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    ret1(out, nout, RT_NUM_BITS(rt_std_sgn(rt_arg(args, nargs, 0))));
}

void rt_bi_sqrt(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    ret1(out, nout, RT_NUM_BITS(rt_std_sqrt(rt_arg(args, nargs, 0))));
}

void rt_bi_sin(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    ret1(out, nout, RT_NUM_BITS(rt_std_sin(rt_arg(args, nargs, 0))));
}

void rt_bi_cos(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    ret1(out, nout, RT_NUM_BITS(rt_std_cos(rt_arg(args, nargs, 0))));
}

void rt_bi_min(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    ret1(out, nout, RT_NUM_BITS(rt_std_min(rt_arg(args, nargs, 0), rt_arg(args, nargs, 1))));
}

void rt_bi_max(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    ret1(out, nout, RT_NUM_BITS(rt_std_max(rt_arg(args, nargs, 0), rt_arg(args, nargs, 1))));
}

void rt_bi_mid(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    ret1(out, nout, RT_NUM_BITS(rt_std_mid(rt_arg(args, nargs, 0), rt_arg(args, nargs, 1), rt_arg(args, nargs, 2))));
}

void rt_bi_atan2(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    ret1(out, nout, RT_NUM_BITS(rt_std_atan2(rt_arg(args, nargs, 0), rt_arg(args, nargs, 1))));
}

// pico-8's own generator, so that a cart seeding it with srand() gets the numbers it gets on pico-8; it starts as
// srand(0) leaves it
static uint32_t rng_lo = 0x42cfadf8, rng_hi = 0xd67ce1e8;

static uint32_t rng_next(void) {
    rng_hi = ((rng_hi >> 16) | (rng_hi << 16)) + rng_lo;
    rng_lo += rng_hi;
    return rng_hi;
}

rt_rng rt_rng_state(void) {
    return (rt_rng){.hi = rng_hi, .lo = rng_lo};
}

void rt_rng_state_set(rt_rng state) {
    rng_hi = state.hi;
    rng_lo = state.lo;
}

void rt_bi_srand(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    uint32_t seed = (uint32_t)rt_arg_num(args, nargs, 0, __ZERO).bits;
    rng_lo = seed == 0 ? 0xdeadbeef : seed;
    rng_hi = rng_lo ^ 0xbead29ba;
    for (int i = 0; i < 32; i++) rng_next();
    rt_return(out, nout, NULL, 0);
}

int32_t rt_rnd_limit(int32_t limit) {
    // rnd(0) leaves the generator where it was, and a negative limit is the unsigned one with its bits
    if (limit == 0) return 0;
    return rng_next() % (uint32_t)limit;
}

// a limit the call passes reads as a number, nil as 0; rnd() with none is rnd(1), which the compiler passes for it
int32_t rt_std_rnd_number(rt_value a) {
    return rt_rnd_limit(rt_num_value(a, __ZERO).bits);
}

rt_value rt_std_rnd(rt_value a) {
    if (!rt_is_table(a)) return RT_NUM_BITS(rt_std_rnd_number(a));
    uint16_t len = rt_rawlen(a);
    // pico-8 picks with the top 24 bits, and an empty table leaves the generator where it was
    return len == 0 ? RT_NIL_V : get(a, 1 + (rng_next() >> 8) % len);
}

void rt_bi_rnd(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    // an empty table gives nil, as pico-8's does
    ret1_owned(out, nout, nargs == 0 ? RT_NUM_BITS(rt_rnd_limit(__ONE.bits)) : rt_std_rnd(args[0]));
}

void rt_bi_band(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    ret1(out, nout, RT_NUM_BITS(rt_std_band(rt_arg(args, nargs, 0), rt_arg(args, nargs, 1))));
}

void rt_bi_bor(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    ret1(out, nout, RT_NUM_BITS(rt_std_bor(rt_arg(args, nargs, 0), rt_arg(args, nargs, 1))));
}

void rt_bi_bxor(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    ret1(out, nout, RT_NUM_BITS(rt_std_bxor(rt_arg(args, nargs, 0), rt_arg(args, nargs, 1))));
}

void rt_bi_shl(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    ret1(out, nout, RT_NUM_BITS(rt_std_shl(rt_arg(args, nargs, 0), rt_arg(args, nargs, 1))));
}

void rt_bi_shr(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    ret1(out, nout, RT_NUM_BITS(rt_std_shr(rt_arg(args, nargs, 0), rt_arg(args, nargs, 1))));
}

void rt_bi_lshr(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    ret1(out, nout, RT_NUM_BITS(rt_std_lshr(rt_arg(args, nargs, 0), rt_arg(args, nargs, 1))));
}

void rt_bi_rotl(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    ret1(out, nout, RT_NUM_BITS(rt_std_rotl(rt_arg(args, nargs, 0), rt_arg(args, nargs, 1))));
}

void rt_bi_rotr(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    ret1(out, nout, RT_NUM_BITS(rt_std_rotr(rt_arg(args, nargs, 0), rt_arg(args, nargs, 1))));
}

void rt_bi_bnot(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    ret1(out, nout, RT_NUM_BITS(rt_std_bnot(rt_arg(args, nargs, 0))));
}

// ---- test hooks ----

RT_COLD void rt_bi___internal_debug_tables_used(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    ret1(out, nout, RT_INT(rt_debug_tables_used()));
}

RT_COLD void rt_bi___internal_debug_str_used(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    ret1(out, nout, RT_INT(rt_debug_strings_used()));
}

RT_COLD void rt_bi___internal_debug_objects_used(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    ret1(out, nout, RT_INT((int16_t)rt_debug_objects_used()));
}

RT_COLD void rt_bi___internal_debug_assert_eq(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_value got = rt_arg(args, nargs, 0), expected = rt_arg(args, nargs, 1);
    if (!rt_eq(got, expected)) {
        printf("Expected: ");
        rt_print_value(expected);
        printf("Got: ");
        rt_print_value(got);
    }
    rt_return(out, nout, NULL, 0);
}
