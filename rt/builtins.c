// The pico-8 / Lua standard library that carts call directly. Console functions that need the engine
// (drawing, input, sound, time) are implemented by the engine with the same calling convention.
#include "builtins.h"

#include <math.h>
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
    if (t.tag != RT_TAB) rt_error("bad argument #%u to '%s' (table expected, got %s)", i + 1, fname, rt_typename(t));
    return t;
}

static rt_value get(rt_value t, int16_t i) {
    rt_value v = RT_NIL_V;
    rt_rawget(&v, t, RT_INT(i));
    return v;   // owned
}

// ---- output and conversion ----

// closures and strings the builtins make once and reuse; their handles belong to one runtime lifetime
static uint32_t next_cache;
static uint32_t iter_cache;
static uint16_t n_id;

void rt_builtins_reset(void) {
    next_cache = 0;
    iter_cache = 0;
    n_id = 0;
}

void rt_bi_printh(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_print_value(rt_arg(args, nargs, 0));
    rt_return(out, nout, NULL, 0);
}

void rt_bi_tostring(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_value s = RT_NIL_V;
    rt_tostring(&s, rt_arg(args, nargs, 0));
    ret1_owned(out, nout, s);
}

void rt_bi_tostr(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_value v = rt_arg(args, nargs, 0);
    char buf[32];
    if (v.tag == RT_NUM && rt_arg_opt_bool(args, nargs, 1, false)) {
        // tostr(n, true): hex with the fraction, as pico-8 prints it
        snprintf(buf, sizeof(buf), "0x%04x.%04x", (uint16_t)v.num.i, v.num.f);
        ret1_owned(out, nout, rt_str_new((const uint8_t*)buf, strlen(buf)));
        return;
    }
    const char* text = NULL;
    switch (v.tag) {
        case RT_NIL: text = "[nil]"; break;
        case RT_TAB: text = "[table]"; break;
        case RT_FUN: text = "[function]"; break;
        default: break;
    }
    if (text) {
        ret1_owned(out, nout, rt_str_new((const uint8_t*)text, strlen(text)));
        return;
    }
    rt_value s = RT_NIL_V;
    rt_tostring(&s, v);
    ret1_owned(out, nout, s);
}

// parses a pico-8 number literal (decimal, 0x hex, 0b binary, with optional fraction and sign)
bool rt_parse_number(const uint8_t* s, uint16_t len, fix32_t* result) {
    uint16_t i = 0;
    while (i < len && (s[i] == ' ' || s[i] == '\t')) i++;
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

    while (i < len && (s[i] == ' ' || s[i] == '\t')) i++;
    if (!any || i != len) return false;
    int32_t bits = (int32_t)((integer << 16) | (uint32_t)(frac >> 16));
    if (dec_scale > 1) {
        // like a literal in source: the nearest float to the whole number, scaled and truncated, which is what
        // pico-8 gives
        float f = (float)((double)integer + (double)dec_digits / (double)dec_scale);
        bits = (int32_t)(int64_t)(f * 65536.0f);
    }
    result->bits = neg ? -bits : bits;
    return true;
}

void rt_bi_tonum(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_value v = rt_arg(args, nargs, 0);
    if (v.tag == RT_NUM) {
        ret1(out, nout, v);
        return;
    }
    // pico-8 converts booleans to 1 and 0, which carts use to turn button states into numbers
    if (v.tag == RT_BOOL) {
        ret1(out, nout, RT_INT(v.b ? 1 : 0));
        return;
    }
    fix32_t n;
    if (v.tag == RT_STR && rt_parse_number(rt_str_data(v), rt_str_len(v), &n)) {
        ret1(out, nout, RT_NUM_V(n));
        return;
    }
    // pico-8 returns no value for strings that aren't numbers
    rt_return(out, nout, NULL, 0);
}

void rt_bi_type(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    const char* name = rt_typename(rt_arg(args, nargs, 0));
    ret1_owned(out, nout, rt_str_new((const uint8_t*)name, strlen(name)));
}

void rt_bi_assert(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    if (!rt_truthy(rt_arg(args, nargs, 0))) {
        rt_value msg = rt_arg(args, nargs, 1);
        if (msg.tag == RT_STR) rt_error("assertion failed: %.*s", rt_str_len(msg), rt_str_data(msg));
        rt_error("assertion failed!");
    }
    rt_return(out, nout, args, nargs);
}

// ---- tables ----

void rt_bi_add(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_value t = rt_arg(args, nargs, 0);
    rt_value v = rt_arg(args, nargs, 1);
    // pico-8 quietly ignores add() on nil
    if (t.tag == RT_NIL) {
        ret1(out, nout, v);
        return;
    }
    t = arg_table(args, nargs, 0, "add");
    uint16_t len = rt_rawlen(t);
    if (nargs < 3) {
        rt_rawset(t, RT_INT(len + 1), v);
        ret1(out, nout, v);
        return;
    }
    int16_t at = rt_arg_int(args, nargs, 2, "add");
    if (at < 1) at = 1;
    if (at > len + 1) at = len + 1;
    for (int16_t i = len; i >= at; i--) {
        rt_value moved = get(t, i);
        rt_rawset(t, RT_INT(i + 1), moved);
        rt_decref(moved);
    }
    rt_rawset(t, RT_INT(at), v);
    ret1(out, nout, v);
}

static void remove_at(rt_value t, int16_t at, uint16_t len) {
    for (int16_t i = at; i < len; i++) {
        rt_value moved = get(t, i + 1);
        rt_rawset(t, RT_INT(i), moved);
        rt_decref(moved);
    }
    rt_rawset(t, RT_INT(len), RT_NIL_V);
}

void rt_bi_del(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_value t = rt_arg(args, nargs, 0);
    rt_value v = rt_arg(args, nargs, 1);
    if (t.tag == RT_NIL) {
        rt_return(out, nout, NULL, 0);
        return;
    }
    t = arg_table(args, nargs, 0, "del");
    uint16_t len = rt_rawlen(t);
    for (uint16_t i = 1; i <= len; i++) {
        rt_value e = get(t, i);
        bool found = rt_eq(e, v);
        if (!found) {
            rt_decref(e);
            continue;
        }
        remove_at(t, i, len);
        ret1_owned(out, nout, e);
        return;
    }
    rt_return(out, nout, NULL, 0);
}

void rt_bi_deli(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_value t = arg_table(args, nargs, 0, "deli");
    uint16_t len = rt_rawlen(t);
    int16_t at = rt_arg_opt_int(args, nargs, 1, len);
    if (at < 1 || at > len) {
        rt_return(out, nout, NULL, 0);
        return;
    }
    rt_value removed = get(t, at);
    remove_at(t, at, len);
    ret1_owned(out, nout, removed);
}

void rt_bi_count(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_value t = arg_table(args, nargs, 0, "count");
    uint16_t len = rt_rawlen(t);
    if (nargs < 2) {
        ret1(out, nout, RT_INT(len));
        return;
    }
    int16_t n = 0;
    for (uint16_t i = 1; i <= len; i++) {
        rt_value e = get(t, i);
        n += rt_eq(e, args[1]);
        rt_decref(e);
    }
    ret1(out, nout, RT_INT(n));
}

// pico-8's all()/foreach() step: if the element returned last is no longer at the current position, it was
// deleted during iteration and the next element moved into its place, so don't advance past it
static rt_value all_step(rt_value t, int16_t* i, rt_value* last) {
    rt_value cur = get(t, *i);
    if (rt_eq(cur, *last)) {
        (*i)++;
    }
    rt_decref(cur);
    uint16_t len = rt_rawlen(t);
    rt_value next = get(t, *i);
    while (next.tag == RT_NIL && *i <= len) {
        (*i)++;
        rt_decref(next);
        next = get(t, *i);
    }
    rt_move(last, next);
    rt_value result = RT_NIL_V;
    rt_store(&result, next);
    return result;   // owned
}

void rt_bi_foreach(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_value t = rt_arg(args, nargs, 0);
    rt_value f = rt_arg(args, nargs, 1);
    if (t.tag == RT_NIL) {
        rt_return(out, nout, NULL, 0);
        return;
    }
    t = arg_table(args, nargs, 0, "foreach");
    // keep the table and callback alive even if the callback drops the last other reference
    rt_incref(t);
    rt_incref(f);
    int16_t i = 1;
    rt_value last = RT_NIL_V;
    while (true) {
        rt_value v = all_step(t, &i, &last);
        if (v.tag == RT_NIL) break;
        rt_call(NULL, 0, f, &v, 1);
        rt_decref(v);
    }
    rt_release(&last);
    rt_decref(f);
    rt_decref(t);
    rt_return(out, nout, NULL, 0);
}

// upvalues: 0 = table, 1 = current index, 2 = element returned last
static void all_iter(rt_closure* self, rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    int16_t i = self->up[1].v.num.i;
    rt_value v = all_step(self->up[0].v, &i, &self->up[2].v);
    self->up[1].v = RT_INT(i);
    ret1_owned(out, nout, v);
}

static void empty_iter(rt_closure* self, rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_return(out, nout, NULL, 0);
}

void rt_bi_all(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_value t = rt_arg(args, nargs, 0);
    if (t.tag == RT_NIL) {
        static uint32_t empty_cache;
        rt_value f = RT_NIL_V;
        rt_closure_static(&f, empty_iter, &empty_cache);
        ret1_owned(out, nout, f);
        return;
    }
    t = arg_table(args, nargs, 0, "all");
    rt_value f = rt_closure_new(all_iter, 3, 0);
    rt_closure* c = rt_closure_get(f);
    rt_incref(t);
    c->up[0].v = t;
    c->up[1].v = RT_INT(1);
    c->up[2].v = RT_NIL_V;
    ret1_owned(out, nout, f);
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
    rt_value results[3] = {RT_NIL_V, rt_arg(args, nargs, 0), RT_NIL_V};
    rt_closure_static(&results[0], next_closure, &next_cache);
    rt_return(out, nout, results, 3);
    rt_release(&results[0]);
}

// the entry after index i of t's sequence, and that index; `for k, v in inext, t` starts it from nil. ipairs
// iterates with it too.
void rt_bi_inext(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_value t = rt_arg(args, nargs, 0);
    int16_t i = rt_arg_opt_int(args, nargs, 1, 0) + 1;
    rt_value kv[2] = {RT_INT(i), RT_NIL_V};
    rt_index(&kv[1], t, kv[0]);
    if (kv[1].tag == RT_NIL) {
        rt_return(out, nout, NULL, 0);
    } else {
        rt_return(out, nout, kv, 2);
    }
    rt_release(&kv[1]);
}

static void ipairs_iter(rt_closure* self, rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_bi_inext(out, nout, args, nargs);
}

void rt_bi_ipairs(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_value results[3] = {RT_NIL_V, rt_arg(args, nargs, 0), RT_INT(0)};
    rt_closure_static(&results[0], ipairs_iter, &iter_cache);
    rt_return(out, nout, results, 3);
}

void rt_bi_unpack(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_value t = arg_table(args, nargs, 0, "unpack");
    int16_t first = rt_arg_opt_int(args, nargs, 1, 1);
    int16_t last = rt_arg_opt_int(args, nargs, 2, rt_rawlen(t));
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
    for (uint16_t i = 0; i < n; i++) values[i] = get(t, first + i);
    rt_return(out, nout, values, n);
    for (uint16_t i = 0; i < n; i++) rt_decref(values[i]);
    rt_scratch_free(values, inline_buf);
}

void rt_bi_pack(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_value t = rt_table_new(nargs, 1);
    rt_table_setlist(t, 1, args, nargs);
    static const rt_const_str n_name = {"n", 1};
    if (n_id == 0) {
        uint16_t id;
        rt_register_const_strs(&n_name, 1, &id);
        n_id = id + 1;
    }
    rt_rawset(t, RT_STR_V(n_id - 1), RT_INT(nargs));
    ret1_owned(out, nout, t);
}

void rt_bi_select(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_value n = rt_arg(args, nargs, 0);
    if (n.tag == RT_STR && rt_str_len(n) == 1 && rt_str_data(n)[0] == '#') {
        ret1(out, nout, RT_INT(nargs - 1));
        return;
    }
    int16_t i = rt_arg_int(args, nargs, 0, "select");
    if (i < 0) i = nargs + i;
    if (i < 1) rt_error("bad argument #1 to 'select' (index out of range)");
    if (i >= nargs) {
        rt_return(out, nout, NULL, 0);
        return;
    }
    rt_return(out, nout, args + i, nargs - i);
}

void rt_bi_setmetatable(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_value t = rt_arg(args, nargs, 0);
    rt_setmetatable(t, rt_arg(args, nargs, 1));
    ret1(out, nout, t);
}

void rt_bi_getmetatable(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    ret1(out, nout, rt_getmetatable(rt_arg(args, nargs, 0)));
}

void rt_bi_rawget(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_value v = RT_NIL_V;
    rt_rawget(&v, arg_table(args, nargs, 0, "rawget"), rt_arg(args, nargs, 1));
    ret1_owned(out, nout, v);
}

void rt_bi_rawset(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_value t = arg_table(args, nargs, 0, "rawset");
    rt_rawset(t, rt_arg(args, nargs, 1), rt_arg(args, nargs, 2));
    ret1(out, nout, t);
}

void rt_bi_rawequal(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_value a = rt_arg(args, nargs, 0), b = rt_arg(args, nargs, 1);
    ret1(out, nout, RT_BOOL_V(a.tag == b.tag && a.idx == b.idx));
}

void rt_bi_rawlen(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_value v = rt_arg(args, nargs, 0);
    ret1(out, nout, RT_INT(v.tag == RT_STR ? rt_str_len(v) : rt_rawlen(arg_table(args, nargs, 0, "rawlen"))));
}

// ---- strings ----

void rt_bi_sub(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_value s = rt_arg(args, nargs, 0);
    if (s.tag == RT_NUM) {
        rt_value as_str = RT_NIL_V;
        rt_tostring(&as_str, s);
        rt_value with_str[3] = {as_str, rt_arg(args, nargs, 1), rt_arg(args, nargs, 2)};
        rt_bi_sub(out, nout, with_str, nargs < 3 ? nargs : 3);
        rt_release(&as_str);
        return;
    }
    if (s.tag != RT_STR) rt_error("bad argument #1 to 'sub' (string expected, got %s)", rt_typename(s));
    int32_t len = rt_str_len(s);
    int32_t i = rt_arg_opt_int(args, nargs, 1, 1);
    int32_t j = rt_arg_opt_int(args, nargs, 2, -1);
    if (i < 0) i = len + i + 1;
    if (j < 0) j = len + j + 1;
    if (i < 1) i = 1;
    if (j > len) j = len;
    if (i > j) {
        ret1_owned(out, nout, rt_str_new(NULL, 0));
        return;
    }
    ret1_owned(out, nout, rt_str_new(rt_str_data(s) + i - 1, j - i + 1));
}

void rt_bi_chr(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    // chr(unpack(codes)) decodes whole strings
    uint8_t* buf = malloc(nargs > 0 ? nargs : 1);
    if (buf == NULL) rt_error("out of memory for chr");
    for (uint16_t i = 0; i < nargs; i++) {
        buf[i] = (uint8_t)rt_arg_int(args, nargs, i, "chr");
    }
    rt_value s = rt_str_new(buf, nargs);
    free(buf);
    ret1_owned(out, nout, s);
}

void rt_bi_ord(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_value s = rt_arg(args, nargs, 0);
    if (s.tag != RT_STR) {
        rt_return(out, nout, NULL, 0);
        return;
    }
    int16_t i = rt_arg_opt_int(args, nargs, 1, 1);
    int16_t n = rt_arg_opt_int(args, nargs, 2, 1);
    if (n < 0) n = 0;
    rt_value inline_buf[RT_EXPAND_INLINE];
    rt_value* codes = rt_scratch(inline_buf, RT_EXPAND_INLINE, n);
    uint16_t count = 0;
    for (int16_t k = 0; k < n; k++) {
        int16_t pos = i + k;
        if (pos < 1 || pos > rt_str_len(s)) break;
        codes[count++] = RT_INT(rt_str_data(s)[pos - 1]);
    }
    rt_return(out, nout, codes, count);
    rt_scratch_free(codes, inline_buf);
}

// one piece of a split: a number when it reads as one and conversion is on, otherwise a string
static void split_piece(rt_value t, uint16_t n, const uint8_t* data, uint16_t len, bool convert) {
    fix32_t num;
    rt_value part = convert && rt_parse_number(data, len, &num) ? RT_NUM_V(num) : rt_str_new(data, len);
    rt_rawset(t, RT_INT(n), part);
    rt_decref(part);
}

void rt_bi_split(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_value arg = rt_arg(args, nargs, 0);
    if (arg.tag != RT_STR && arg.tag != RT_NUM) {
        rt_error("bad argument #1 to 'split' (string expected, got %s)", rt_typename(arg));
    }
    // pico-8 splits a number's text
    rt_value s = RT_NIL_V;
    rt_tostring(&s, arg);
    rt_value sep = rt_arg(args, nargs, 1);
    bool convert = rt_arg_opt_bool(args, nargs, 2, true);
    const uint8_t* data = rt_str_data(s);
    uint16_t len = rt_str_len(s);
    rt_value t = rt_table_new(0, 0);
    uint16_t n = 0;
    // a number separator splits into pieces of that many characters, and an empty one into single characters
    bool chunked = sep.tag == RT_NUM || (sep.tag == RT_STR && rt_str_len(sep) == 0);
    if (chunked) {
        uint16_t size = sep.tag == RT_NUM && sep.num.i > 0 ? sep.num.i : 1;
        for (uint16_t at = 0; at < len; at += size) split_piece(t, ++n, data + at, len - at < size ? len - at : size, convert);
        rt_release(&s);
        ret1_owned(out, nout, t);
        return;
    }
    uint8_t sep_char = sep.tag == RT_STR ? rt_str_data(sep)[0] : ',';
    uint16_t start = 0;
    for (uint16_t at = 0; at <= len; at++) {
        if (at < len && data[at] != sep_char) continue;
        split_piece(t, ++n, data + start, at - start, convert);
        start = at + 1;
    }
    rt_release(&s);
    ret1_owned(out, nout, t);
}

// ---- math ----

static fix32_t num0(const rt_value* args, uint16_t nargs, const char* fname) {
    return rt_arg_num(args, nargs, 0, fname);
}

void rt_bi_flr(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    ret1(out, nout, RT_NUM_V(fix32_flr(rt_arg_opt_num(args, nargs, 0, __ZERO))));
}

void rt_bi_ceil(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    ret1(out, nout, RT_NUM_V(fix32_ceil(rt_arg_opt_num(args, nargs, 0, __ZERO))));
}

void rt_bi_abs(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    ret1(out, nout, RT_NUM_V(fix32_abs(num0(args, nargs, "abs"))));
}

void rt_bi_sgn(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    ret1(out, nout, RT_NUM_V(fix32_sign(rt_arg_opt_num(args, nargs, 0, __ZERO))));
}

void rt_bi_min(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    fix32_t a = rt_arg_opt_num(args, nargs, 0, __ZERO), b = rt_arg_opt_num(args, nargs, 1, __ZERO);
    ret1(out, nout, RT_NUM_V(a.bits < b.bits ? a : b));
}

void rt_bi_max(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    fix32_t a = rt_arg_opt_num(args, nargs, 0, __ZERO), b = rt_arg_opt_num(args, nargs, 1, __ZERO);
    ret1(out, nout, RT_NUM_V(a.bits > b.bits ? a : b));
}

void rt_bi_mid(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    fix32_t x = rt_arg_opt_num(args, nargs, 0, __ZERO), y = rt_arg_opt_num(args, nargs, 1, __ZERO),
            z = rt_arg_opt_num(args, nargs, 2, __ZERO);
    int32_t a = x.bits, b = y.bits, c = z.bits;
    int32_t m = (a > b) ? ((b > c) ? b : (a > c ? c : a)) : ((a > c) ? a : (b > c ? c : b));
    ret1(out, nout, RT_NUM_BITS(m));
}

void rt_bi_sqrt(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    ret1(out, nout, RT_NUM_V(fix32_sqrt(num0(args, nargs, "sqrt"))));
}

void rt_bi_sin(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    ret1(out, nout, RT_NUM_V(fix32_sin(num0(args, nargs, "sin"))));
}

void rt_bi_cos(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    ret1(out, nout, RT_NUM_V(fix32_cos(num0(args, nargs, "cos"))));
}

void rt_bi_atan2(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    float dx = fix32_to_float(rt_arg_num(args, nargs, 0, "atan2"));
    float dy = fix32_to_float(rt_arg_num(args, nargs, 1, "atan2"));
    // pico-8 angles are turns, counter-clockwise with y pointing down
    float a = 0.75f + atan2f(dx, dy) / 6.283185307179586f;
    if (a >= 1.0f) a -= 1.0f;
    ret1(out, nout, RT_NUM_V(fix32_from_float(a)));
}

static uint32_t rng_state = 1;

static uint32_t rng_next(void) {
    // xorshift32: deterministic for a given seed on every platform, unlike rand()
    rng_state ^= rng_state << 13;
    rng_state ^= rng_state >> 17;
    rng_state ^= rng_state << 5;
    return rng_state;
}

void rt_bi_srand(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rng_state = (uint32_t)rt_arg_opt_num(args, nargs, 0, __ZERO).bits;
    if (rng_state == 0) rng_state = 0x2545F491;
    rt_return(out, nout, NULL, 0);
}

void rt_bi_rnd(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_value a = rt_arg(args, nargs, 0);
    if (a.tag == RT_TAB) {
        uint16_t len = rt_rawlen(a);
        if (len == 0) {
            rt_return(out, nout, NULL, 0);
            return;
        }
        ret1_owned(out, nout, get(a, 1 + rng_next() % len));
        return;
    }
    fix32_t limit = rt_arg_opt_num(args, nargs, 0, __ONE);
    if (limit.bits <= 0) {
        ret1(out, nout, RT_INT(0));
        return;
    }
    ret1(out, nout, RT_NUM_BITS(rng_next() % (uint32_t)limit.bits));
}

static void bitop_builtin(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs, char op) {
    rt_value r = RT_NIL_V;
    rt_bitop(&r, op, rt_arg(args, nargs, 0), rt_arg(args, nargs, 1));
    ret1(out, nout, r);
}

void rt_bi_band(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) { bitop_builtin(out, nout, args, nargs, '&'); }
void rt_bi_bor(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) { bitop_builtin(out, nout, args, nargs, '|'); }
void rt_bi_bxor(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) { bitop_builtin(out, nout, args, nargs, '^'); }
void rt_bi_shl(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) { bitop_builtin(out, nout, args, nargs, '<'); }
void rt_bi_shr(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) { bitop_builtin(out, nout, args, nargs, '>'); }
void rt_bi_lshr(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) { bitop_builtin(out, nout, args, nargs, 'l'); }
void rt_bi_rotl(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) { bitop_builtin(out, nout, args, nargs, 'L'); }
void rt_bi_rotr(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) { bitop_builtin(out, nout, args, nargs, 'R'); }

void rt_bi_bnot(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_value r = RT_NIL_V;
    rt_bnot(&r, rt_arg(args, nargs, 0));
    ret1(out, nout, r);
}

// ---- test hooks ----

void rt_bi___internal_debug_tables_used(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    ret1(out, nout, RT_INT(rt_debug_tables_used()));
}

void rt_bi___internal_debug_str_used(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    ret1(out, nout, RT_INT(rt_debug_strings_used()));
}

void rt_bi___internal_debug_assert_eq(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_value got = rt_arg(args, nargs, 0), expected = rt_arg(args, nargs, 1);
    if (!rt_eq(got, expected)) {
        printf("Expected: ");
        rt_print_value(expected);
        printf("Got: ");
        rt_print_value(got);
    }
    rt_return(out, nout, NULL, 0);
}
