// a switch over the slot kinds lists every one, so a kind added to lbw/slots.py that the runtime doesn't handle
// fails its build rather than being read as another
#pragma GCC diagnostic error "-Wswitch"
#pragma GCC diagnostic error "-Wswitch-enum"
#include "rt.h"
#include "builtins.h"

#include <stdarg.h>
#include <setjmp.h>
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

// ======================================================================
// handle arenas: objects are allocated individually so pointers stay valid while the arena grows;
// a value refers to its object by index, and a bitmap tracks which slots are free
// ======================================================================

typedef struct {
    uint32_t* used;
    uint32_t* available;
    uint32_t nonfull;
    uint16_t cap;
    uint16_t live;
#ifdef RT_DEBUG_HANDLES
    uint16_t fresh;
#endif
} handle_slots;

typedef struct {
    void** items;
    handle_slots slots;
} arena;

static arena tables;
static arena closures;
static arena coroutines;
static arena boxes;
// the pinned objects of each handle space, fixed when the cart registers its strings, functions and tables
static rt_pinned pinned;

// for what nearly every object access touches: on the ESP32 PSRAM backs most of the heap, and each touch of it
// can cost a cache miss, so these ask for internal RAM first; they still work from PSRAM, only slower
#ifdef ESP_PLATFORM
#include "esp_heap_caps.h"
static void* hot_realloc(void* p, size_t n) {
    return heap_caps_realloc_prefer(p, n, 2, MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT, MALLOC_CAP_8BIT);
}
#else
static void* hot_realloc(void* p, size_t n) {
    return realloc(p, n);
}
#endif

RT_COLD static void slots_grow(handle_slots* slots) {
    uint16_t old_cap = slots->cap;
    uint32_t cap = old_cap ? (uint32_t)old_cap * 2 : 64;
    if (cap > 32768) rt_error("out of object handles");
    slots->used = hot_realloc(slots->used, cap / 8);
    slots->available = hot_realloc(slots->available, ((cap + 1023) / 1024) * sizeof(uint32_t));
    if (!slots->used || !slots->available) rt_error("out of memory growing handles");
    memset(slots->used + old_cap / 32, 0, (cap - old_cap) / 8);
    memset(slots->available, 0, ((cap + 1023) / 1024) * sizeof(uint32_t));
    slots->nonfull = 0;
    for (uint16_t word = 0; word < cap / 32; word++) {
        if (slots->used[word] == UINT32_MAX) continue;
        slots->available[word / 32] |= 1u << (word % 32);
        slots->nonfull |= 1u << (word / 32);
    }
    slots->cap = cap;
}

typedef enum { HANDLES_REUSE, HANDLES_FRESH } handle_reuse;

static void slots_mark(handle_slots* slots, uint16_t idx, uint16_t word) {
    slots->used[word] |= 1u << (idx % 32);
    if (slots->used[word] == UINT32_MAX) {
        slots->available[word / 32] &= ~(1u << (word % 32));
        if (slots->available[word / 32] == 0) slots->nonfull &= ~(1u << (word / 32));
    }
}

static uint16_t slots_take(handle_slots* slots, handle_reuse reuse) {
    uint16_t idx, word;
#ifdef RT_DEBUG_HANDLES
    if (reuse == HANDLES_FRESH) {
        // never hand out a freed handle again, so a stale one dereferences NULL instead of an unrelated object
        while (slots->fresh >= slots->cap) slots_grow(slots);
        idx = slots->fresh++;
        word = idx / 32;
    } else
#endif
    {
        (void)reuse;
        if (slots->nonfull == 0) slots_grow(slots);
        uint16_t group = __builtin_ctz(slots->nonfull);
        word = group * 32 + __builtin_ctz(slots->available[group]);
        idx = word * 32 + __builtin_ctz(~slots->used[word]);
    }
    slots_mark(slots, idx, word);
    slots->live++;
    return idx;
}

// the first n handles, before any other is taken, for objects made later at a handle known in advance
RT_COLD static void slots_reserve(handle_slots* slots, uint16_t n) {
    if (slots->live != 0) rt_error("handles reserved after others were taken");
    while (slots->cap < n) slots_grow(slots);
    for (uint16_t idx = 0; idx < n; idx++) slots_mark(slots, idx, idx / 32);
    slots->live = n;
#ifdef RT_DEBUG_HANDLES
    if (slots->fresh < n) slots->fresh = n;
#endif
}

static void slots_drop(handle_slots* slots, uint16_t idx) {
    if (idx >= slots->cap || !(slots->used[idx / 32] & (1u << (idx % 32)))) rt_error("free object handle");
    uint16_t word = idx / 32;
    slots->used[word] &= ~(1u << (idx % 32));
    slots->available[word / 32] |= 1u << (word % 32);
    slots->nonfull |= 1u << (word / 32);
    slots->live--;
}

static void slots_reset(handle_slots* slots) {
    free(slots->used);
    free(slots->available);
#ifdef RT_DEBUG_HANDLES
    uint16_t fresh = slots->fresh;
    *slots = (handle_slots){.fresh = fresh};
#else
    *slots = (handle_slots){0};
#endif
}

static void arena_items_grow(arena* a, uint16_t cap) {
    if (cap == a->slots.cap) return;
    a->items = hot_realloc(a->items, a->slots.cap * sizeof(void*));
    if (!a->items) rt_error("out of memory growing an arena");
    memset(a->items + cap, 0, (a->slots.cap - cap) * sizeof(void*));
}

static uint16_t arena_alloc(arena* a, void* item) {
    uint16_t cap = a->slots.cap;
    uint16_t idx = slots_take(&a->slots, HANDLES_FRESH);
    arena_items_grow(a, cap);
    a->items[idx] = item;
    return idx;
}

// the first n handles, whose items stay NULL until each is made
static void arena_reserve(arena* a, uint16_t n) {
    uint16_t cap = a->slots.cap;
    slots_reserve(&a->slots, n);
    arena_items_grow(a, cap);
}

static void arena_free(arena* a, uint16_t idx) {
    slots_drop(&a->slots, idx);
    a->items[idx] = NULL;
}

// heap blocks taken outside the pools since the cart started (closures, boxes, coroutines' frames), for rt_debug_heap_use
static uint32_t heap_direct;

static void* heap_block(size_t n) {
    void* p = malloc(n);
    if (p == NULL && n != 0) rt_error("out of memory (%u bytes)", (unsigned)n);
    return p;
}

static void* xmalloc(size_t n) {
    heap_direct++;
    return heap_block(n);
}

static void* xcalloc(size_t n, size_t size) {
    heap_direct++;
    void* p = calloc(n, size);
    if (p == NULL && n != 0) rt_error("out of memory (%u bytes)", (unsigned)(n * size));
    return p;
}

// ======================================================================
// buffer pools: tables' array and hash parts by size class (16 << k bytes), reused before going back to the
// heap. Some carts create and drop thousands of tables a frame, and every malloc and free takes the heap's
// lock, which costs far more on the console than the reuse does.
// ======================================================================

// pooled blocks never reach the allocator, so sanitized builds mark them unusable while they wait
#if defined(__SANITIZE_ADDRESS__)
#include <sanitizer/asan_interface.h>
#define POOL_POISON(p, n) ASAN_POISON_MEMORY_REGION(p, n)
#define POOL_UNPOISON(p, n) ASAN_UNPOISON_MEMORY_REGION(p, n)
#else
#define POOL_POISON(p, n) ((void)(p), (void)(n))
#define POOL_UNPOISON(p, n) ((void)(p), (void)(n))
#endif

#define POOL_CLASSES 17     // 16, 24, 32, 48 .. 3072, 4096 bytes; larger buffers always come from the heap
#define POOL_LARGEST 4096
// Each class keeps as many freed blocks as recent frames took from it (rt_frame_end trims the rest), so a cart that
// rebuilds hundreds of objects every frame never goes back to the heap. Recent rather than last: the console skips
// a draw when the frame ran long, and the frame without one takes far fewer, which would hand back the blocks the
// next frame takes again. A cart that stops needing them hands them back over a few frames.

static void* pool_free_list[POOL_CLASSES];
static uint32_t pool_count[POOL_CLASSES];
static uint32_t pool_taken[POOL_CLASSES];
static uint32_t pool_keep[POOL_CLASSES];

// Classes step by about 1.5 rather than 2: a table is one block of header and fields, and powers of two alone
// would round a 14-field table up to nearly twice its size. Class 2k is 16 << k, class 2k + 1 is 24 << k.
static uint8_t pool_class(size_t bytes) {
    if (bytes <= 16) return 0;
    uint8_t q = 31 - __builtin_clz((uint32_t)bytes - 1);
    return 2 * (q - 4) + (bytes <= (3u << (q - 1)) ? 1 : 2);
}

static size_t pool_class_size(uint8_t k) {
    return (k % 2 ? 24u : 16u) << (k / 2);
}

// the capacity, in bytes, a buffer for `bytes` gets: its class size, or the request when it has no class
static size_t pool_size(size_t bytes) {
    return bytes > POOL_LARGEST ? bytes : pool_class_size(pool_class(bytes));
}

// What the pools handed out since the cart started, to size them by: per class, and for buffers above the largest
// by power of two from 8KB. Fresh blocks came from the heap; live and peak count blocks out at once.
typedef struct {
    uint32_t reused, fresh, freed, live, peak;
} PoolUse;
#define POOL_BIG_BUCKETS 8
static PoolUse pool_use[POOL_CLASSES], pool_big_use[POOL_BIG_BUCKETS];

static PoolUse* pool_use_of(size_t size) {
    if (size <= POOL_LARGEST) return &pool_use[pool_class(size)];
    uint8_t bucket = 31 - __builtin_clz((uint32_t)size - 1) - 12;
    return &pool_big_use[bucket < POOL_BIG_BUCKETS ? bucket : POOL_BIG_BUCKETS - 1];
}

static void pool_use_out(PoolUse* use) {
    if (++use->live > use->peak) use->peak = use->live;
}

// a buffer of pool_size(bytes) with whatever it last held
static void* pool_take(size_t bytes) {
    size_t size = pool_size(bytes);
    if (size <= POOL_LARGEST) {
        uint8_t k = pool_class(size);
        pool_taken[k]++;
        void* p = pool_free_list[k];
        if (p != NULL) {
            POOL_UNPOISON(p, size);
            pool_free_list[k] = *(void**)p;
            pool_count[k]--;
            pool_use[k].reused++;
            pool_use_out(&pool_use[k]);
            return p;
        }
    }
    PoolUse* use = pool_use_of(size);
    use->fresh++;
    pool_use_out(use);
    return heap_block(size);
}

// a zeroed buffer of pool_size(bytes)
static void* pool_alloc(size_t bytes) {
    void* p = pool_take(bytes);
    memset(p, 0, pool_size(bytes));
    return p;
}

// `bytes` is what pool_alloc was asked for, which tells the block's class
static void pool_release(void* p, size_t bytes) {
    if (p == NULL) return;
    size_t size = pool_size(bytes);
    PoolUse* use = pool_use_of(size);
    use->freed++;
    use->live--;
    if (size > POOL_LARGEST) {
        free(p);
        return;
    }
    uint8_t k = pool_class(size);
    *(void**)p = pool_free_list[k];
    pool_free_list[k] = p;
    pool_count[k]++;
    // the link stays readable: LeakSanitizer doesn't follow pointers in poisoned memory, so the rest of the
    // list would be reported as leaked
    POOL_POISON((uint8_t*)p + sizeof(void*), size - sizeof(void*));
}

void rt_frame_end(void) {
    for (uint8_t k = 0; k < POOL_CLASSES; k++) {
        // the most a recent frame took, falling by an eighth a frame
        uint32_t decayed = pool_keep[k] - (pool_keep[k] + 7) / 8;
        pool_keep[k] = pool_taken[k] > decayed ? pool_taken[k] : decayed;
        while (pool_count[k] > pool_keep[k]) {
            void* p = pool_free_list[k];
            POOL_UNPOISON(p, pool_class_size(k));
            pool_free_list[k] = *(void**)p;
            pool_count[k]--;
            free(p);
        }
        pool_taken[k] = 0;
    }
}

// ======================================================================
// errors
// ======================================================================

// weak: the compiler links the runtime with an rt_error of its own, which gives up on working out a call at compile
// time where this one would end the cart
RT_COLD __attribute__((weak)) _Noreturn void rt_error(const char* fmt, ...) {
    va_list ap;
    va_start(ap, fmt);
    printf("runtime error: ");
    vprintf(fmt, ap);
    printf("\n");
    va_end(ap);
    fflush(stdout);
    abort();
}

static rt_unwind* unwind_head;

rt_unwind** rt_unwind_head(void) {
    return &unwind_head;
}

// values a runtime function holds across a call into the cart, released if an error ends the call
typedef struct {
    rt_unwind base;
    rt_value* values;
    uint16_t n;
} held_values;

static void held_values_release(rt_unwind* unwind) {
    held_values* held = (held_values*)unwind;
    for (uint16_t i = 0; i < held->n; i++) rt_release(&held->values[i]);
}

// weak: the compiler's runtime gives up on working out a call at compile time that shows an object's address,
// which differs when the cart runs
__attribute__((weak)) void rt_address_shown(void) {
}

// The strings the runtime gives or looks up itself, pinned with the cart's constants: type()'s and costatus()'s
// answers, tostr()'s of what isn't a number, are then never counted, and finding a metamethod interns nothing
typedef enum {
    NAME_NIL, NAME_BOOLEAN, NAME_NUMBER, NAME_STRING, NAME_TABLE, NAME_FUNCTION, NAME_THREAD,
    NAME_SUSPENDED, NAME_RUNNING, NAME_NORMAL, NAME_DEAD,
    NAME_INDEX, NAME_NEWINDEX, NAME_CALL, NAME_ADD, NAME_SUB, NAME_MUL, NAME_DIV, NAME_IDIV, NAME_MOD, NAME_POW,
    NAME_UNM, NAME_LEN, NAME_CONCAT, NAME_EQ, NAME_LT, NAME_LE, NAME_PAIRS, NAME_IPAIRS, NAME_METATABLE,
    NAME_EMPTY, NAME_TRUE, NAME_FALSE, NAME_NIL_TEXT, NAME_TABLE_TEXT, NAME_FUNCTION_TEXT, NAME_THREAD_TEXT,
    NAMES
} runtime_name;
static const char* const name_text[NAMES] = {
    "nil", "boolean", "number", "string", "table", "function", "thread",
    "suspended", "running", "normal", "dead",
    "__index", "__newindex", "__call", "__add", "__sub", "__mul", "__div", "__idiv", "__mod", "__pow",
    "__unm", "__len", "__concat", "__eq", "__lt", "__le", "__pairs", "__ipairs", "__metatable",
    "", "true", "false", "[nil]", "[table]", "[function]", "[thread]",
};
// the runtime's name for each type, which type() gives
static const uint8_t type_names[RT_TYPE_MASK + 1] = {
    [RT_TYPE_NIL] = NAME_NIL, [RT_TYPE_BOOL] = NAME_BOOLEAN, [RT_TYPE_NUM] = NAME_NUMBER,
    [RT_TYPE_STR] = NAME_STRING, [RT_TYPE_TAB] = NAME_TABLE, [RT_TYPE_FUN] = NAME_FUNCTION, [RT_TYPE_THREAD] = NAME_THREAD,
};

const char* rt_typename(rt_value v) {
    return name_text[type_names[rt_type_of(v)]];
}

// a string, closure or table is pinned or not by its handle, which every value of it must agree with
static void check_pinned(rt_value v, rt_slot_kind kind, const char* where) {
    if (v.tag == rt_handle_value(pinned, kind, v.idx).tag) return;
    rt_error("%s: a %s of handle %u whose tag says it is %s", where, rt_typename(v), v.idx, v.tag & RT_COUNTED ? "counted" : "pinned");
}

RT_COLD void rt_check_kind(rt_value v, uint8_t kinds, const char* where) {
    uint8_t kind = 0;
    switch (rt_type_of(v)) {
        case RT_TYPE_NIL: kind = RT_KIND_NIL; break;
        case RT_TYPE_BOOL: kind = v.b ? RT_KIND_TRUE : RT_KIND_FALSE; break;
        case RT_TYPE_NUM: kind = RT_KIND_NUM; break;
        case RT_TYPE_TAB:
            if (!(v.tag & RT_LOCAL)) check_pinned(v, RT_SLOT_TABLE, where);
            kind = RT_KIND_TAB;
            break;
        case RT_TYPE_THREAD: kind = RT_KIND_THREAD; break;
        case RT_TYPE_STR:
            check_pinned(v, RT_SLOT_STRING, where);
            kind = RT_KIND_STR;
            break;
        case RT_TYPE_FUN:
            check_pinned(v, RT_SLOT_FUNCTION, where);
            kind = RT_KIND_FUN;
            break;
    }
    if (!(kind & kinds)) rt_error("%s: a %s, which the compiler proved it can't be (kinds 0x%02x)", where, rt_typename(v), kinds);
}

RT_COLD void rt_check_empty(rt_value v, const char* where) {
    if (v.tag != RT_NIL) rt_error("%s: a slot holds a %s, which the compiler proved it can't hold anything yet", where, rt_typename(v));
}

// ======================================================================
// strings: interned, so equal contents share one id
// ======================================================================

typedef struct {
    const uint8_t* data;
    uint32_t hash;
    uint16_t len;
    uint16_t refs;   // unused for the pinned strings
} rt_str;

static rt_str* strs;
static handle_slots string_slots;
static uint32_t* strings_owned;

// intern table: open addressing over string ids
#define INTERN_EMPTY 0xFFFF
#define INTERN_DEAD 0xFFFE
static uint16_t* intern;
// a power of two; past 0x8000 it no longer fits the uint16_t the rest of the runtime counts in
static uint32_t intern_cap;
static uint32_t intern_filled;   // live + dead entries

static uint32_t hash_bytes(const uint8_t* data, uint16_t len) {
    uint32_t h = 2166136261u;
    for (uint16_t i = 0; i < len; i++) {
        h = (h ^ data[i]) * 16777619u;
    }
    return h;
}

static void intern_insert(uint16_t id) {
    uint32_t mask = intern_cap - 1;
    uint32_t i = strs[id].hash & mask;
    while (intern[i] != INTERN_EMPTY && intern[i] != INTERN_DEAD) {
        i = (i + 1) & mask;
    }
    if (intern[i] == INTERN_EMPTY) intern_filled++;
    intern[i] = id;
}

// Rebuilt at the size the live strings need, so tombstones don't make it grow: string ids are 16 bits, so it
// never needs more than 0x10000 slots.
static void intern_grow(void) {
    uint32_t old_cap = intern_cap;
    uint16_t* old = intern;
    uint32_t live = 0;
    for (uint32_t i = 0; i < old_cap; i++) live += old[i] != INTERN_EMPTY && old[i] != INTERN_DEAD;
    intern_cap = 64;
    while ((live + 1) * 4 > intern_cap * 3) intern_cap *= 2;
    if (intern_cap > 0x10000) rt_error("too many strings");
    intern = hot_realloc(NULL, intern_cap * sizeof(uint16_t));
    if (!intern) rt_error("out of memory for string index");
    memset(intern, 0xFF, intern_cap * sizeof(uint16_t));
    intern_filled = 0;
    for (uint32_t i = 0; i < old_cap; i++) {
        if (old[i] != INTERN_EMPTY && old[i] != INTERN_DEAD) intern_insert(old[i]);
    }
    free(old);
}

static uint16_t intern_find(const uint8_t* data, uint16_t len, uint32_t hash) {
    if (intern_cap == 0) return INTERN_EMPTY;
    uint32_t mask = intern_cap - 1;
    for (uint32_t i = hash & mask;; i = (i + 1) & mask) {
        uint16_t id = intern[i];
        if (id == INTERN_EMPTY) return INTERN_EMPTY;
        if (id != INTERN_DEAD && strs[id].hash == hash && strs[id].len == len && (len == 0 || memcmp(strs[id].data, data, len) == 0)) {
            return id;
        }
    }
}

static void intern_remove(uint16_t id) {
    uint32_t mask = intern_cap - 1;
    for (uint32_t i = strs[id].hash & mask;; i = (i + 1) & mask) {
        if (intern[i] == id) {
            intern[i] = INTERN_DEAD;
            return;
        }
        if (intern[i] == INTERN_EMPTY) rt_error("interned string %u missing from the intern table", id);
    }
}

static uint16_t str_take_slot(void) {
    uint16_t cap = string_slots.cap;
    uint16_t id = slots_take(&string_slots, HANDLES_REUSE);
    if (cap != string_slots.cap) {
        strs = hot_realloc(strs, string_slots.cap * sizeof(rt_str));
        strings_owned = hot_realloc(strings_owned, string_slots.cap / 8);
        if (!strs || !strings_owned) rt_error("out of memory growing strings");
        memset(strs + cap, 0, (string_slots.cap - cap) * sizeof(rt_str));
        memset(strings_owned + cap / 32, 0, (string_slots.cap - cap) / 8);
    }
    return id;
}

static uint16_t str_alloc_slot(void) {
    // the one-byte strings and the cart's constants must find their handles free, which the compiler counted on
    if (string_slots.live == 0) rt_error("a string was made before the cart registered its constants");
    return str_take_slot();
}

static rt_value str_value(uint16_t id) {
    return rt_handle_value(pinned, RT_SLOT_STRING, id);
}

typedef enum { STRING_OWNED, STRING_PINNED } string_mode;

// a pinned string's bytes are the cart's or the runtime's, and outlive it
static uint16_t str_intern(const uint8_t* data, uint16_t len, string_mode mode) {
    // made with the table, pinned, and kept out of the intern table
    if (len == 1) return data[0];
    uint32_t hash = hash_bytes(data, len);
    uint16_t id = intern_find(data, len, hash);
    if (id != INTERN_EMPTY) {
        // only registering makes pinned strings, before any other, so what it finds is pinned too
        if (mode == STRING_OWNED) rt_incref(str_value(id));
        return id;
    }
    // keep the table at most 3/4 full, counting tombstones
    if ((intern_filled + 1) * 4 > intern_cap * 3) intern_grow();
    id = str_alloc_slot();
    rt_str* s = &strs[id];
    if (mode == STRING_PINNED) {
        s->data = data;
    } else {
        // from the pools tables use: carts build strings a piece at a time, each piece a new string dropped soon
        // after, and the heap takes a lock for every block
        uint8_t* owned = pool_take(len ? len : 1);
        // the empty string may come from a NULL pointer, which memcpy must not be given
        if (len) memcpy(owned, data, len);
        s->data = owned;
        strings_owned[id / 32] |= 1u << (id % 32);
    }
    s->len = len;
    s->hash = hash;
    s->refs = mode == STRING_OWNED ? 1 : 0;
    intern_insert(id);
    return id;
}
#define CHAR_ROW(r) r, r + 1, r + 2, r + 3, r + 4, r + 5, r + 6, r + 7, r + 8, r + 9, r + 10, r + 11, r + 12, r + 13, r + 14, r + 15
static const uint8_t char_bytes[RT_CHAR_STRS] = {
    CHAR_ROW(0x00), CHAR_ROW(0x10), CHAR_ROW(0x20), CHAR_ROW(0x30), CHAR_ROW(0x40), CHAR_ROW(0x50), CHAR_ROW(0x60), CHAR_ROW(0x70),
    CHAR_ROW(0x80), CHAR_ROW(0x90), CHAR_ROW(0xa0), CHAR_ROW(0xb0), CHAR_ROW(0xc0), CHAR_ROW(0xd0), CHAR_ROW(0xe0), CHAR_ROW(0xf0),
};
#undef CHAR_ROW

// the string table as a cart starts with it: the one-byte strings, each at the handle of its byte
static void strings_start(void) {
    for (uint16_t c = 0; c < RT_CHAR_STRS; c++) {
        uint16_t id = str_take_slot();
        if (id != c) rt_error("one-byte string %u got handle %u", c, id);
        strs[id] = (rt_str){.data = &char_bytes[c], .hash = hash_bytes(&char_bytes[c], 1), .len = 1};
    }
}

static uint16_t name_ids[NAMES];
// the names that weren't among the cart's constants, which come with the string table whatever the cart does
static uint16_t names_added;

static rt_value name_value(runtime_name name) {
    return RT_CONST_STR(name_ids[name]);
}

RT_COLD void rt_register_cart_strs(const char* bytes, const uint16_t* offsets, uint16_t n, uint16_t* ids) {
    if (string_slots.live != 0) rt_error("a cart's constants must be the runtime's first strings");
    strings_start();
    for (uint16_t i = 0; i < n; i++) {
        ids[i] = str_intern((const uint8_t*)bytes + offsets[i], offsets[i + 1] - offsets[i], STRING_PINNED);
    }
    // the compiler laid out the cart's constructors for these handles
    for (uint16_t i = 0; i < n; i++) {
        if (ids[i] != RT_CHAR_STRS + i) rt_error("cart constant %u got string handle %u", i, ids[i]);
    }
    for (uint8_t name = 0; name < NAMES; name++) {
        name_ids[name] = str_intern((const uint8_t*)name_text[name], strlen(name_text[name]), STRING_PINNED);
    }
    pinned.strs = string_slots.live;
    names_added = pinned.strs - RT_CHAR_STRS - n;
}

rt_value rt_str_new(const uint8_t* data, uint16_t len) {
    if (len == 1) return rt_str_char(data[0]);
    return str_value(str_intern(data, len, STRING_OWNED));
}

const uint8_t* rt_str_data(rt_value s) {
    return strs[s.idx].data;
}

uint16_t rt_str_len(rt_value s) {
    return strs[s.idx].len;
}

static void str_decref(uint16_t id) {
    rt_str* s = &strs[id];
    if (s->refs == 0) rt_error("string %u released more times than referenced", id);
    if (--s->refs > 0) return;
    intern_remove(id);
    pool_release((void*)s->data, s->len ? s->len : 1);
    s->data = NULL;
    strings_owned[id / 32] &= ~(1u << (id % 32));
    slots_drop(&string_slots, id);
}

// ======================================================================
// tables: an array part for keys 1..arr_len, and an open-addressing hash part for everything else
// ======================================================================

struct rt_entry {
    rt_value key;   // RT_NIL: empty slot; RT_DEAD: deleted
    rt_value value;
};

#define RT_DEAD 0xFF

#if UINTPTR_MAX == UINT32_MAX
_Static_assert(sizeof(rt_table) == 24, "table metadata must fit six words");
#endif
// the runtime finds a table's values just past its header wherever the table is
_Static_assert(offsetof(rt_table_storage, values) == offsetof(rt_table_storage, header) + sizeof(rt_table),
               "a frame table's values must follow its header");

static size_t element_size(rt_slot_kind elements) {
    return rt_kind_size(elements);
}

// the capacity of a table's hash part, which the high bits of its flags keep as a power of two
static uint16_t hash_cap(const rt_table* t) {
    uint8_t log = t->flags >> RT_TABLE_HASH_SHIFT;
    return log ? (uint16_t)(1u << log) : 0;
}

static void set_hash_cap(rt_table* t, uint16_t cap) {
    uint8_t log = cap ? (uint8_t)__builtin_ctz(cap) : 0;
    t->flags = (uint8_t)((t->flags & ((1u << RT_TABLE_HASH_SHIFT) - 1)) | log << RT_TABLE_HASH_SHIFT);
}

static rt_table_storage* table_storage(rt_table* t) {
    return (rt_table_storage*)((char*)t - offsetof(rt_table_storage, header));
}

// The tables the compiler proved die with a frame are built in the arena: a frame notes where the arena reached
// when it started and rewinds to that when it returns, so they take nothing from the heap or the table handles.
// Each is released before its frame returns, which the compiler proved, so a rewind gives back only the memory.
// Its chunks stay once taken for the frames after, so it holds the most any chain of frames used until the cart
// ends; an error ends the cart, which rt_reset rewinds all of, or a coroutine, whose coresume rewinds it to where it
// was when the coroutine resumed.
#define ARENA_CHUNK 4096
typedef struct {
    uint8_t* data;
    uint32_t size;
} arena_chunk;
static arena_chunk* arena_chunks;
static uint16_t arena_chunk_count, arena_chunk_cap;
// the running cart's (rt_register_arena)
static rt_arena* frame_arena;
#ifdef RT_CHECK_LOCAL_LIFETIMES
static rt_table_storage** live_tables;
static uint16_t live_count, live_cap;
// a storage's place among the live tables, live_count for none: found by searching, as the storage header has no
// room for it beside the counts every build keeps there
static uint16_t live_place(const rt_table_storage* storage) {
    uint16_t i = 0;
    while (i < live_count && live_tables[i] != storage) i++;
    return i;
}
#endif
// The tables in frame storage whose parts came from the pool, which they free when they die; an error leaves them
// to rt_reset, which no table handle leads to them
static rt_table_storage** grown_tables;
static uint16_t grown_count, grown_cap;

RT_COLD void rt_register_arena(rt_arena* cart_arena) {
    frame_arena = cart_arena;
    *frame_arena = (rt_arena){0};
}

static rt_value* storage_fields(rt_table_storage* storage) {
    return storage->values;
}

// the chunk whose free run ends at end, or none for an arena not yet in one
static int32_t arena_chunk_ending(const uint8_t* end) {
    for (uint16_t i = 0; i < arena_chunk_count; i++) {
        if (arena_chunks[i].data + arena_chunks[i].size == end) return i;
    }
    return -1;
}

// The frames past the arena's chunk hold nothing, so the next one too small for a frame is replaced
uint8_t* rt_arena_next(uint32_t bytes) {
    uint16_t next = (uint16_t)(arena_chunk_ending(frame_arena->end) + 1);
    if (next == arena_chunk_count) {
        if (arena_chunk_count == arena_chunk_cap) {
            arena_chunk_cap = arena_chunk_cap ? arena_chunk_cap * 2 : 8;
            arena_chunks = realloc(arena_chunks, arena_chunk_cap * sizeof(arena_chunk));
            if (arena_chunks == NULL) rt_error("out of memory for the frame arena");
        }
        arena_chunks[arena_chunk_count++] = (arena_chunk){0};
    }
    arena_chunk* chunk = &arena_chunks[next];
    if (chunk->size < bytes) {
        free(chunk->data);
        chunk->size = bytes > ARENA_CHUNK ? bytes : ARENA_CHUNK;
        chunk->data = xmalloc(chunk->size);
        POOL_POISON(chunk->data, chunk->size);
    }
    frame_arena->top = chunk->data + bytes;
    frame_arena->end = chunk->data + chunk->size;
    return chunk->data;
}

void rt_arena_check_free(const uint8_t* taken, uint32_t bytes) {
#ifdef RT_CHECK_LOCAL_LIFETIMES
    for (uint16_t i = 0; i < live_count; i++) {
        const uint8_t* at = (const uint8_t*)live_tables[i];
        if (at >= taken && at < taken + bytes) rt_error("a table in frame storage outlived its frame");
    }
#else
    (void)taken;
    (void)bytes;
#endif
}

void rt_arena_rewound(rt_arena mark) {
    // from the chunk the mark is in to the one the arena is in, what the frames since took
    int32_t first = arena_chunk_ending(mark.end), last = arena_chunk_ending(frame_arena->end);
    if (first < 0) first = 0;
    for (int32_t i = first; i <= last; i++) {
        uint8_t* from = i == first && mark.top ? mark.top : arena_chunks[i].data;
#ifdef RT_CHECK_LOCAL_LIFETIMES
        uint8_t* to = arena_chunks[i].data + arena_chunks[i].size;
        for (uint16_t j = 0; j < live_count; j++) {
            if ((uint8_t*)live_tables[j] >= from && (uint8_t*)live_tables[j] < to) {
                rt_error("a table in frame storage outlived its frame");
            }
        }
#endif
        POOL_POISON(from, arena_chunks[i].data + arena_chunks[i].size - from);
    }
}

static void arena_reset(void) {
    for (uint16_t i = 0; i < arena_chunk_count; i++) {
        POOL_UNPOISON(arena_chunks[i].data, arena_chunks[i].size);
        free(arena_chunks[i].data);
    }
    free(arena_chunks);
    arena_chunks = NULL;
    arena_chunk_count = arena_chunk_cap = 0;
    if (frame_arena) *frame_arena = (rt_arena){0};
    frame_arena = NULL;
#ifdef RT_CHECK_LOCAL_LIFETIMES
    free(live_tables);
    live_tables = NULL;
    live_count = live_cap = 0;
#endif
    free(grown_tables);
    grown_tables = NULL;
    grown_count = grown_cap = 0;
}

// a table in frame storage whose parts now come from the pool, unless it was already known to
static void storage_grown(rt_table* t) {
    if (!(t->flags & RT_TABLE_LOCAL)) return;
    rt_table_storage* storage = table_storage(t);
    if (storage->grown) return;
    if (grown_count == grown_cap) {
        grown_cap = grown_cap ? grown_cap * 2 : 8;
        grown_tables = realloc(grown_tables, grown_cap * sizeof(*grown_tables));
        if (grown_tables == NULL) rt_error("out of memory for the frame arena");
    }
    grown_tables[grown_count++] = storage;
    storage->grown = grown_count;
}

static void storage_shrunk(rt_table_storage* storage) {
    if (!storage->grown) return;
    rt_table_storage* last = grown_tables[--grown_count];
    grown_tables[storage->grown - 1] = last;
    last->grown = storage->grown;
    storage->grown = 0;
}

// a table of `kind` starting in storage, its struct cleared as arena memory still holds what an earlier frame built
// there
static rt_value storage_begin(rt_table_storage* storage, rt_frame_table kind, uint8_t flags) {
#ifdef RT_CHECK_LOCAL_LIFETIMES
    // by the live set rather than the count, as a cart built without checking lifetimes doesn't zero what it takes
    if (live_place(storage) < live_count) rt_error("a table in frame storage outlived its storage");
    if (live_count == live_cap) {
        live_cap = live_cap ? live_cap * 2 : 8;
        live_tables = realloc(live_tables, live_cap * sizeof(*live_tables));
        if (live_tables == NULL) rt_error("out of memory for the frame arena");
    }
    live_tables[live_count++] = storage;
    if (kind == RT_FRAME_PLAIN) flags |= RT_TABLE_PLAIN;
#endif
    storage->refs = 1;
    storage->grown = 0;
    storage->counts = (rt_table_counts){0, 0};
    memset(&storage->header, 0, sizeof(storage->header));
    storage->header.flags = RT_TABLE_LOCAL | flags;
    storage->header.lua_array = RT_LUA_UNKEPT;
    return (rt_value){.tag = kind == RT_FRAME_PLAIN ? RT_LOCAL_TAB_PLAIN : RT_LOCAL_TAB, .local = storage};
}

// The smallest hash part or layout index, as lbw/layout.py's capacity() starts from. hash_home shifts a 32-bit
// product right by one more than the capacity's leading zeros, which for a capacity of one is the whole width.
#define HASH_MIN_CAP 4
// A local table whose elements live in its storage's buffer, about to grow them: they move to the pool, which
// the table then owns as any other's, and frees when it dies or the runtime resets.
static rt_table_parts* table_heap_parts(rt_table* t) {
    rt_table_parts* parts = &t->parts;
    if (!(t->flags & RT_TABLE_STORAGE_ARRAY)) return parts;
    size_t size = element_size(t->elements);
    void* arr = pool_take(parts->arr_cap * size);
    memcpy(arr, parts->arr, parts->arr_len * size);
    parts->arr = arr;
    parts->arr_cap = pool_size(parts->arr_cap * size) / size;
    t->flags &= (uint8_t)~RT_TABLE_STORAGE_ARRAY;
    storage_grown(t);
    return parts;
}

// the running cart's layouts, by id
static const rt_layout* const* cart_layouts;
static uint16_t cart_layout_count;

// NULL for a table of no layout, which then needs nothing else read to know it
static const rt_layout* table_layout(const rt_table* t) {
    return t->layout ? cart_layouts[t->layout] : NULL;
}

static rt_value* table_values(rt_table* t) {
    return (rt_value*)(t + 1);
}

static rt_table* tab(rt_value t) {
    return t.tag & RT_LOCAL ? &t.local->header : tables.items[t.idx];
}

// What refcounting and field access touch on every table, by handle and apart from the structs: these arrays
// stay small enough for internal RAM, while the structs and their buffers sit in PSRAM. A shaped table's layout
// is fixed for its lifetime, and its values follow its struct, so cached addressing stays valid until it is freed.
static uint16_t* table_refs;
static uint16_t* table_shape;       // the layout id of a shaped table, 0 for any other
static uint16_t table_hot_cap;
// what a heap table counts beside its struct, by handle; only its hash part's new keys read them, so they needn't
// be in internal RAM
static rt_table_counts* table_counts;
// the running cart's copy of where these are, which its compiled accesses read
static rt_tables_view* cart_view;
static void view_publish(void) {
    if (cart_view == NULL) return;
    *cart_view = (rt_tables_view){table_shape, (rt_table* const*)tables.items, pinned};
}

static rt_value env_table;
RT_COLD void rt_register_env(rt_value env) {
    env_table = env;
}
bool rt_is_env(rt_value t) {
    // a table in a frame's storage has no handle to compare, and is never the environment
    return rt_type_of(t) == RT_TYPE_TAB && !(t.tag & RT_LOCAL) && rt_type_of(env_table) == RT_TYPE_TAB
           && t.idx == env_table.idx;
}

static const rt_layout* layout_numbered(uint32_t id) {
    if (id == 0 || id >= cart_layout_count) rt_error("invalid table data");
    return cart_layouts[id];
}

// on table_new's path for every table: with rt_register_tables calling it too, gcc would call it out of line
static inline __attribute__((always_inline)) void table_hot_grow(void) {
    if (table_hot_cap >= tables.slots.cap) return;
    table_refs = hot_realloc(table_refs, tables.slots.cap * sizeof(uint16_t));
    table_shape = hot_realloc(table_shape, tables.slots.cap * sizeof(uint16_t));
    table_counts = realloc(table_counts, tables.slots.cap * sizeof(rt_table_counts));
    if (table_refs == NULL || table_shape == NULL || table_counts == NULL) rt_error("out of memory for tables");
    table_hot_cap = tables.slots.cap;
    // tables.items grew with them
    view_publish();
}

RT_COLD void rt_register_tables(rt_tables_view* view, const rt_layout* const* layouts, uint16_t n, uint16_t pinned_tables) {
    arena_reserve(&tables, pinned_tables);
    table_hot_grow();
    pinned.tabs = pinned_tables;
    cart_view = view;
    cart_layouts = layouts;
    cart_layout_count = n;
    view_publish();
}

// A shaped table that owns its fields is one pool block: its struct, then the values. Other handled tables' structs
// live in chunks that are allocated once and never move or go back to the heap, so making one takes a free
// handle and its slot, with no allocation.
#define TABLE_CHUNK 64
static rt_table** table_chunks;
static uint16_t table_chunk_count;

// on table_new's path for every table: with rt_pin_table calling it too, gcc would call it out of line
static inline __attribute__((always_inline)) rt_table* table_slot(uint16_t idx) {
    uint16_t chunk = idx / TABLE_CHUNK;
    if (chunk >= table_chunk_count) {
        table_chunks = realloc(table_chunks, (chunk + 1) * sizeof(rt_table*));
        if (table_chunks == NULL) rt_error("out of memory for tables");
        while (table_chunk_count <= chunk) table_chunks[table_chunk_count++] = xmalloc(TABLE_CHUNK * sizeof(rt_table));
    }
    return &table_chunks[chunk][idx % TABLE_CHUNK];
}

static bool table_owns_block(const rt_table* t) {
    return !(t->flags & RT_TABLE_LOCAL) && t->layout != 0;
}

const rt_value* rt_array_span(rt_value t, int16_t first, int16_t last) {
    rt_table* tb = tab(t);
    const rt_table_parts* parts = &tb->parts;
    if (tb->elements != RT_SLOT_BOXED || first < 1 || last > parts->arr_len) return NULL;
    return &((const rt_value*)parts->arr)[first - 1];
}

// A value stored is lent by the caller, which the table then takes a reference of, or given: the caller's own
// reference is the table's from then on.
typedef enum { VALUE_LENT, VALUE_GIVEN } value_hand;

#define RELEASE_SLOTS 32
static inline void mark_release(uint32_t* slots, uint16_t slot, rt_value key, rt_value value) {
    bool releasable = (key.tag | value.tag) & RT_COUNTED;
    if (releasable && slot < RELEASE_SLOTS) *slots |= 1u << slot;
}

static rt_value table_new(uint16_t narr, uint16_t nhash, uint16_t inline_bytes, rt_slot_kind elements,
                          rt_slot_counting counting);

// what an array part's elements count, which the table keeps in its flags
static inline rt_slot_counting elements_counting(const rt_table* t) {
    return t->flags & RT_TABLE_UNCOUNTED_ELEMENTS ? RT_COUNTING_NEVER : RT_COUNTING_MAYBE;
}

static inline uint8_t counting_flags(rt_slot_counting counting) {
    switch (counting) {
        case RT_COUNTING_NEVER: return RT_TABLE_UNCOUNTED_ELEMENTS;
        case RT_COUNTING_MAYBE: return 0;
    }
    rt_error("not a counting: %u", (unsigned)counting);
}


// rt_handle_value and rt_shape_handle for a kind known only at run time: one dispatch, after which each kind's facts
// fold
static inline __attribute__((always_inline)) rt_value handle_value(rt_slot_kind kind, uint16_t idx) {
    // arrays of tables are the handle arrays most read, and a dispatch over every handle kind is a jump table
    if (kind == RT_SLOT_COUNTED_TABLE) return rt_handle_value(pinned, RT_SLOT_COUNTED_TABLE, idx);
    switch (kind) {
        case RT_SLOT_STRING: return rt_handle_value(pinned, RT_SLOT_STRING, idx);
        case RT_SLOT_TABLE: return rt_handle_value(pinned, RT_SLOT_TABLE, idx);
        case RT_SLOT_COUNTED_TABLE: return rt_handle_value(pinned, RT_SLOT_COUNTED_TABLE, idx);
        case RT_SLOT_FUNCTION: return rt_handle_value(pinned, RT_SLOT_FUNCTION, idx);
        case RT_SLOT_BOXED:
        case RT_SLOT_MAYBE_NUMBER:
        case RT_SLOT_NUMBER:
        case RT_SLOT_TRUTH:
            break;
    }
    rt_error("not a handle kind: %u", (unsigned)kind);
}

static inline __attribute__((always_inline)) uint16_t value_handle(rt_value value, rt_slot_kind kind,
                                                                  rt_slot_counting counting) {
    switch (kind) {
        case RT_SLOT_STRING: return rt_shape_kept_handle(value, RT_SLOT_STRING, counting);
        case RT_SLOT_TABLE: return rt_shape_kept_handle(value, RT_SLOT_TABLE, counting);
        case RT_SLOT_COUNTED_TABLE: return rt_shape_kept_handle(value, RT_SLOT_COUNTED_TABLE, counting);
        case RT_SLOT_FUNCTION: return rt_shape_kept_handle(value, RT_SLOT_FUNCTION, counting);
        case RT_SLOT_BOXED:
        case RT_SLOT_MAYBE_NUMBER:
        case RT_SLOT_NUMBER:
        case RT_SLOT_TRUTH:
            break;
    }
    rt_error("not a handle kind: %u", (unsigned)kind);
}

// an array part's handle element as a value, for a kind every caller passes as a constant
// an array part that never counts holds pinned objects only, so its handles are read without testing their tags
static inline __attribute__((always_inline)) rt_value handle_element(const rt_table* t, rt_slot_kind kind, uint16_t i) {
    uint16_t handle = ((const uint16_t*)t->parts.arr)[i];
    if (!handle) return RT_NIL_V;
    if (t->flags & RT_TABLE_UNCOUNTED_ELEMENTS) return rt_kept_handle_value(pinned, kind, RT_COUNTING_NEVER, handle - 1u);
    return rt_kept_handle_value(pinned, kind, RT_COUNTING_MAYBE, handle - 1u);
}

// an array part's element as a value, a handle borrowed
static rt_value element_load(const rt_table* t, uint16_t i) {
    rt_slot_kind elements = t->elements;
    const rt_table_parts* parts = &t->parts;
    // the generic paths serve what the compiler couldn't type, mostly boxed arrays, so those skip the dispatch
    if (__builtin_expect(elements == RT_SLOT_BOXED, 1)) return ((const rt_value*)parts->arr)[i];
    // and arrays of tables are the handle arrays most read, which a dispatch over every handle kind would jump to
    if (elements == RT_SLOT_COUNTED_TABLE) return handle_element(t, RT_SLOT_COUNTED_TABLE, i);
    switch (elements) {
        case RT_SLOT_BOXED:
            return ((const rt_value*)parts->arr)[i];
        case RT_SLOT_NUMBER:
            return RT_NUM_BITS(((const int32_t*)parts->arr)[i]);
        case RT_SLOT_TRUTH: {
            uint8_t truth = ((const uint8_t*)parts->arr)[i];
            return truth ? (rt_value){.tag = RT_BOOL, .b = truth - 1u} : RT_NIL_V;
        }
        case RT_SLOT_STRING: return handle_element(t, RT_SLOT_STRING, i);
        case RT_SLOT_TABLE: return handle_element(t, RT_SLOT_TABLE, i);
        case RT_SLOT_COUNTED_TABLE: return handle_element(t, RT_SLOT_COUNTED_TABLE, i);
        case RT_SLOT_FUNCTION: return handle_element(t, RT_SLOT_FUNCTION, i);
        case RT_SLOT_MAYBE_NUMBER:
            break;
    }
    rt_error("an array part kept as slot kind %u", (unsigned)elements);
}

// writes a borrowed value into an element that holds nothing to release, taking its reference; a value of a kind
// the array doesn't keep, or one that counts in an array that never holds one, means the compiler's proof was wrong
static void element_init(rt_table* t, uint16_t i, rt_value value) {
    rt_slot_kind elements = t->elements;
    rt_table_parts* parts = &t->parts;
    if (__builtin_expect(elements == RT_SLOT_BOXED, 1)) {
        rt_incref(value);
        ((rt_value*)parts->arr)[i] = value;
        return;
    }
    switch (rt_kind_repr(elements)) {
        case RT_REPR_BOXED:
            rt_incref(value);
            ((rt_value*)parts->arr)[i] = value;
            return;
        case RT_REPR_WORD:
            if (value.tag != RT_NUM) rt_error("a %s value in an array kept for numbers", rt_typename(value));
            ((int32_t*)parts->arr)[i] = value.num.bits;
            return;
        case RT_REPR_BYTE:
            ((uint8_t*)parts->arr)[i] = rt_shape_truth(value);
            return;
        case RT_REPR_HANDLE:
            ((uint16_t*)parts->arr)[i] = value_handle(value, elements, elements_counting(t));
            rt_incref(value);
            return;
    }
}

static void element_store(rt_table* t, uint16_t i, rt_value value) {
    rt_value old = element_load(t, i);
    element_init(t, i, value);
    rt_decref(old);
}

// a nil written over an element: only the last of a number array can take one, as that shrinks the array
static void element_clear(rt_table* t, uint16_t i) {
    rt_slot_kind elements = t->elements;
    rt_table_parts* parts = &t->parts;
    rt_value old = element_load(t, i);
    switch (rt_kind_repr(elements)) {
        case RT_REPR_BOXED:
            ((rt_value*)parts->arr)[i] = RT_NIL_V;
            break;
        case RT_REPR_WORD:
            if (i + 1u != parts->arr_len) rt_error("a nil inside an array kept for numbers");
            return;
        case RT_REPR_BYTE:
            ((uint8_t*)parts->arr)[i] = 0;
            break;
        case RT_REPR_HANDLE:
            ((uint16_t*)parts->arr)[i] = 0;
            break;
    }
    rt_decref(old);
}

// after the element at the end was cleared, so # stays a border
static void array_shrink(rt_table* t) {
    rt_table_parts* parts = &t->parts;
    parts->arr_len--;
    while (parts->arr_len > 0 && element_load(t, parts->arr_len - 1).tag == RT_NIL) parts->arr_len--;
}

// A shaped table's references are its boxed slots and then of each handle kind the slots but its uncounted ones,
// which a layout keeps after the kind's others, numbered in that order, so the low bits of its release mask say
// which of the first 32 hold one whatever their kind.
static rt_value ref_load(const rt_layout* layout, rt_value* values, uint16_t ref) {
    uint16_t boxed = layout->counts[RT_SLOT_BOXED];
    if (ref < boxed) return values[ref];
    uint16_t nth = ref - boxed;
    uint16_t at = layout->handles;
    // unrolled, so each kind's facts are constants
#pragma GCC unroll 16
    for (rt_slot_kind kind = RT_SLOT_BOXED + 1; kind < RT_SLOT_KINDS; kind++) {
        if (rt_kind_repr(kind) != RT_REPR_HANDLE) continue;
        uint8_t counted = layout->counts[kind] - layout->uncounted[kind];
        if (nth < counted) {
            uint16_t handle = RT_SLOT(values, uint16_t, at + nth * 2u);
            return handle ? handle_value(kind, handle - 1u) : RT_NIL_V;
        }
        nth -= counted;
        at += layout->counts[kind] * 2u;
    }
    rt_error("reference %u past its layout's", ref);
}

// the reference number of a handle slot of a kind, at an offset among the kind's slots that may hold one
static uint16_t handle_ref(const rt_layout* layout, rt_slot_kind slot_kind, uint16_t offset) {
    uint16_t ref = layout->counts[RT_SLOT_BOXED];
    uint16_t at = layout->handles;
#pragma GCC unroll 16
    for (rt_slot_kind kind = RT_SLOT_BOXED + 1; kind < slot_kind; kind++) {
        if (rt_kind_repr(kind) != RT_REPR_HANDLE) continue;
        ref += layout->counts[kind] - layout->uncounted[kind];
        at += layout->counts[kind] * 2u;
    }
    return ref + (offset - at) / 2u;
}

// whether the handle slot of a kind at an offset may hold what counts: the kind's uncounted slots come after its
// others
static bool handle_counted(const rt_layout* layout, rt_slot_kind slot_kind, uint16_t offset) {
    uint16_t at = layout->handles;
#pragma GCC unroll 16
    for (rt_slot_kind kind = RT_SLOT_BOXED + 1; kind < slot_kind; kind++) {
        if (rt_kind_repr(kind) == RT_REPR_HANDLE) at += layout->counts[kind] * 2u;
    }
    return (offset - at) / 2u < (uint16_t)(layout->counts[slot_kind] - layout->uncounted[slot_kind]);
}

// how many of a table's release bits its layout's references take, before its hash slots'
static uint16_t release_refs(const rt_layout* layout) {
    return layout ? layout->refs : 0;
}

// the bits below n of a release mask
static uint32_t low_bits(uint16_t n) {
    return n >= RELEASE_SLOTS ? UINT32_MAX : (1u << n) - 1u;
}

// the bits of a release mask from n on, moved down to bit 0
static uint32_t bits_from(uint32_t mask, uint16_t n) {
    return n >= RELEASE_SLOTS ? 0 : mask >> n;
}


rt_value* rt_shape_begin(const rt_layout* layout, rt_table_storage* storage, rt_frame_table kind, rt_value* table) {
    rt_slot_counting counting = layout->element_counting;
    rt_value tv = storage ? storage_begin(storage, kind, counting_flags(counting))
                          : table_new(0, 0, layout->bytes, layout->elements, counting);
    rt_table* t = tab(tv);
    t->elements = layout->elements;
    // Shared keys need no per-instance clearing; the cart writes every value slot next.
    t->layout = layout->id;
    rt_value* fields = table_values(t);
    // the cart writes every value and presence word next, the nils too, so they aren't cleared here
    if (!storage) table_shape[tv.idx] = layout->id;
    *table = tv;
    return fields;
}

// rt_array_begin's table, its array part with room for n elements and none in it yet
static rt_table_parts* array_begin(uint16_t n, rt_slot_kind elements, rt_slot_counting counting,
                                   rt_table_storage* storage, rt_frame_table kind, rt_value* table) {
    if (storage == NULL) {
        *table = table_new(n, 0, 0, elements, counting);
        return &tab(*table)->parts;
    }
    *table = storage_begin(storage, kind, RT_TABLE_STORAGE_ARRAY | counting_flags(counting));
    rt_table* t = &storage->header;
    t->elements = elements;
    t->parts.arr = storage_fields(storage);
    t->parts.arr_cap = n;
    return &t->parts;
}

// the cart works out every element before it begins the table, converting first those whose conversion could fail
// where freeing the table reads them, so the length covers them from the start
void* rt_array_begin(uint16_t n, rt_slot_kind elements, rt_slot_counting counting, rt_table_storage* storage,
                     rt_frame_table kind, rt_value* table) {
    rt_table_parts* parts = array_begin(n, elements, counting, storage, kind, table);
    parts->arr_len = n;
    return parts->arr;
}

rt_value* rt_shape_new(const rt_layout* layout, rt_value* table) {
    return rt_shape_begin(layout, NULL, RT_FRAME_COUNTED, table);
}

void* rt_array_new(uint16_t n, rt_slot_kind elements, rt_slot_counting counting, rt_value* table) {
    return rt_array_begin(n, elements, counting, NULL, RT_FRAME_COUNTED, table);
}

void rt_values_from_nums(rt_value* values, const int32_t* nums, uint16_t n) {
    for (uint16_t i = 0; i < n; i++) values[i] = RT_NUM_BITS(nums[i]);
}

void rt_values_from_strs(rt_value* values, const uint16_t* strs, uint16_t n) {
    for (uint16_t i = 0; i < n; i++) values[i] = RT_CONST_STR(strs[i]);
}

void rt_array_trim(rt_value tv) {
    rt_table* t = tab(tv);
    rt_table_parts* parts = &t->parts;
    // a nil at the end shrinks the sequence, so # stays a border
    while (parts->arr_len > 0 && element_load(t, parts->arr_len - 1).tag == RT_NIL) parts->arr_len--;
}

static inline __attribute__((always_inline)) void shape_refs(rt_value tv, const uint8_t* refs, uint8_t n,
                                                              value_hand hand) {
    rt_table* t = tab(tv);
    rt_value* fields = table_values(t);
    const rt_layout* layout = table_layout(t);
    // constant keys are pinned, so they need no reference
    for (uint8_t j = 0; j < n; j++) {
        uint8_t i = refs[j];
        rt_value value = ref_load(layout, fields, i);
        if (!(value.tag & RT_COUNTED)) continue;
        if (hand == VALUE_LENT) rt_incref_obj(value);
        if (i < RELEASE_SLOTS) t->release |= 1u << i;
    }
}

void rt_shape_refs(rt_value tv, const uint8_t* checked_refs, uint8_t nchecked) {
    shape_refs(tv, checked_refs, nchecked, VALUE_LENT);
}

void rt_shape_given(rt_value tv, const uint8_t* given_refs, uint8_t ngiven) {
    shape_refs(tv, given_refs, ngiven, VALUE_GIVEN);
}

static rt_value table_new(uint16_t narr, uint16_t nhash, uint16_t inline_bytes, rt_slot_kind elements,
                          rt_slot_counting counting) {
    uint16_t idx = arena_alloc(&tables, NULL);
    rt_table* t = inline_bytes ? pool_take(sizeof(rt_table) + inline_bytes) : table_slot(idx);
    tables.items[idx] = t;
    memset(t, 0, sizeof(*t));
    t->elements = elements;
    t->flags = counting_flags(counting);
    t->lua_array = RT_LUA_UNKEPT;
    table_hot_grow();
    table_refs[idx] = 1;
    table_shape[idx] = 0;
    table_counts[idx] = (rt_table_counts){0, 0};
    rt_table_parts* parts = &t->parts;
    // nothing reads an array part past its length, and what grows the length writes the elements it covers, so
    // the buffer is left as the pool had it
    if (narr) {
        size_t size = element_size(elements);
        parts->arr = pool_take(narr * size);
        parts->arr_cap = pool_size(narr * size) / size;
    }
    if (nhash) {
        uint16_t cap = HASH_MIN_CAP;
        while (cap * 3 < nhash * 4) cap *= 2;
        parts->hash = pool_alloc(cap * sizeof(rt_entry));
        set_hash_cap(t, cap);
    }
    return (rt_value){.tag = RT_TAB, .idx = idx};
}

rt_value rt_table_new(uint16_t narr, uint16_t nhash) {
    rt_value t = table_new(narr, nhash, 0, RT_SLOT_BOXED, RT_COUNTING_MAYBE);
    uint32_t nodes = nhash ? 1 : 0;
    while (nodes < nhash) nodes *= 2;
    rt_keep_sizes(t, narr, (uint16_t)nodes);
    return t;
}

rt_value rt_table_new_typed(uint16_t narr, uint16_t nhash, rt_slot_kind elements, rt_slot_counting counting) {
    return table_new(narr, nhash, 0, elements, counting);
}

// ---- tables from the cart's data (lbw/tabledata.py) ----
enum { DATA_SHAPED, DATA_POSITIONAL, DATA_DICTIONARY };
#define DATA_BEGIN 3
#define DATA_IN_STORAGE (1 << 2)
#define DATA_WITH_ENTRIES (1 << 3)
#define DATA_ELEMENTS_SHIFT 4
#define DATA_ELEMENTS_KIND 7
#define DATA_ELEMENTS_COUNTING_SHIFT 7
_Static_assert(RT_SLOT_KINDS <= DATA_ELEMENTS_KIND + 1, "a table's first byte has room for every element kind");
enum { DATA_NIL, DATA_FALSE, DATA_TRUE, DATA_NUMBER, DATA_STRING, DATA_TABLE };

static uint64_t data_count64(const uint8_t** at) {
    uint64_t value = 0;
    for (uint8_t shift = 0;; shift += 7) {
        uint8_t byte = *(*at)++;
        value |= (uint64_t)(byte & 0x7f) << shift;
        if (!(byte & 0x80)) return value;
    }
}

static uint32_t data_count(const uint8_t** at) {
    return (uint32_t)data_count64(at);
}

// a number's integer part when the low bit is clear, else its bits, either zigzagged
static int32_t data_number_code(uint64_t code) {
    uint32_t zigzag = (uint32_t)(code >> 1);
    int32_t n = (int32_t)(zigzag >> 1) ^ -(int32_t)(zigzag & 1);
    return code & 1 ? n : (int32_t)((uint32_t)n << 16);
}

// borrowed: a table is the run's own reference to it
RT_COLD static rt_value data_item(const uint8_t** at, const rt_value* refs) {
    switch (*(*at)++) {
        case DATA_NIL:
            return RT_NIL_V;
        case DATA_FALSE:
            return RT_FALSE_V;
        case DATA_TRUE:
            return RT_TRUE_V;
        case DATA_NUMBER:
            return RT_NUM_BITS(data_number_code(data_count64(at)));
        case DATA_STRING:
            return RT_CONST_STR(data_count(at));
        case DATA_TABLE:
            return refs[data_count(at)];
    }
    rt_error("invalid table data");
}

// a handle slot's or element's value as the data has it, owned, for the caller to check against its kind: a string
// is a cart's constant, by its handle plus one, which is pinned, and a table is the run's reference plus one
RT_COLD static rt_value data_handle(const uint8_t** at, rt_slot_kind kind, const rt_value* refs) {
    uint32_t data = data_count(at);
    if (!data) return RT_NIL_V;
    rt_value value = rt_kind_type(kind) == RT_TYPE_STR ? RT_CONST_STR(data - 1u) : refs[data - 1];
    rt_incref(value);
    return value;
}

// n elements kept as `elements` into an array part that holds nothing yet, each with its reference
RT_COLD static void data_elements(const uint8_t** at, rt_slot_kind elements, rt_slot_counting counting, void* arr, uint16_t n,
                          const rt_value* refs) {
    for (uint16_t i = 0; i < n; i++) {
        switch (rt_kind_repr(elements)) {
            case RT_REPR_BOXED: {
                rt_value value = data_item(at, refs);
                rt_incref(value);
                ((rt_value*)arr)[i] = value;
                break;
            }
            case RT_REPR_WORD:
                ((int32_t*)arr)[i] = data_number_code(data_count64(at));
                break;
            case RT_REPR_BYTE:
                ((uint8_t*)arr)[i] = *(*at)++;
                break;
            case RT_REPR_HANDLE:
                ((uint16_t*)arr)[i] = value_handle(data_handle(at, elements, refs), elements, counting);
                break;
        }
    }
}

// every slot of a layout, in the order of their kinds, so each unboxed one is written as the cart's constructors
// write them; a reference is marked for release as its value's tag says, as rt_shape_refs marks it
static void data_slots(const uint8_t** at, rt_value tv, rt_value* fields, const rt_layout* layout, const rt_value* refs) {
    rt_table* t = tab(tv);
    uint16_t ref = 0;
    uint8_t* unboxed = (uint8_t*)(fields + layout->counts[RT_SLOT_BOXED]);
    for (rt_slot_kind kind = RT_SLOT_BOXED; kind < RT_SLOT_KINDS; kind++) {
        uint8_t count = layout->counts[kind];
        switch (rt_kind_repr(kind)) {
            case RT_REPR_BOXED:
                for (uint8_t i = 0; i < count; i++, ref++) {
                    rt_value value = data_item(at, refs);
                    rt_incref(value);
                    fields[ref] = value;
                    mark_release(&t->release, ref, RT_NIL_V, value);
                }
                break;
            case RT_REPR_WORD:
                if (kind != RT_SLOT_MAYBE_NUMBER) {
                    for (uint8_t i = 0; i < count; i++, unboxed += 4) {
                        RT_SLOT(unboxed, int32_t, 0) = data_number_code(data_count64(at));
                    }
                    break;
                }
                // each 32 maybe-numbers after the word of their presence bits
                for (uint8_t i = 0, *presence = unboxed; i < count; i++) {
                    if (i % 32u == 0) {
                        presence = unboxed;
                        RT_SLOT(presence, uint32_t, 0) = 0;
                        unboxed += 4;
                    }
                    uint64_t code = data_count64(at);
                    RT_SLOT(unboxed, int32_t, 0) = code ? data_number_code(code - 1) : 0;
                    if (code) RT_SLOT(presence, uint32_t, 0) |= 1u << (i % 32u);
                    unboxed += 4;
                }
                break;
            case RT_REPR_HANDLE:
                for (uint8_t i = 0; i < count; i++, unboxed += 2) {
                    rt_value value = data_handle(at, kind, refs);
                    // the kind's slots that never count come after its others
                    bool counted = i < count - layout->uncounted[kind];
                    RT_SLOT(unboxed, uint16_t, 0) =
                        value_handle(value, kind, counted ? RT_COUNTING_MAYBE : RT_COUNTING_NEVER);
                    if (!counted) continue;
                    mark_release(&t->release, ref, RT_NIL_V, value);
                    ref++;
                }
                break;
            case RT_REPR_BYTE:
                memcpy(unboxed, *at, count);
                *at += count;
                unboxed += count;
                break;
        }
    }
}

RT_COLD void rt_tables_from_data(const uint8_t* data, rt_table_storage* const* storages, const rt_value* inputs,
                         rt_value* outputs) {
    const uint8_t* at = data;
    uint32_t ntables = data_count(&at), ninputs = data_count(&at), noutputs = data_count(&at);
    const uint8_t* named = at;
    for (uint32_t j = 0; j < noutputs; j++) data_count(&at);
    // the run's tables and then what it was given, each table holding the reference it was made with
    size_t bytes = (ntables + ninputs) * sizeof(rt_value);
    rt_value* refs = pool_alloc(bytes);
    if (ninputs) memcpy(refs + ntables, inputs, ninputs * sizeof(rt_value));
    for (uint32_t i = 0; i < ntables; i++) {
        uint8_t first = *at++;
        rt_slot_kind elements = first >> DATA_ELEMENTS_SHIFT & DATA_ELEMENTS_KIND;
        rt_slot_counting counting = first >> DATA_ELEMENTS_COUNTING_SHIFT;
        rt_value tv;
        switch (first & DATA_BEGIN) {
            case DATA_SHAPED: {
                const rt_layout* layout = layout_numbered(data_count(&at));
                rt_table_storage* storage = first & DATA_IN_STORAGE ? storages[data_count(&at)] : NULL;
                rt_value* fields = rt_shape_begin(layout, storage, RT_FRAME_COUNTED, &tv);
                data_slots(&at, tv, fields, layout, refs);
                break;
            }
            case DATA_POSITIONAL: {
                uint16_t n = (uint16_t)data_count(&at);
                rt_table_storage* storage = first & DATA_IN_STORAGE ? storages[data_count(&at)] : NULL;
                // data that can't be read stops it partway, so the length covers the elements once they are written
                rt_table_parts* parts = array_begin(n, elements, counting, storage, RT_FRAME_COUNTED, &tv);
                data_elements(&at, elements, counting, parts->arr, n, refs);
                parts->arr_len = n;
                break;
            }
            case DATA_DICTIONARY: {
                uint16_t narr = (uint16_t)data_count(&at), nhash = (uint16_t)data_count(&at);
                uint16_t n = (uint16_t)data_count(&at);
                tv = table_new(narr, nhash, 0, elements, counting);
                rt_table_parts* parts = &tab(tv)->parts;
                data_elements(&at, elements, counting, parts->arr, n, refs);
                parts->arr_len = n;
                break;
            }
            default:
                rt_error("invalid table data");
        }
        refs[i] = tv;
        // Lua's sizes, plus one, or 0 for a table that keeps none
        uint32_t array = data_count(&at);
        if (array) rt_keep_sizes(tv, (uint16_t)(array - 1), (uint16_t)data_count(&at));
        if (!(first & DATA_WITH_ENTRIES)) continue;
        for (uint32_t entries = data_count(&at); entries; entries--) {
            rt_value key = data_item(&at, refs);
            rt_value value = data_item(&at, refs);
            rt_rawset(tv, key, value);
        }
    }
    for (uint32_t j = 0; j < noutputs; j++) {
        uint32_t i = data_count(&named);
        outputs[j] = refs[i];
        refs[i] = RT_NIL_V;
    }
    // what the run doesn't hand out lives on in the tables holding it
    for (uint32_t i = 0; i < ntables; i++) rt_decref(refs[i]);
    pool_release(refs, bytes);
}

// what a table's references, numbered as ref_load numbers them, hold to release
static void refs_free(rt_table* t, const rt_layout* layout, uint16_t refs) {
    rt_value* values = table_values(t);
    if (refs > RELEASE_SLOTS) {
        for (uint16_t ref = 0; ref < refs; ref++) rt_decref(ref_load(layout, values, ref));
        return;
    }
    for (uint32_t slots = t->release & low_bits(refs); slots; slots &= slots - 1) {
        rt_decref(ref_load(layout, values, __builtin_ctz(slots)));
    }
}

// parts_free walks only the arrays that may count
static inline __attribute__((always_inline)) void handles_free(rt_slot_kind kind, const rt_table_parts* parts) {
    for (uint16_t i = 0; i < parts->arr_len; i++) {
        uint16_t handle = ((const uint16_t*)parts->arr)[i];
        if (handle) rt_decref(rt_kept_handle_value(pinned, kind, RT_COUNTING_MAYBE, handle - 1u));
    }
}

// one loop for the array part's kind, rather than a kind test per element; numbers and truths hold no references
static void elements_free(rt_slot_kind elements, const rt_table_parts* parts) {
    switch (elements) {
        case RT_SLOT_BOXED:
            for (uint16_t i = 0; i < parts->arr_len; i++) rt_decref(((const rt_value*)parts->arr)[i]);
            return;
        case RT_SLOT_STRING: handles_free(RT_SLOT_STRING, parts); return;
        case RT_SLOT_TABLE: handles_free(RT_SLOT_TABLE, parts); return;
        case RT_SLOT_COUNTED_TABLE: handles_free(RT_SLOT_COUNTED_TABLE, parts); return;
        case RT_SLOT_FUNCTION: handles_free(RT_SLOT_FUNCTION, parts); return;
        case RT_SLOT_NUMBER:
        case RT_SLOT_TRUTH:
            return;
        case RT_SLOT_MAYBE_NUMBER:
            break;
    }
    rt_error("an array part kept as slot kind %u", (unsigned)elements);
}

// what a table's parts hold to release, and the buffers it owns, the release bits from `refs` on being its hash slots'
static void parts_free(rt_table* t, uint16_t refs) {
    const rt_table_parts* parts = &t->parts;
    uint16_t cap = hash_cap(t);
    // nor does an array part that never holds what counts
    if (!(t->flags & RT_TABLE_UNCOUNTED_ELEMENTS)) elements_free(t->elements, parts);
    if (refs + cap > RELEASE_SLOTS) {
        for (uint16_t i = 0; i < cap; i++) {
            if (parts->hash[i].key.tag == RT_NIL || parts->hash[i].key.tag == RT_DEAD) continue;
            rt_decref(parts->hash[i].key);
            rt_decref(parts->hash[i].value);
        }
    } else {
        // only the slots marked as holding something to release; the buffer is often in PSRAM, so not
        // reading it at all is what makes freeing cheap
        for (uint32_t slots = bits_from(t->release, refs); slots; slots &= slots - 1) {
            rt_entry* e = &parts->hash[__builtin_ctz(slots)];
            if (e->key.tag == RT_NIL || e->key.tag == RT_DEAD) continue;
            rt_decref(e->key);
            rt_decref(e->value);
        }
    }
    if (!(t->flags & RT_TABLE_STORAGE_ARRAY)) pool_release(parts->arr, parts->arr_cap * element_size(t->elements));
    pool_release(parts->hash, cap * sizeof(rt_entry));
}

#ifdef RT_CHECK_LOCAL_LIFETIMES
// what a table the compiler proved holds nothing to release holds anyway
// a value whose release does nothing in a trusted build: one that isn't counted, or a table in frame storage proven
// to hold nothing to release, which only a build checking lifetimes counts
static bool plain_value(rt_value v) {
    return !(v.tag & RT_COUNTED) || (v.tag & RT_LOCAL && v.local->header.flags & RT_TABLE_PLAIN);
}

static const char* plain_holding(rt_table* t) {
    const rt_layout* layout = table_layout(t);
    uint16_t refs = release_refs(layout);
    // a slot without its release bit holds what the table was lent, which it never releases
    for (uint16_t ref = 0; ref < refs; ref++) {
        bool released = refs > RELEASE_SLOTS || t->release & 1u << ref;
        if (released && !plain_value(ref_load(layout, table_values(t), ref))) return "a reference";
    }
    if (t->meta && t->meta - 1u >= pinned.tabs) return "a counted metatable";
    if (t->parts.hash) return "a hash part";
    if (!(t->flags & RT_TABLE_STORAGE_ARRAY) && t->parts.arr) return "an array from the pool";
    if (!(t->flags & RT_TABLE_UNCOUNTED_ELEMENTS)) {
        for (uint16_t i = 0; i < t->parts.arr_len; i++) {
            if (!plain_value(element_load(t, i))) return "a counted element";
        }
    }
    return NULL;
}
#endif

static void table_destroy(rt_table* t) {
    const rt_layout* layout = table_layout(t);
    uint16_t refs = release_refs(layout);
#ifdef RT_CHECK_LOCAL_LIFETIMES
    const char* held = t->flags & RT_TABLE_PLAIN ? plain_holding(t) : NULL;
    if (held) rt_error("a table in frame storage proven to hold nothing to release holds %s", held);
    if (t->flags & RT_TABLE_LOCAL) {
        uint16_t place = live_place(table_storage(t));
        live_tables[place] = live_tables[--live_count];
    }
#endif
    if (layout) refs_free(t, layout, refs);
    if (t->flags & RT_TABLE_LOCAL) storage_shrunk(table_storage(t));
    parts_free(t, refs);
    if (t->meta) rt_decref(rt_handle_value(pinned, RT_SLOT_TABLE, t->meta - 1u));
    if (table_owns_block(t)) pool_release(t, sizeof(rt_table) + layout->bytes);
}

RT_COLD void rt_pin_table(rt_value* table, uint16_t handle) {
    rt_value t = *table;
    if (handle >= pinned.tabs) rt_error("table handle %u was not reserved for a pinned table", handle);
    if (tables.items[handle] != NULL) rt_error("the pinned table of handle %u was built twice", handle);
    if (t.tag != RT_TAB || table_refs[t.idx] != 1) rt_error("a table was pinned while something else held it");
    rt_table* from = tables.items[t.idx];
    // a table of no layout has its struct in the chunk slot of its handle, which goes to the next table given it
    rt_table* to = table_owns_block(from) ? from : table_slot(handle);
    if (to != from) *to = *from;
    tables.items[handle] = to;
    table_shape[handle] = table_shape[t.idx];
    table_counts[handle] = table_counts[t.idx];
    arena_free(&tables, t.idx);
    table_shape[t.idx] = 0;
    *table = (rt_value){.tag = RT_TAB_PINNED, .idx = handle};
}

static void table_free(uint16_t idx) {
    rt_table* t = tables.items[idx];
    // free first, so a cycle back to this table can't release it twice
    arena_free(&tables, idx);
    table_shape[idx] = 0;
    table_destroy(t);
}

// Keys hash by handle. A cart's constant strings are the first ones the runtime interns, in order, so their
// handles are known at compile time and the compiler can lay out constructors (lbw/layout.py); consecutive
// handles also rarely collide in a small table.
// The slot comes from the product's top bits, which every bit of the key reaches; the low bits of a product only
// see the key's low bits, and a whole number's low half is all zeros.
static uint16_t hash_home(rt_value k, uint16_t cap) {
    uint32_t bits = k.tag & RT_LOCAL ? (uint32_t)(uintptr_t)k.local : k.idx;
    // a number's integer part is its high half: swapped to the low half, consecutive integers spread as
    // consecutive handles do
    if (k.tag == RT_NUM) bits = bits >> 16 | bits << 16;
    // folding the high half into the low one evens out keys that differ in few bits, as aligned pointers and the
    // fractions of one integer do
    bits ^= bits >> 16;
    return ((bits ^ (k.tag << 28)) * 2654435761u) >> (__builtin_clz(cap) + 1);
}

static bool key_eq(rt_value a, rt_value b) {
    return a.tag == b.tag && (a.tag & RT_LOCAL ? a.local == b.local : a.idx == b.idx);
}

static uint16_t shape_find(const rt_layout* shape, rt_value key) {
    // a layout's keys are the cart's constants, which no counted string can be
    if (shape == NULL || key.tag != RT_STR_PINNED) return UINT16_MAX;
    uint16_t mask = shape->cap - 1;
    for (uint16_t slot = hash_home(key, shape->cap);; slot = (slot + 1) & mask) {
        uint8_t index = shape->index[slot];
        if (index == 0) return UINT16_MAX;
        if (shape->keys[index - 1] == key.idx) return index - 1;
    }
}

// Where a slot of a layout is and what it holds. For a boxed slot, offset is its index among the values.
typedef struct {
    rt_slot_kind kind;
    uint8_t bit;
    uint16_t offset;
} slot_place;

static slot_place place_of(const rt_layout* layout, uint16_t slot) {
    uint16_t boxed = layout->counts[RT_SLOT_BOXED];
    if (slot < boxed) return (slot_place){RT_SLOT_BOXED, 0, slot};
    uint16_t nth = slot - boxed;
    uint16_t at = boxed * sizeof(rt_value);
    uint16_t maybe_numbers = layout->counts[RT_SLOT_MAYBE_NUMBER];
    if (nth < maybe_numbers) {
        return (slot_place){RT_SLOT_MAYBE_NUMBER, nth, at + (nth / 32u) * 33u * 4u + 4u + (nth % 32u) * 4u};
    }
    nth -= maybe_numbers;
    at += ((maybe_numbers + 31u) / 32u) * 4u + maybe_numbers * 4u;
    // unrolled, so each kind's size is a constant
#pragma GCC unroll 16
    for (rt_slot_kind kind = RT_SLOT_MAYBE_NUMBER + 1; kind < RT_SLOT_KINDS; kind++) {
        uint8_t count = layout->counts[kind];
        if (nth < count) return (slot_place){kind, 0, at + nth * rt_kind_size(kind)};
        nth -= count;
        at += count * rt_kind_size(kind);
    }
    rt_error("slot %u past its layout's", slot);
}


// what a slot holds, boxed; a handle comes back borrowed
static rt_value slot_load(rt_value* values, slot_place place) {
    switch (place.kind) {
        case RT_SLOT_BOXED:
            return values[place.offset];
        case RT_SLOT_MAYBE_NUMBER:
            if (!(RT_PRESENCE(values, place.offset, place.bit) >> (place.bit % 32u) & 1)) return RT_NIL_V;
            return RT_NUM_BITS(RT_SLOT(values, int32_t, place.offset));
        case RT_SLOT_NUMBER:
            return RT_NUM_BITS(RT_SLOT(values, int32_t, place.offset));
        case RT_SLOT_TRUTH:
            return rt_truth_at(values, place.offset);
        case RT_SLOT_STRING: return rt_handle_at(pinned, values, place.offset, RT_SLOT_STRING);
        case RT_SLOT_TABLE: return rt_handle_at(pinned, values, place.offset, RT_SLOT_TABLE);
        case RT_SLOT_COUNTED_TABLE: return rt_handle_at(pinned, values, place.offset, RT_SLOT_COUNTED_TABLE);
        case RT_SLOT_FUNCTION: return rt_handle_at(pinned, values, place.offset, RT_SLOT_FUNCTION);
    }
    rt_error("not a slot kind: %u", (unsigned)place.kind);
}

// stores a borrowed or given value into a handle slot, for a kind every caller passes as a constant
static inline __attribute__((always_inline)) void handle_store(rt_table* t, rt_value* values, slot_place place,
                                                               rt_value value, value_hand hand) {
    uint16_t* slot = &RT_SLOT(values, uint16_t, place.offset);
    const rt_layout* layout = table_layout(t);
    if (!handle_counted(layout, place.kind, place.offset)) {
        // pinned, so neither it nor what it replaces has a reference to take or release
        *slot = rt_shape_kept_handle(value, place.kind, RT_COUNTING_NEVER);
        return;
    }
    rt_value old = rt_handle_at(pinned, values, place.offset, place.kind);
    *slot = rt_shape_handle(value, place.kind);
    if (hand == VALUE_LENT) rt_incref(value);
    mark_release(&t->release, handle_ref(layout, place.kind, place.offset), RT_NIL_V, value);
    rt_decref(old);
}

// stores a borrowed value into a slot, taking its reference and releasing what the slot held; a value of a kind
// the slot doesn't keep means the compiler's proof was wrong
static void slot_store(rt_table* t, rt_value* values, slot_place place, rt_value value, value_hand hand) {
    switch (place.kind) {
        case RT_SLOT_BOXED:
            if (hand == VALUE_LENT) rt_incref(value);
            rt_move(&values[place.offset], value);
            mark_release(&t->release, place.offset, RT_NIL_V, value);
            return;
        case RT_SLOT_MAYBE_NUMBER:
            if (value.tag == RT_NIL) {
                RT_PRESENCE(values, place.offset, place.bit) &= ~(1u << (place.bit % 32u));
                return;
            }
            rt_shape_maybe_number(values, place.offset, place.bit, value);
            break;
        case RT_SLOT_NUMBER:
            if (value.tag != RT_NUM) rt_error("a %s value in a field kept for numbers", rt_typename(value));
            RT_SLOT(values, int32_t, place.offset) = value.num.bits;
            break;
        case RT_SLOT_TRUTH:
            RT_SLOT(values, uint8_t, place.offset) = rt_shape_truth(value);
            break;
        case RT_SLOT_STRING:
            handle_store(t, values, (slot_place){RT_SLOT_STRING, 0, place.offset}, value, hand);
            return;
        case RT_SLOT_TABLE:
            handle_store(t, values, (slot_place){RT_SLOT_TABLE, 0, place.offset}, value, hand);
            return;
        case RT_SLOT_COUNTED_TABLE:
            handle_store(t, values, (slot_place){RT_SLOT_COUNTED_TABLE, 0, place.offset}, value, hand);
            return;
        case RT_SLOT_FUNCTION:
            handle_store(t, values, (slot_place){RT_SLOT_FUNCTION, 0, place.offset}, value, hand);
            return;
    }
    // the slot keeps no reference, so one given goes back
    if (hand == VALUE_GIVEN) rt_decref(value);
}

// array index for integer keys 1..65535, or 0
static uint16_t array_key(rt_value k) {
    if (k.tag != RT_NUM || k.num.f != 0 || k.num.i <= 0) return 0;
    return (uint16_t)k.num.i;
}

static rt_entry* hash_find(rt_table* t, rt_value key) {
    const rt_table_parts* parts = &t->parts;
    uint16_t cap = hash_cap(t);
    if (cap == 0) return NULL;
    uint16_t mask = cap - 1;
    for (uint16_t i = hash_home(key, cap);; i = (i + 1) & mask) {
        rt_entry* e = &parts->hash[i];
        if (e->key.tag == RT_NIL) return NULL;
        if (e->key.tag != RT_DEAD && key_eq(e->key, key)) return e;
    }
}

// whether a table keeps Lua's sizes (rt_keep_sizes)
static inline __attribute__((always_inline)) bool lua_kept(const rt_table* t) {
    return t->lua_array != RT_LUA_UNKEPT;
}

static rt_table_counts* counts_of(rt_value tv) {
    return tv.tag & RT_LOCAL ? &tv.local->counts : &table_counts[tv.idx];
}

static void hash_grow(rt_table* t, rt_table_counts* counts);

// a hash slot's release bit, after those of the table's layout's references
static void hash_mark(rt_table* t, uint16_t slot, rt_value key, rt_value value) {
    mark_release(&t->release, release_refs(table_layout(t)) + slot, key, value);
}

// takes ownership of the references in key and value
static void hash_insert_owned(rt_table* t, rt_table_counts* counts, rt_value key, rt_value value) {
    if ((uint32_t)(counts->hash_filled + 1) * 4 > (uint32_t)hash_cap(t) * 3) hash_grow(t, counts);
    rt_table_parts* parts = &t->parts;
    uint16_t mask = hash_cap(t) - 1;
    uint16_t i = hash_home(key, hash_cap(t));
    while (parts->hash[i].key.tag != RT_NIL && parts->hash[i].key.tag != RT_DEAD) i = (i + 1) & mask;
    if (parts->hash[i].key.tag == RT_NIL) counts->hash_filled++;
    parts->hash[i].key = key;
    parts->hash[i].value = value;
    hash_mark(t, i, key, value);
}

// A cleared entry is a key Lua still holds when the table keeps its sizes: Lua drops it only when it rehashes, until
// when writing the key again takes no new node. Another table's go now.
static void hash_grow(rt_table* t, rt_table_counts* counts) {
    rt_table_parts* parts = &t->parts;
    uint16_t old_cap = hash_cap(t);
    rt_entry* old = parts->hash;
    bool kept = lua_kept(t);
    uint16_t held = 0;
    for (uint16_t i = 0; i < old_cap; i++) {
        if (old[i].key.tag != RT_NIL && old[i].key.tag != RT_DEAD && (kept || old[i].value.tag != RT_NIL)) held++;
    }
    uint32_t cap = HASH_MIN_CAP;
    while (cap * 3 <= (uint32_t)(held + 1) * 4) cap *= 2;
    if (cap > 0x8000) rt_error("table too large");
    parts->hash = pool_alloc(cap * sizeof(rt_entry));
    storage_grown(t);
    set_hash_cap(t, (uint16_t)cap);
    counts->hash_filled = 0;
    // reinserting marks the slots in their new places
    t->release &= low_bits(release_refs(table_layout(t)));
    for (uint16_t i = 0; i < old_cap; i++) {
        if (old[i].key.tag == RT_NIL || old[i].key.tag == RT_DEAD) continue;
        if (!kept && old[i].value.tag == RT_NIL) {
            rt_decref(old[i].key);
            continue;
        }
        hash_insert_owned(t, counts, old[i].key, old[i].value);
    }
    pool_release(old, old_cap * sizeof(rt_entry));
}

static void array_reserve(rt_table* t, uint16_t n) {
    if (n <= t->parts.arr_cap) return;
    rt_table_parts* parts = table_heap_parts(t);
    if (n <= parts->arr_cap) return;
    uint32_t cap = parts->arr_cap ? parts->arr_cap : 4;
    while (cap < n) cap *= 2;
    if (cap > 0xFFFF) rt_error("table array too large");
    size_t size = element_size(t->elements);
    void* grown = pool_take(cap * size);
    if (parts->arr_len) memcpy(grown, parts->arr, parts->arr_len * size);
    pool_release(parts->arr, parts->arr_cap * size);
    parts->arr = grown;
    parts->arr_cap = pool_size(cap * size) / size;
    storage_grown(t);
}

// Room for n elements, exactly when the array is empty but never less than array_reserve's first buffer, which a
// table adding a few more after the loop would otherwise outgrow at once: a loop reserving again for each of its
// runs over a table it keeps growing still doubles, so the copies stay linear in what it holds.
static void array_room(rt_table* t, uint32_t n) {
    if (n > 0xFFFF || n <= t->parts.arr_cap) return;
    rt_table_parts* parts = table_heap_parts(t);
    if (n <= parts->arr_cap) return;
    uint32_t cap = n > 2u * parts->arr_cap ? n : 2u * parts->arr_cap;
    if (cap < 4) cap = 4;
    if (cap > 0xFFFF) cap = 0xFFFF;
    size_t size = element_size(t->elements);
    void* grown = pool_take(cap * size);
    if (parts->arr_len) memcpy(grown, parts->arr, parts->arr_len * size);
    pool_release(parts->arr, parts->arr_cap * size);
    parts->arr = grown;
    parts->arr_cap = pool_size(cap * size) / size;
    storage_grown(t);
}

void rt_reserve_appends(rt_value tv, int32_t n) {
    if (tv.tag == RT_NIL || n <= 0) return;
    rt_table* t = tab(tv);
    array_room(t, t->parts.arr_len + (uint32_t)n);
}

void rt_reserve_elements(rt_value tv, int32_t n) {
    if (tv.tag == RT_NIL || n <= 0) return;
    array_room(tab(tv), (uint32_t)n);
}

// after the array grew by one, keys that followed it in the hash part now continue the sequence
static void array_absorb_from_hash(rt_table* t) {
    while (hash_cap(t)) {
        rt_value next_key = RT_INT(t->parts.arr_len + 1);
        rt_entry* e = hash_find(t, next_key);
        if (e == NULL || e->value.tag == RT_NIL) return;
        // key 32768 wraps to -32768, a key of the hash part's own rather than the position after 32767
        if (t->parts.arr_len >= 32767) return;
        array_reserve(t, t->parts.arr_len + 1);
        rt_table_parts* parts = &t->parts;
        element_init(t, parts->arr_len++, e->value);
        rt_decref(e->key);
        rt_decref(e->value);
        e->key.tag = RT_DEAD;
        e->value = RT_NIL_V;
    }
}

static rt_value rawget_borrowed(rt_table* t, rt_value key);

// ---- Lua 5.2's sizes (ltable.c) ----
// pico-8's # searches for a border from the size Lua gives the array part, so with holes it gives the border Lua's
// search finds first. That size follows from the order the keys came in: Lua sizes both parts again only when a key
// it doesn't hold finds no free node in its hash part. A table that keeps the sizes (rt_keep_sizes) follows them
// beside its own parts: Lua's array part holds the integer keys up to its size, nil or not, and its hash part's
// nodes every other key the table holds or has held since the last resize, as a key set to nil keeps its node until
// Lua's next resize drops it. The table's own array part past Lua's holds only nodes, a nil there a dead one, and
// may end in nils for them; a dead node of any other key is a hash entry holding nil. A dead node stays where its
// key was, as next() continues from where the key is.
//
// Lua reuses a dead node for a new key whose main position it is, which depends on Lua's hashing of the key, so a
// new key always takes a free node here.

// nums[i] counts the integer keys in (2^(i-1), 2^i], which are at most 32767
#define LUA_SLICES 17

static uint8_t lua_slice(uint16_t k) {
    return k <= 1 ? 0 : (uint8_t)(32 - __builtin_clz((uint32_t)k - 1u));
}

// computesizes: the largest power of two n for which more than half of 1..n are keys, and how many keys are in 1..n
static uint32_t lua_array_size(const uint32_t nums[LUA_SLICES], uint32_t keys, uint32_t* in_array) {
    uint32_t below = 0, n = 0;
    *in_array = 0;
    for (uint32_t i = 0, twotoi = 1; i < LUA_SLICES && twotoi / 2 < keys; i++, twotoi *= 2) {
        if (nums[i] > 0) {
            below += nums[i];
            if (below > twotoi / 2) {
                n = twotoi;
                *in_array = below;
            }
        }
        if (below == keys) break;
    }
    return n;
}

static uint16_t live_slots(rt_table* t) {
    const rt_layout* layout = table_layout(t);
    if (layout == NULL) return 0;
    uint16_t live = 0;
    for (uint16_t slot = 0; slot < layout->n; slot++) {
        live += slot_load(table_values(t), place_of(layout, slot)).tag != RT_NIL;
    }
    return live;
}

// the nodes Lua's hash part has taken: its keys outside the array part, and the dead ones
static uint32_t lua_used(rt_table* t) {
    const rt_table_parts* parts = &t->parts;
    uint32_t used = live_slots(t);
    if (parts->arr_len > t->lua_array) used += parts->arr_len - t->lua_array;
    for (uint16_t i = 0, cap = hash_cap(t); i < cap; i++) {
        const rt_entry* e = &parts->hash[i];
        if (e->key.tag == RT_NIL || e->key.tag == RT_DEAD) continue;
        uint16_t k = array_key(e->key);
        // an integer key within Lua's array part is in that part, whatever part of the table's own holds it
        if (!k || k > t->lua_array) used++;
    }
    return used;
}

// the dead nodes go, as Lua's resize leaves them behind
static void lua_purge(rt_table* t) {
    rt_table_parts* parts = &t->parts;
    for (uint16_t i = 0, cap = hash_cap(t); i < cap; i++) {
        rt_entry* e = &parts->hash[i];
        if (e->key.tag == RT_NIL || e->key.tag == RT_DEAD || e->value.tag != RT_NIL) continue;
        rt_decref(e->key);
        e->key.tag = RT_DEAD;
    }
}

// Lua's resize dropped its dead nodes: the array part's elements past Lua's must all be there, so it ends before
// the first that isn't, and the elements after go to the hash part, each with the reference the array held
static void lua_cut(rt_value tv, rt_table* t) {
    rt_table_parts* parts = &t->parts;
    uint16_t hole = t->lua_array + 1u;
    while (hole <= parts->arr_len && element_load(t, hole - 1).tag != RT_NIL) hole++;
    if (hole > parts->arr_len) return;
    uint16_t len = parts->arr_len;
    parts->arr_len = hole - 1;
    rt_table_counts* counts = counts_of(tv);
    for (uint16_t k = hole + 1u; k <= len; k++) {
        rt_value value = element_load(t, k - 1);
        if (value.tag != RT_NIL) hash_insert_owned(t, counts, RT_INT(k), value);
    }
    while (parts->arr_len > 0 && element_load(t, parts->arr_len - 1).tag == RT_NIL) parts->arr_len--;
}

// rehash: both parts sized again for the keys the table holds and the new one, as pico-8 does it
static void lua_rehash(rt_value tv, rt_table* t, rt_value key) {
    uint32_t nums[LUA_SLICES] = {0};
    uint32_t keys = 0;
    const rt_table_parts* parts = &t->parts;
    for (uint16_t i = 1; i <= parts->arr_len; i++) {
        if (element_load(t, i - 1).tag == RT_NIL) continue;
        nums[lua_slice(i)]++;
        keys++;
    }
    uint32_t total = keys + live_slots(t);
    for (uint16_t i = 0, cap = hash_cap(t); i < cap; i++) {
        const rt_entry* e = &parts->hash[i];
        if (e->key.tag == RT_NIL || e->key.tag == RT_DEAD || e->value.tag == RT_NIL) continue;
        total++;
        uint16_t k = array_key(e->key);
        if (!k) continue;
        nums[lua_slice(k)]++;
        keys++;
    }
    uint16_t k = array_key(key);
    if (k) {
        nums[lua_slice(k)]++;
        keys++;
    }
    total++;
    uint32_t in_array;
    uint32_t array = lua_array_size(nums, keys, &in_array);
    // pico-8's array part never shrinks, the keys past the size Lua would give it staying there, while its hash part
    // is sized for them all the same
    if (array > t->lua_array) t->lua_array = (uint16_t)array;
    uint32_t nodes = total - in_array;
    lua_purge(t);
    lua_cut(tv, t);
    if (!nodes) {
        counts_of(tv)->lua_free = RT_LUA_NO_NODES;
        return;
    }
    uint32_t cap = 1;
    while (cap < nodes) cap *= 2;
    // the new key takes a node unless the array part holds it
    uint32_t used = lua_used(t) + (k == 0 || k > t->lua_array);
    counts_of(tv)->lua_free = (uint16_t)(cap - used);
}

// a key Lua doesn't hold takes a free node, or Lua sizes the table again for it
static void lua_new_key(rt_value tv, rt_table* t, rt_value key) {
    rt_table_counts* counts = counts_of(tv);
    if (counts->lua_free != RT_LUA_NO_NODES && counts->lua_free > 0) {
        counts->lua_free--;
        return;
    }
    lua_rehash(tv, t, key);
}

// whether Lua holds the key: in its array part, or in a node, live or dead
static bool lua_holds(rt_table* t, rt_value key) {
    uint16_t k = array_key(key);
    if (k && (k <= t->lua_array || k <= t->parts.arr_len)) return true;
    if (shape_find(table_layout(t), key) != UINT16_MAX) return true;
    return hash_find(t, key) != NULL;
}

// The size of Lua's array part. A table that doesn't keep Lua's sizes was proven to have no holes, so its array part
// grew by doubling, to 32768 once it held more than 16384; it grows no further, as positions past 32767 are keys
// that wrap around, none of which rehashing counts for the array part.
static uint32_t lua_array_end(const rt_table* t) {
    if (lua_kept(t)) return t->lua_array;
    return t->parts.arr_len > 16384 ? 32768 : t->parts.arr_len;
}

// t at a position past 32767, as Lua's luaH_getint reads it: Lua's array part has slots there no key reaches, and
// past those Lua looks the position up in its hash part as the number it wraps to. Out of line, as only a table that
// long comes here.
RT_COLD static __attribute__((noinline)) rt_value position_past_keys(rt_table* t, int32_t pos) {
    const rt_table_parts* parts = &t->parts;
    if (pos <= parts->arr_len) return element_load(t, (uint16_t)(pos - 1));
    uint32_t array = lua_array_end(t);
    if ((uint32_t)pos <= array) return RT_NIL_V;
    rt_value key = RT_INT(pos);
    uint16_t k = array_key(key);
    // Lua's hash part never holds a key its array part does
    if (k && k <= array) return RT_NIL_V;
    return rawget_borrowed(t, key);
}

// t at a position, as the C side of pico-8 (#, ipairs) reads tables: up to 32767 a position is its key
static inline __attribute__((always_inline)) rt_value position_get(rt_table* t, int32_t pos) {
    if (pos <= 32767) return rawget_borrowed(t, RT_INT(pos));
    return position_past_keys(t, pos);
}

// whether t[k] isn't nil, for a border search
static bool lua_present(rt_table* t, uint32_t k) {
    const rt_table_parts* parts = &t->parts;
    if (k <= parts->arr_len) return element_load(t, k - 1).tag != RT_NIL;
    if (k > 32767) return position_past_keys(t, (int32_t)k).tag != RT_NIL;
    if (!hash_cap(t)) return false;
    const rt_entry* e = hash_find(t, RT_INT(k));
    return e != NULL && e->value.tag != RT_NIL;
}

// luaH_getn: Lua's array part ends in nil, so a border is in it, found by halving; or there is no hash part, and the
// array part's end is the border; or one is searched for past it by doubling
static uint16_t lua_border(rt_value tv, rt_table* t) {
    uint32_t j = t->lua_array;
    uint32_t i = 0;
    if (j > 0 && !lua_present(t, j)) {
        while (j - i > 1) {
            uint32_t m = (i + j) / 2;
            if (lua_present(t, m)) i = m;
            else j = m;
        }
        return (uint16_t)i;
    }
    if (counts_of(tv)->lua_free == RT_LUA_NO_NODES) return (uint16_t)j;
    // unbound_search, whose positions past 32768 are keys that wrap around, so it can find one at every doubling
    i = j;
    j++;
    while (lua_present(t, j)) {
        i = j;
        j *= 2;
        if (j > INT32_MAX) {
            i = 1;
            while (lua_present(t, i)) i++;
            return (uint16_t)(i - 1);
        }
    }
    while (j - i > 1) {
        uint32_t m = (i + j) / 2;
        if (lua_present(t, m)) i = m;
        else j = m;
    }
    return (uint16_t)i;
}

// #t without __len: a table without holes has one border, the end of its array part
static inline __attribute__((always_inline)) uint16_t table_length(rt_value tv, rt_table* t) {
    return lua_kept(t) ? lua_border(tv, t) : t->parts.arr_len;
}

void rt_keep_sizes(rt_value tv, uint16_t array, uint16_t nodes) {
    rt_table* t = tab(tv);
    t->lua_array = array;
    uint32_t used = lua_used(t);
    if (used > nodes) rt_error("a table holding more than its sizes leave room for");
    counts_of(tv)->lua_free = nodes ? (uint16_t)(nodes - used) : RT_LUA_NO_NODES;
}

bool rt_table_sizes(rt_value tv, bool* clean, uint16_t* array, uint16_t* nodes) {
    rt_table* t = tab(tv);
    if (!lua_kept(t)) return false;
    *array = t->lua_array;
    rt_table_counts* counts = counts_of(tv);
    *nodes = counts->lua_free == RT_LUA_NO_NODES ? 0 : (uint16_t)(lua_used(t) + counts->lua_free);
    *clean = true;
    const rt_table_parts* parts = &t->parts;
    for (uint16_t k = t->lua_array + 1u; k <= parts->arr_len; k++) {
        if (element_load(t, k - 1).tag == RT_NIL) *clean = false;
    }
    for (uint16_t i = 0, cap = hash_cap(t); i < cap; i++) {
        const rt_entry* e = &parts->hash[i];
        if (e->key.tag == RT_NIL || e->key.tag == RT_DEAD || e->value.tag != RT_NIL) continue;
        uint16_t k = array_key(e->key);
        if (!k || k > t->lua_array) *clean = false;
    }
    return true;
}

// luaH_resizearray, as SETLIST does it: the array part grows to `array`, and the hash part keeps its size, its dead
// nodes dropped and the keys the array part now holds gone from it
static void lua_resize_array(rt_value tv, rt_table* t, uint16_t array) {
    rt_table_counts* counts = counts_of(tv);
    uint32_t nodes = counts->lua_free == RT_LUA_NO_NODES ? 0 : lua_used(t) + counts->lua_free;
    lua_purge(t);
    t->lua_array = array;
    lua_cut(tv, t);
    counts->lua_free = nodes ? (uint16_t)(nodes - lua_used(t)) : RT_LUA_NO_NODES;
}

void rt_table_listed(rt_value tv, uint16_t last) {
    rt_table* t = tab(tv);
    if (lua_kept(t) && last > t->lua_array) lua_resize_array(tv, t, last);
}

void rt_rawget(rt_value* out, rt_value tv, rt_value key) {
    rt_table* t = tab(tv);
    const rt_table_parts* parts = &t->parts;
    uint16_t ak = array_key(key);
    if (ak && ak <= parts->arr_len) {
        rt_store(out, element_load(t, ak - 1));
        return;
    }
    uint16_t field = shape_find(table_layout(t), key);
    if (field != UINT16_MAX) {
        rt_store(out, slot_load(table_values(t), place_of(table_layout(t), field)));
        return;
    }
    rt_entry* e = hash_find(t, key);
    rt_store(out, e ? e->value : RT_NIL_V);
}

static rt_value rawget_borrowed(rt_table* t, rt_value key) {
    const rt_table_parts* parts = &t->parts;
    uint16_t ak = array_key(key);
    if (ak && ak <= parts->arr_len) return element_load(t, ak - 1);
    uint16_t field = shape_find(table_layout(t), key);
    if (field != UINT16_MAX) return slot_load(table_values(t), place_of(table_layout(t), field));
    rt_entry* e = hash_find(t, key);
    return e ? e->value : RT_NIL_V;
}

// pico-8's all()/foreach() step: if the element returned last is no longer at the current position, it was
// deleted during iteration and the next element moved into its place, so don't advance past it
rt_value rt_all_next_borrowed(rt_value t, int32_t* cursor) {
    if (t.tag == RT_NIL) return RT_NIL_V;
    rt_table* table = tab(t);
    int16_t i = (int16_t)*cursor;
    rt_value next = rawget_borrowed(table, RT_INT(i));
    if (next.tag == RT_NIL) {
        // pico-8 skips nils up to #t as it is at this step, a number, so negative from 32768 on
        int16_t len = (int16_t)table_length(t, table);
        while (next.tag == RT_NIL && i <= len) {
            i++;
            next = rawget_borrowed(table, RT_INT(i));
        }
    }
    *cursor = i + 1;
    return next;
}

rt_value rt_all_next_string(rt_value s, int32_t* cursor) {
    if (s.tag == RT_NIL) return RT_NIL_V;
    int32_t i = *cursor;
    if (i > rt_str_len(s)) return RT_NIL_V;
    *cursor = i + 1;
    return rt_str_char(rt_str_data(s)[i - 1]);
}

uint16_t rt_all_length(rt_value t) {
    if (t.tag == RT_NIL) return 0;
    if (rt_is_str(t)) return rt_str_len(t);
    return rt_rawlen(t);
}

rt_value rt_all_next(rt_value t, int32_t* cursor, rt_value* last) {
    if (t.tag == RT_NIL) return RT_NIL_V;
    // a string's characters can't move under the loop, so the step needs no element given last
    if (rt_is_str(t)) return rt_all_next_string(t, cursor);
    int16_t i = (int16_t)*cursor;
    rt_table* table = tab(t);
    rt_value cur = rawget_borrowed(table, RT_INT(i));
    if (key_eq(cur, *last)) {
        i++;
    } else {
        // __eq's call holds both while it runs, so an error in it leaves nothing held here
        if (rt_eq(cur, *last)) i++;
    }
    table = tab(t);
    rt_value next = rawget_borrowed(table, RT_INT(i));
    if (next.tag == RT_NIL) {
        int16_t len = (int16_t)table_length(t, table);
        while (next.tag == RT_NIL && i <= len) {
            i++;
            next = rawget_borrowed(table, RT_INT(i));
        }
    }
    rt_incref(next);
    rt_move(last, next);
    *cursor = i;
    return next;
}

// t[key] = value into the table's parts, Lua's sizes already made room for the key
static void raw_store(rt_value tv, rt_table* t, rt_value key, rt_value value) {
    uint16_t field = shape_find(table_layout(t), key);
    if (field != UINT16_MAX) {
        slot_store(t, table_values(t), place_of(table_layout(t), field), value, VALUE_LENT);
        return;
    }
    const rt_table_parts* read = &t->parts;
    uint16_t ak = array_key(key);
    if (ak && ak <= read->arr_len) {
        rt_table_parts* parts = &t->parts;
        if (value.tag != RT_NIL) {
            element_store(t, ak - 1, value);
            return;
        }
        if (!lua_kept(t) && ak < parts->arr_len) rt_error("a hole in a table the compiler proved has none");
        element_clear(t, ak - 1);
        // past Lua's array part it leaves a dead node, which the array part keeps
        if (ak == parts->arr_len && ak <= t->lua_array) array_shrink(t);
        return;
    }
    if (ak && ak == read->arr_len + 1 && value.tag != RT_NIL) {
        // the dead node of a key the array part now holds goes
        rt_entry* dead = lua_kept(t) ? hash_find(t, key) : NULL;
        if (dead) {
            dead->key.tag = RT_DEAD;
            dead->value = RT_NIL_V;
        }
        // a key equal to the array length + 1 can't also be in the hash part
        array_reserve(t, ak);
        rt_table_parts* parts = &t->parts;
        element_init(t, parts->arr_len++, value);
        if (hash_cap(t)) array_absorb_from_hash(t);
        return;
    }
    rt_entry* e = hash_find(t, key);
    if (e) {
        // a cleared entry keeps its key until the next rehash, so next() can continue past it during a
        // traversal that clears fields, which Lua allows
        rt_store(&e->value, value);
        hash_mark(t, e - t->parts.hash, e->key, value);
        return;
    }
    if (ak && value.tag != RT_NIL && !lua_kept(t)) {
        rt_error("an integer key past the end of a table the compiler proved has no holes");
    }
    if (value.tag == RT_NIL) {
        // a nil written to a key Lua doesn't hold takes a node all the same, a dead one
        if (!lua_kept(t) || (ak && ak <= t->lua_array)) return;
        rt_incref(key);
        hash_insert_owned(t, counts_of(tv), key, RT_NIL_V);
        return;
    }
    rt_incref(key);
    rt_incref(value);
    hash_insert_owned(t, counts_of(tv), key, value);
}

void rt_rawset(rt_value tv, rt_value key, rt_value value) {
    if (key.tag == RT_NIL) rt_raise("table index is nil");
    rt_table* t = tab(tv);
    if (lua_kept(t) && !lua_holds(t, key)) lua_new_key(tv, t, key);
    raw_store(tv, t, key, value);
}

// Lua's array part at a position past 32767, which no key reaches: the array part grows to it, its slots between
// taking the integer keys Lua's array part holds there, which the hash part kept
static void array_position_store(rt_table* t, uint16_t pos, rt_value value) {
    if (pos <= t->parts.arr_len) {
        if (value.tag != RT_NIL) {
            element_store(t, pos - 1u, value);
            return;
        }
        element_clear(t, pos - 1u);
        if (pos == t->parts.arr_len) array_shrink(t);
        return;
    }
    // Lua's array part takes no node for a nil, and there is nothing at the position to clear
    if (value.tag == RT_NIL) return;
    array_reserve(t, pos);
    rt_table_parts* parts = &t->parts;
    while (parts->arr_len + 1u < pos) {
        rt_entry* e = parts->arr_len < 32767 ? hash_find(t, RT_INT(parts->arr_len + 1)) : NULL;
        if (e != NULL && e->value.tag != RT_NIL) {
            element_init(t, parts->arr_len++, e->value);
            rt_decref(e->key);
            rt_decref(e->value);
            e->key.tag = RT_DEAD;
            e->value = RT_NIL_V;
            continue;
        }
        switch (rt_kind_repr(t->elements)) {
            case RT_REPR_BOXED: ((rt_value*)parts->arr)[parts->arr_len] = RT_NIL_V; break;
            case RT_REPR_WORD: rt_error("a nil inside an array kept for numbers");
            case RT_REPR_BYTE: ((uint8_t*)parts->arr)[parts->arr_len] = 0; break;
            case RT_REPR_HANDLE: ((uint16_t*)parts->arr)[parts->arr_len] = 0; break;
        }
        parts->arr_len++;
    }
    element_init(t, parts->arr_len++, value);
}

// A table rt_rawseti stores at a position past 32767 keeps Lua's sizes from then on, which alone tell where its
// positions past there are: its array part's as lua_array_end gives it, and a hash part of the fewest nodes that hold
// the rest of its keys, as Lua's last rehash would have left it.
static void keep_sizes_past_keys(rt_value tv, rt_table* t) {
    uint32_t array = lua_array_end(t);
    t->lua_array = (uint16_t)array;
    uint32_t used = lua_used(t);
    uint32_t nodes = 1;
    while (nodes < used) nodes *= 2;
    counts_of(tv)->lua_free = used ? (uint16_t)(nodes - used) : RT_LUA_NO_NODES;
}

RT_COLD void rt_rawseti_past_keys(rt_value tv, uint32_t pos, rt_value value) {
    rt_table* t = tab(tv);
    if (!lua_kept(t)) {
        if (pos != t->parts.arr_len + 1u) rt_error("a position past the end of a table the compiler proved has no holes");
        keep_sizes_past_keys(tv, t);
    }
    if (pos > t->lua_array) {
        // past Lua's array part, Lua looks the position up as the number it wraps to
        rt_rawset(tv, RT_INT(pos), value);
        return;
    }
    array_position_store(t, (uint16_t)pos, value);
}

void rt_rawgeti(rt_value* out, rt_value tv, int32_t pos) {
    rt_store(out, position_get(tab(tv), pos));
}

uint16_t rt_rawlen(rt_value tv) {
    return table_length(tv, tab(tv));
}

// A pairs loop's walk, which must keep rt_next's order and its handling of keys the body cleared; rt_next keeps its
// own copy, as sharing these made gcc stop inlining what console code calling it relies on.
// Where a traversal continues after `key`: its array slot, a shaped table's field or its hash slot, counted in that
// order from 0, plus one.
static inline __attribute__((always_inline)) uint32_t next_position(rt_table* t, const rt_table_parts* parts,
                                                                    const rt_layout* layout, rt_value key) {
    if (key.tag == RT_NIL) return 0;
    uint16_t nfields = layout ? layout->n : 0;
    uint16_t ak = array_key(key);
    uint16_t field = shape_find(layout, key);
    rt_entry* e = (ak && ak <= parts->arr_len) ? NULL : hash_find(t, key);
    if (field != UINT16_MAX) return parts->arr_len + field + 1u;
    if (e != NULL) return parts->arr_len + nfields + (uint32_t)(e - parts->hash) + 1;
    // clearing the array's tail during a traversal shrinks it; continue with the hash part
    if (ak) return ak <= parts->arr_len ? ak : parts->arr_len;
    rt_raise("invalid key to 'next'");
}

// The element at position 32768 was given as key -32768, which next() finds as a key of the hash part's or not at all,
// as pico-8's does. Out of line, as only a walk of a table that long comes here.
RT_COLD static __attribute__((noinline)) uint32_t after_position_32768(rt_table* t, const rt_table_parts* parts,
                                                               const rt_layout* layout) {
    return next_position(t, parts, layout, RT_INT(32768));
}

// the first entry at or after *pos, borrowed, leaving *pos just past it; false when there is none
static inline __attribute__((always_inline)) bool entry_from(rt_table* t, const rt_table_parts* parts,
                                                             const rt_layout* layout, uint32_t* pos, rt_value* key,
                                                             rt_value* value) {
    uint16_t nfields = layout ? layout->n : 0;
    uint32_t at = *pos;
    if (__builtin_expect(at == 32768, 0) && parts->arr_len >= 32768) at = after_position_32768(t, parts, layout);
    for (; at < parts->arr_len; at++) {
        rt_value v = element_load(t, at);
        if (v.tag == RT_NIL) continue;
        *pos = at + 1;
        *key = RT_INT(at + 1);
        *value = v;
        return true;
    }
    for (; at < parts->arr_len + nfields; at++) {
        uint16_t field = at - parts->arr_len;
        rt_value v = slot_load(table_values(t), place_of(layout, field));
        if (v.tag == RT_NIL) continue;
        *pos = at + 1;
        *key = RT_CONST_STR(layout->keys[field]);
        *value = v;
        return true;
    }
    for (uint32_t i = at - parts->arr_len - nfields; i < hash_cap(t); i++) {
        const rt_entry* e = &parts->hash[i];
        if (e->key.tag == RT_NIL || e->key.tag == RT_DEAD || e->value.tag == RT_NIL) continue;
        *pos = parts->arr_len + nfields + i + 1;
        *key = e->key;
        *value = e->value;
        return true;
    }
    return false;
}

// Whether the entry just before pos still has `key`, so next_position(key) is pos: a key in the array part is that
// slot's index, a field's is its layout's, and a key in the hash part is in it once, and can't also be in the array
// part or the layout.
static bool continues_at(const rt_table* t, const rt_layout* layout, uint32_t pos, rt_value key) {
    if (pos == 0) return key.tag == RT_NIL;
    const rt_table_parts* parts = &t->parts;
    uint16_t nfields = layout ? layout->n : 0;
    uint32_t at = pos - 1;
    if (at < parts->arr_len) return key_eq(key, RT_INT(pos));
    at -= parts->arr_len;
    if (at < nfields) return key.tag == RT_STR_PINNED && key.idx == layout->keys[at];
    at -= nfields;
    if (at >= hash_cap(t)) return false;
    const rt_entry* e = &parts->hash[at];
    uint16_t ak = array_key(key);
    return e->key.tag != RT_DEAD && key_eq(e->key, key) && !(ak && ak <= parts->arr_len);
}

bool rt_next(rt_value tv, rt_value key, rt_value* out_key, rt_value* out_value) {
    rt_table* t = tab(tv);
    const rt_table_parts* parts = &t->parts;
    uint16_t nfields = table_layout(t) ? table_layout(t)->n : 0;
    uint32_t pos;   // array slots, shared-shape fields, then hash slots
    if (key.tag == RT_NIL) {
        pos = 0;
    } else {
        uint16_t ak = array_key(key);
        uint16_t field = shape_find(table_layout(t), key);
        rt_entry* e = (ak && ak <= parts->arr_len) ? NULL : hash_find(t, key);
        if (field != UINT16_MAX) {
            pos = parts->arr_len + field + 1u;
        } else if (e != NULL) {
            pos = parts->arr_len + nfields + (uint32_t)(e - parts->hash) + 1;
        } else if (ak) {
            // clearing the array's tail during a traversal shrinks it; continue with the hash part
            pos = ak <= parts->arr_len ? ak : parts->arr_len;
        } else {
            rt_raise("invalid key to 'next'");
        }
    }
    for (; pos < parts->arr_len; pos++) {
        rt_value value = element_load(t, pos);
        if (value.tag == RT_NIL) continue;
        rt_store(out_key, RT_INT(pos + 1));
        rt_store(out_value, value);
        return true;
    }
    for (; pos < parts->arr_len + nfields; pos++) {
        uint16_t field = pos - parts->arr_len;
        rt_value value = slot_load(table_values(t), place_of(table_layout(t), field));
        if (value.tag == RT_NIL) continue;
        rt_store(out_key, RT_CONST_STR(table_layout(t)->keys[field]));
        rt_store(out_value, value);
        return true;
    }
    for (uint32_t i = pos - parts->arr_len - nfields; i < hash_cap(t); i++) {
        rt_entry* e = &parts->hash[i];
        if (e->key.tag == RT_NIL || e->key.tag == RT_DEAD || e->value.tag == RT_NIL) continue;
        rt_store(out_key, e->key);
        rt_store(out_value, e->value);
        return true;
    }
    return false;
}

rt_value rt_pairs_next(rt_value tv, int32_t* cursor, rt_value* last, rt_value* value) {
    if (tv.tag == RT_NIL) return RT_NIL_V;
    rt_table* t = tab(tv);
    const rt_table_parts* parts = &t->parts;
    const rt_layout* layout = table_layout(t);
    uint32_t pos = *cursor;
    if (!continues_at(t, layout, pos, *last)) pos = next_position(t, parts, layout, *last);
    rt_value k, v;
    if (!entry_from(t, parts, layout, &pos, &k, &v)) {
        if (value != NULL) rt_release(value);
        return RT_NIL_V;
    }
    *cursor = pos;
    rt_store(last, k);
    if (value != NULL) rt_store(value, v);
    return k;
}

rt_value rt_pairs_next_borrowed(rt_value tv, int32_t* cursor, rt_value* value) {
    *value = RT_NIL_V;
    if (tv.tag == RT_NIL) return RT_NIL_V;
    rt_table* t = tab(tv);
    const rt_table_parts* parts = &t->parts;
    const rt_layout* layout = table_layout(t);
    uint32_t pos = *cursor;
    rt_value k;
    if (!entry_from(t, parts, layout, &pos, &k, value)) return RT_NIL_V;
    *cursor = pos;
    return k;
}

// inext's step, which reads the position after the key the cursor holds as an integer of C's, so the key 32767 is
// followed by position 32768, which has no key of its own and is given as -32768, and that by -32767
static inline __attribute__((always_inline)) rt_value ipairs_element(rt_value tv, int32_t* cursor, int32_t* pos) {
    if (tv.tag == RT_NIL) return RT_NIL_V;
    *pos = *cursor + 1;
    return position_get(tab(tv), *pos);
}

rt_value rt_ipairs_next(rt_value tv, int32_t* cursor, rt_value* value) {
    int32_t pos;
    rt_value v = ipairs_element(tv, cursor, &pos);
    if (v.tag == RT_NIL) {
        rt_release(value);
        return RT_NIL_V;
    }
    *cursor = (int16_t)pos;
    rt_store(value, v);
    return RT_INT(pos);
}

rt_value rt_ipairs_next_borrowed(rt_value tv, int32_t* cursor, rt_value* value) {
    int32_t pos;
    rt_value v = ipairs_element(tv, cursor, &pos);
    if (value != NULL) *value = v;
    if (v.tag == RT_NIL) return RT_NIL_V;
    *cursor = (int16_t)pos;
    return RT_INT(pos);
}

void rt_table_setlist(rt_value tv, uint16_t first, const rt_value* values, uint16_t n) {
    if (n) rt_table_listed(tv, first + n - 1);
    // SETLIST stores by position, as add does
    for (uint16_t i = 0; i < n; i++) {
        rt_rawseti(tv, (uint32_t)first + i, values[i]);
    }
}

// what getmetatable gives in place of a metatable holding __metatable, which also keeps setmetatable from replacing it
static rt_value protection(rt_value meta) {
    if (meta.tag == RT_NIL) return RT_NIL_V;
    return rawget_borrowed(tab(meta), name_value(NAME_METATABLE));
}

void rt_setmetatable(rt_value tv, rt_value meta) {
    if (!rt_is_table(tv)) rt_raise("setmetatable on a %s value", rt_typename(tv));
    if (meta.tag & RT_LOCAL) rt_error("local table used as a metatable");
    if (rt_type_of(meta) != RT_TYPE_TAB && meta.tag != RT_NIL) rt_raise("metatable must be a table or nil");
    rt_table* t = tab(tv);
    rt_value old = t->meta ? rt_handle_value(pinned, RT_SLOT_TABLE, t->meta - 1u) : RT_NIL_V;
    if (protection(old).tag != RT_NIL) rt_raise("cannot change a protected metatable");
    rt_meta_put(t, meta);
    rt_decref(old);
}

rt_value rt_getmetatable(rt_value tv) {
    if (!rt_is_table(tv)) return RT_NIL_V;
    rt_table* t = tab(tv);
    return t->meta ? rt_handle_value(pinned, RT_SLOT_TABLE, t->meta - 1u) : RT_NIL_V;
}

rt_value rt_raw_getmetatable(rt_value t) {
    rt_value meta = rt_getmetatable(t);
    rt_incref(meta);
    return meta;
}

rt_value rt_std_getmetatable(rt_value t) {
    rt_value meta = rt_getmetatable(t);
    rt_value shown = protection(meta);
    if (shown.tag == RT_NIL) shown = meta;
    rt_incref(shown);
    return shown;
}

rt_value rt_type_name(rt_value v) {
    return name_value(type_names[rt_type_of(v)]);
}

static rt_value metamethod(rt_value v, runtime_name name) {
    rt_value meta = rt_getmetatable(v);
    if (meta.tag == RT_NIL) return RT_NIL_V;
    return rawget_borrowed(tab(meta), name_value(name));
}

// ======================================================================
// reference counting
// ======================================================================

static void closure_free(uint16_t idx);

// a coroutine: its body, and the frames of the resumable functions it is suspended in, bottom first
typedef enum { CO_SUSPENDED, CO_RUNNING, CO_NORMAL, CO_DEAD } co_status;
typedef struct {
    rt_value body;
    rt_frame** frames;
    uint16_t depth;
    uint16_t frames_cap;
    uint16_t resume_depth;   // while resuming, the next frame to hand back
    uint16_t refs;
    co_status status;
    bool started;
    bool resuming;           // re-entering its frames, down to the yield it suspended at
    bool suspending;         // unwinding to coresume after a yield
    // what yield hands to coresume, or coresume to the resumed yield
    rt_value* transfer;
    uint16_t ntransfer;
    // while it runs, where its coresume catches an error; then the error's message, which that coresume returns
    struct co_catch* catching;
    rt_value error;
} rt_co;

static void coroutine_free(uint16_t idx);

// A heap table's count is the one most taken and released, so its tag is tested first; the rest switch on the tag
// without its local bit, which keeps the cases as close together as the types
void rt_incref_obj(rt_value v) {
    if (v.tag == RT_TAB) {
        if (table_refs[v.idx] == UINT16_MAX) rt_error("table reference count overflow");
        table_refs[v.idx]++;
        return;
    }
    switch (v.tag & (RT_TYPE_MASK | RT_COUNTED)) {
        case RT_STR_COUNTED:
            if (strs[v.idx].refs == UINT16_MAX) rt_error("string reference count overflow");
            strs[v.idx].refs++;
            return;
        case RT_TAB:
            if (v.local->refs == UINT16_MAX) rt_error("table reference count overflow");
            v.local->refs++;
            return;
        case RT_FUN_COUNTED: {
            rt_closure* c = closures.items[v.idx];
            if (c->refs == UINT16_MAX) rt_error("closure reference count overflow");
            c->refs++;
            return;
        }
        case RT_THREAD: {
            rt_co* co = coroutines.items[v.idx];
            if (co->refs == UINT16_MAX) rt_error("coroutine reference count overflow");
            co->refs++;
            return;
        }
        default:
            return;
    }
}

void rt_decref_obj(rt_value v) {
    if (v.tag == RT_TAB) {
        if (table_refs[v.idx] == 0) rt_error("table released more times than referenced");
        if (--table_refs[v.idx] == 0) table_free(v.idx);
        return;
    }
    switch (v.tag & (RT_TYPE_MASK | RT_COUNTED)) {
        case RT_STR_COUNTED:
            str_decref(v.idx);
            return;
        case RT_TAB:
            if (v.local->refs == 0) rt_error("table released more times than referenced");
            if (--v.local->refs == 0) table_destroy(&v.local->header);
            return;
        case RT_FUN_COUNTED: {
            rt_closure* c = closures.items[v.idx];
            if (c->refs == 0) rt_error("closure released more times than referenced");
            if (--c->refs == 0) closure_free(v.idx);
            return;
        }
        case RT_THREAD: {
            rt_co* co = coroutines.items[v.idx];
            if (co->refs == 0) rt_error("coroutine released more times than referenced");
            if (--co->refs == 0) coroutine_free(v.idx);
            return;
        }
        default:
            return;
    }
}

// ======================================================================
// boxes and closures
// ======================================================================

rt_box* rt_box_new(rt_value initial) {
    rt_box* b = xmalloc(sizeof(rt_box));
    rt_incref(initial);
    b->v = initial;
    b->refs = 1;
    b->idx = arena_alloc(&boxes, b);
    return b;
}

void rt_box_incref(rt_box* box) {
    if (box->refs == UINT16_MAX) rt_error("box reference count overflow");
    box->refs++;
}

void rt_box_decref(rt_box* box) {
    if (box->refs == 0) rt_error("box reference count underflow");
    if (--box->refs > 0) return;
    rt_value v = box->v;
    arena_free(&boxes, box->idx);
    free(box);
    rt_decref(v);
}

rt_value rt_closure_new(rt_fn fn, uint8_t nup, const uint32_t* boxed) {
    rt_closure* c = xcalloc(1, sizeof(rt_closure) + nup * sizeof(rt_upval));
    c->fn = fn;
    c->refs = 1;
    c->nup = nup;
    c->boxed = boxed;
    c->idx = arena_alloc(&closures, c);
    return (rt_value){.tag = RT_FUN_COUNTED, .idx = c->idx};
}

rt_closure* rt_closure_get(rt_value f) {
    return closures.items[f.idx];
}

RT_COLD void rt_register_closures(uint16_t end) {
    if (end < RT_RUNTIME_CLOSURES) rt_error("a cart's closures must come after the runtime's");
    arena_reserve(&closures, end);
    pinned.funs = end;
}

void rt_closure_static(rt_value* out, rt_fn fn, uint16_t handle) {
    if (handle >= pinned.funs) rt_error("closure handle %u was not reserved for a function without upvalues", handle);
    if (closures.items[handle] == NULL) {
        rt_closure* c = xcalloc(1, sizeof(rt_closure));
        c->fn = fn;
        c->idx = handle;
        closures.items[handle] = c;
    }
    rt_move(out, (rt_value){.tag = RT_FUN_PINNED, .idx = handle});
}

static void closure_free(uint16_t idx) {
    rt_closure* c = closures.items[idx];
    arena_free(&closures, idx);
    for (uint8_t i = 0; i < c->nup; i++) {
        if (c->boxed[i / 32u] & (1u << (i % 32u))) {
            rt_box_decref(c->up[i].box);
        } else {
            rt_decref(c->up[i].v);
        }
    }
    free(c);
}

// ======================================================================
// calls and returns
// ======================================================================

// the pending RT_MULTRET results; grows to the largest result list seen and stays that size
static rt_value* rt_mret;
static uint16_t rt_mret_n, rt_mret_cap;

rt_value* rt_scratch(rt_value* inline_buf, uint16_t inline_cap, uint32_t n) {
    if (n <= inline_cap) return inline_buf;
    rt_value* values = malloc(n * sizeof(rt_value));
    if (values == NULL) rt_error("out of memory for %u values", (unsigned)n);
    return values;
}

void rt_scratch_free(rt_value* values, rt_value* inline_buf) {
    if (values != inline_buf) free(values);
}

rt_value* rt_expand_results(rt_value* inline_buf, uint16_t fixed, uint16_t* count) {
    rt_value* values = rt_scratch(inline_buf, fixed + RT_EXPAND_INLINE, (uint32_t)fixed + rt_mret_n);
    // ownership moves to the array: the next rt_return must not release these again
    // the buffer only exists once some call has returned multiple results
    if (rt_mret_n > 0) {
        memcpy(values + fixed, rt_mret, rt_mret_n * sizeof(rt_value));
        memset(rt_mret, 0, rt_mret_n * sizeof(rt_value));
    }
    *count = fixed + rt_mret_n;
    rt_mret_n = 0;
    return values;
}

rt_value* rt_expand_values(rt_value* inline_buf, uint16_t fixed, const rt_value* src, uint16_t n, uint16_t* count) {
    rt_value* values = rt_scratch(inline_buf, fixed + RT_EXPAND_INLINE, (uint32_t)fixed + n);
    for (uint16_t i = 0; i < n; i++) {
        values[fixed + i] = src[i];
        rt_incref(src[i]);
    }
    *count = fixed + n;
    return values;
}

rt_value* rt_values_keep(const rt_value* values, uint16_t n) {
    if (n == 0) return NULL;
    rt_value* kept = rt_scratch(NULL, 0, n);
    for (uint16_t i = 0; i < n; i++) {
        kept[i] = values[i];
        rt_incref(values[i]);
    }
    return kept;
}

void rt_values_drop(rt_value* values, uint16_t n) {
    for (uint16_t i = 0; i < n; i++) rt_decref(values[i]);
    free(values);
}

void rt_expand_end(rt_value* values, rt_value* inline_buf, uint16_t fixed, uint16_t count) {
    for (uint16_t i = fixed; i < count; i++) rt_release(&values[i]);
    rt_scratch_free(values, inline_buf);
}

void rt_expand_drop(rt_value* values, uint16_t fixed, uint16_t count) {
    for (uint16_t i = fixed; i < count; i++) rt_release(&values[i]);
    // rt_scratch took the heap only for what its inline buffer of fixed + RT_EXPAND_INLINE values couldn't hold
    if (count > fixed + RT_EXPAND_INLINE) free(values);
}

void rt_return(rt_value* out, uint8_t nout, const rt_value* values, uint16_t n) {
    // nearly every call wants exactly one result
    if (nout == 1) {
        rt_store(&out[0], n > 0 ? values[0] : RT_NIL_V);
        return;
    }
    if (nout == RT_MULTRET) {
        // the new results take references first: `values` may be the old results themselves
        for (uint16_t i = 0; i < n; i++) rt_incref(values[i]);
        for (uint16_t i = 0; i < rt_mret_n; i++) rt_release(&rt_mret[i]);
        if (n > rt_mret_cap) {
            rt_mret = realloc(rt_mret, n * sizeof(rt_value));
            if (rt_mret == NULL) rt_error("out of memory for %u results", n);
            rt_mret_cap = n;
        }
        if (n > 0) memcpy(rt_mret, values, n * sizeof(rt_value));
        rt_mret_n = n;
        return;
    }
    for (uint8_t i = 0; i < nout; i++) {
        rt_store(&out[i], i < n ? values[i] : RT_NIL_V);
    }
}


// set by resumable call sites just before they dispatch, and taken by the frame of a resumable callee; any
// other call clears it, so a frame only learns it may suspend when nothing but resumable frames lie below
static bool co_pending_resumable;

static void call_mm(rt_value* out, uint8_t nout, rt_value handler, const rt_value* args, uint16_t nargs);

// an array from rt_scratch a runtime function holds across a call into the cart, whose values it borrows
typedef struct {
    rt_unwind base;
    rt_value* values;
    rt_value* inline_buf;
} held_scratch;

static void held_scratch_release(rt_unwind* unwind) {
    held_scratch* held = (held_scratch*)unwind;
    rt_scratch_free(held->values, held->inline_buf);
}

// a call of what isn't a function, kept out of rt_call: the room its arguments take with the value in front would
// otherwise be in the frame of every call between the cart's functions, a recursive one's at every level
static __attribute__((noinline)) void call_through_metamethod(rt_value* out, uint8_t nout, rt_value f,
                                                              const rt_value* args, uint16_t nargs) {
    rt_value handler = metamethod(f, NAME_CALL);
    if (handler.tag == RT_NIL) rt_raise("attempt to call a %s value", rt_typename(f));
    rt_value inline_buf[RT_EXPAND_INLINE + 1];
    held_scratch held = {.values = rt_scratch(inline_buf, RT_EXPAND_INLINE + 1, (uint32_t)nargs + 1),
                         .inline_buf = inline_buf};
    held.values[0] = f;
    if (nargs) memcpy(held.values + 1, args, nargs * sizeof(rt_value));
    rt_unwind_push(&unwind_head, &held.base, held_scratch_release);
    call_mm(out, nout, handler, held.values, nargs + 1);
    rt_unwind_pop(&unwind_head, &held.base);
    held_scratch_release(&held.base);
}

void rt_call(rt_value* out, uint8_t nout, rt_value f, const rt_value* args, uint16_t nargs) {
    co_pending_resumable = false;
    if (!rt_is_fun(f)) {
        call_through_metamethod(out, nout, f, args, nargs);
        return;
    }
    rt_closure* c = rt_closure_get(f);
    c->fn(c, out, nout, args, nargs);
}

// A builtin's loop compiled to walk its table, started from another value f. The compiler makes such a loop only
// where nothing callable but the builtin starts it: a function called in the builtin's place gives its results beside
// the builtin's to the loop's step, which makes the loop the generic one. So f can't be called, and calling it errors.
RT_COLD void rt_call_fails(rt_value f) {
    if (!rt_is_fun(f) && metamethod(f, NAME_CALL).tag == RT_NIL) rt_raise("attempt to call a %s value", rt_typename(f));
    rt_error("a loop calls a %s the compiler found it never calls", rt_typename(f));
}

// calls an owned method with the arguments, the receiver first, and releases it
static void call_owned_method(rt_value* out, uint8_t nout, rt_value method, rt_value name, const rt_value* args,
                              uint16_t nargs) {
    if (method.tag == RT_NIL) {
        rt_raise("attempt to call method '%.*s' (a nil value)", rt_str_len(name), rt_str_data(name));
    }
    held_values held = {.values = &method, .n = 1};
    rt_unwind_push(&unwind_head, &held.base, held_values_release);
    rt_call(out, nout, method, args, nargs);
    rt_unwind_pop(&unwind_head, &held.base);
    rt_release(&method);
}

void rt_method_call(rt_value* out, uint8_t nout, rt_value name, const rt_value* args, uint16_t nargs) {
    rt_value method = RT_NIL_V;
    rt_index(&method, args[0], name);
    call_owned_method(out, nout, method, name, args, nargs);
}

void rt_call_method(rt_value* out, uint8_t nout, rt_value method, uint16_t name, const rt_value* args, uint16_t nargs) {
    // the method may replace itself in its receiver while it runs
    rt_incref(method);
    call_owned_method(out, nout, method, RT_CONST_STR(name), args, nargs);
}

// ======================================================================
// coroutines
// ======================================================================

static rt_co* co_current;

RT_COLD void rt_check_outside_coroutines(const char* where) {
    if (co_current != NULL) rt_error("%s: runs in a coroutine, which the compiler proved it never does", where);
}

RT_COLD static void co_set_transfer(rt_co* co, const rt_value* values, uint16_t n) {
    for (uint16_t i = 0; i < co->ntransfer; i++) rt_release(&co->transfer[i]);
    free(co->transfer);
    co->transfer = n ? xmalloc(n * sizeof(rt_value)) : NULL;
    for (uint16_t i = 0; i < n; i++) {
        co->transfer[i] = values[i];
        rt_incref(values[i]);
    }
    co->ntransfer = n;
}

static void frame_free(rt_frame* f) {
    if (f->self != NULL) rt_decref(rt_handle_value(pinned, RT_SLOT_FUNCTION, f->self->idx));
    free(f);
}

// what its frames own, for a coroutine dropped while suspended in them or ended by an error in them
RT_COLD static void co_drop_frames(rt_co* co) {
    for (uint16_t i = co->depth; i > 0; i--) {
        co->frames[i - 1]->release(co->frames[i - 1]);
        frame_free(co->frames[i - 1]);
    }
    co->depth = 0;
}

static void coroutine_free(uint16_t idx) {
    rt_co* co = coroutines.items[idx];
    arena_free(&coroutines, idx);
    co_drop_frames(co);
    free(co->frames);
    co_set_transfer(co, NULL, 0);
    rt_decref(co->body);
    free(co);
}

// where a coroutine's coresume goes back to when an error ends the coroutine
typedef struct co_catch {
    jmp_buf at;
    // the chain's head and the arena's top when it resumed: what is past them is the coroutine's
    rt_unwind* chain;
    rt_arena arena;
} co_catch;

// An error ended the running coroutine: what the frames it leaves own is released while they are still there,
// then its coresume takes over.
static _Noreturn void co_fail(rt_value message) {
    rt_co* co = co_current;
    co_catch* catching = co->catching;
    while (unwind_head != catching->chain) {
        rt_unwind* unwind = unwind_head;
        unwind_head = unwind->below;
        unwind->release(unwind);
    }
    co_drop_frames(co);
    co->resuming = false;
    co->suspending = false;
    co_pending_resumable = false;
#if defined(RT_CHECK_LOCAL_LIFETIMES) || defined(__SANITIZE_ADDRESS__)
    rt_arena_rewound(catching->arena);
#endif
    *frame_arena = catching->arena;
    co->error = message;
    longjmp(catching->at, 1);
}

RT_COLD _Noreturn void rt_raise(const char* fmt, ...) {
    va_list ap, measure;
    va_start(ap, fmt);
    va_copy(measure, ap);
    int length = vsnprintf(NULL, 0, fmt, measure);
    va_end(measure);
    char* text = xmalloc((size_t)length + 1);
    vsnprintf(text, (size_t)length + 1, fmt, ap);
    va_end(ap);
    if (co_current == NULL) rt_error("%s", text);
    if (length > UINT16_MAX) rt_error("an error message of %d bytes", length);
    rt_value message = rt_str_new((const uint8_t*)text, (uint16_t)length);
    free(text);
    co_fail(message);
}

void* rt_frame_enter(size_t size, rt_fn fn, rt_closure* self, void (*release)(rt_frame*)) {
    rt_co* co = co_current;
    if (co != NULL && co->resuming) {
        rt_frame* f = co->frames[co->resume_depth++];
        if (f->fn != fn) rt_error("coroutine resumed into the wrong function");
        f->resumed = true;
        return f;
    }
    rt_frame* f = xcalloc(1, size);
    f->fn = fn;
    f->self = self;
    if (self != NULL) rt_incref(rt_handle_value(pinned, RT_SLOT_FUNCTION, self->idx));
    f->release = release;
    f->may_suspend = co != NULL && co_pending_resumable;
    co_pending_resumable = false;
    if (co != NULL) {
        if (co->depth == co->frames_cap) {
            co->frames_cap = co->frames_cap ? co->frames_cap * 2 : 4;
            co->frames = realloc(co->frames, co->frames_cap * sizeof(rt_frame*));
            if (co->frames == NULL) rt_error("out of memory for coroutine frames");
        }
        co->frames[co->depth++] = f;
    }
    return f;
}

void rt_frame_leave(void* frame) {
    rt_frame* f = frame;
    rt_co* co = co_current;
    if (co != NULL && co->depth > 0 && co->frames[co->depth - 1] == f) co->depth--;
    frame_free(f);
}

// while resuming, a resumable call site continues its callee instead of calling anew
static bool co_resume_callee(rt_value* out, uint8_t nout) {
    rt_co* co = co_current;
    rt_frame* f = co->frames[co->resume_depth];
    co_pending_resumable = true;
    f->fn(f->self, out, nout, NULL, 0);
    return co->suspending;
}

static bool co_suspended(void) {
    return co_current != NULL && co_current->suspending;
}

bool rt_rcall(rt_value* out, uint8_t nout, rt_value f, const rt_value* args, uint16_t nargs) {
    if (co_current != NULL && co_current->resuming) return co_resume_callee(out, nout);
    if (!rt_is_fun(f)) {
        // a __call metamethod runs through rt_call, so it can't suspend
        rt_call(out, nout, f, args, nargs);
        return false;
    }
    rt_closure* c = rt_closure_get(f);
    co_pending_resumable = true;
    c->fn(c, out, nout, args, nargs);
    return co_suspended();
}

bool rt_rmethod_call(rt_value* out, uint8_t nout, rt_value name, const rt_value* args, uint16_t nargs) {
    if (co_current != NULL && co_current->resuming) return co_resume_callee(out, nout);
    rt_value method = RT_NIL_V;
    rt_index(&method, args[0], name);
    if (method.tag == RT_NIL) {
        rt_raise("attempt to call method '%.*s' (a nil value)", rt_str_len(name), rt_str_data(name));
    }
    held_values held = {.values = &method, .n = 1};
    rt_unwind_push(&unwind_head, &held.base, held_values_release);
    bool suspended = rt_rcall(out, nout, method, args, nargs);
    rt_unwind_pop(&unwind_head, &held.base);
    rt_release(&method);
    return suspended;
}

bool rt_rcall_static(rt_fn fn, rt_closure* self, rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    if (co_current != NULL && co_current->resuming) return co_resume_callee(out, nout);
    co_pending_resumable = true;
    fn(self, out, nout, args, nargs);
    return co_suspended();
}

struct rt_tail {
    // what the call goes through: a function value it references, or, for a static call, nil
    rt_value held;
    // NULL for a value that isn't a function, called through its __call by rt_call, which can't suspend
    rt_fn fn;
    rt_closure* self;
    uint16_t nargs;
    rt_value args[];
};

static rt_tail* tail_hold(rt_value held, rt_fn fn, rt_closure* self, const rt_value* args, uint16_t nargs) {
    rt_tail* tail = xmalloc(sizeof(rt_tail) + nargs * sizeof(rt_value));
    tail->held = held;
    rt_incref(held);
    tail->fn = fn;
    tail->self = self;
    tail->nargs = nargs;
    for (uint16_t i = 0; i < nargs; i++) {
        tail->args[i] = args[i];
        rt_incref(args[i]);
    }
    return tail;
}

rt_tail* rt_tail_value(rt_value f, const rt_value* args, uint16_t nargs) {
    if (!rt_is_fun(f)) return tail_hold(f, NULL, NULL, args, nargs);
    rt_closure* c = rt_closure_get(f);
    return tail_hold(f, c->fn, c, args, nargs);
}

rt_tail* rt_tail_method(rt_value name, const rt_value* args, uint16_t nargs) {
    rt_value method = RT_NIL_V;
    rt_index(&method, args[0], name);
    if (method.tag == RT_NIL) {
        rt_raise("attempt to call method '%.*s' (a nil value)", rt_str_len(name), rt_str_data(name));
    }
    rt_tail* tail = rt_tail_value(method, args, nargs);
    rt_release(&method);
    return tail;
}

rt_tail* rt_tail_static(rt_fn fn, rt_closure* self, const rt_value* args, uint16_t nargs) {
    rt_value held = self != NULL ? rt_handle_value(pinned, RT_SLOT_FUNCTION, self->idx) : RT_NIL_V;
    return tail_hold(held, fn, self, args, nargs);
}

typedef struct {
    rt_unwind base;
    rt_tail* tail;
} held_tail;

static void held_tail_release(rt_unwind* unwind) {
    rt_tail* tail = ((held_tail*)unwind)->tail;
    for (uint16_t i = 0; i < tail->nargs; i++) rt_release(&tail->args[i]);
    rt_release(&tail->held);
    free(tail);
}

void rt_tail_call(rt_value* out, uint8_t nout, void* frame, rt_tail* tail) {
    rt_frame* f = frame;
    // the callee is entered as the caller was, so it may suspend where the caller could have
    bool may_suspend = f->may_suspend;
    f->release(f);
    rt_frame_leave(f);
    held_tail held = {.tail = tail};
    rt_unwind_push(&unwind_head, &held.base, held_tail_release);
    if (tail->fn == NULL) {
        rt_call(out, nout, tail->held, tail->args, tail->nargs);
    } else {
        co_pending_resumable = may_suspend;
        tail->fn(tail->self, out, nout, tail->args, tail->nargs);
    }
    rt_unwind_pop(&unwind_head, &held.base);
    held_tail_release(&held.base);
}

RT_COLD bool rt_yield_point(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_co* co = co_current;
    if (co == NULL) rt_error("attempt to yield from outside a coroutine");
    if (co->resuming) {
        // back at the yield the coroutine suspended at: it returns what coresume passed
        co->resuming = false;
        rt_return(out, nout, co->transfer, co->ntransfer);
        co_set_transfer(co, NULL, 0);
        return false;
    }
    if (!co->frames[co->depth - 1]->may_suspend) {
        rt_error("attempt to yield across a call that can't be resumed (a builtin or a function that can't yield)");
    }
    for (uint16_t i = 0; i + 1 < co->depth; i++) {
        if (!co->frames[i + 1]->may_suspend) rt_error("attempt to yield across a call that can't be resumed");
    }
    co_set_transfer(co, args, nargs);
    co->suspending = true;
    return true;
}

RT_COLD void rt_bi_cocreate(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_value body = rt_arg(args, nargs, 0);
    if (!rt_is_fun(body)) rt_raise("bad argument #1 to 'cocreate' (function expected, got %s)", rt_typename(body));
    rt_co* co = xcalloc(1, sizeof(rt_co));
    co->body = body;
    rt_incref(body);
    co->refs = 1;
    co->status = CO_SUSPENDED;
    rt_value v = {.tag = RT_THREAD, .idx = arena_alloc(&coroutines, co)};
    rt_return(out, nout, &v, 1);
    rt_decref(v);
}

static void held_array_release(rt_unwind* unwind) {
    held_values* held = (held_values*)unwind;
    rt_values_drop(held->values, held->n);
}

// starts the coroutine, or goes back into it where it suspended, until it suspends again or its body returns
static void co_run(rt_co* co) {
    if (co->started) {
        co->resuming = true;
        co->resume_depth = 0;
        co_resume_callee(NULL, RT_MULTRET);
        return;
    }
    co->started = true;
    // the first resume passes its values as the body's arguments
    held_values arguments = {.values = co->transfer, .n = co->ntransfer};
    co->transfer = NULL;
    co->ntransfer = 0;
    rt_unwind_push(&unwind_head, &arguments.base, held_array_release);
    co_pending_resumable = true;
    rt_closure* c = rt_closure_get(co->body);
    c->fn(c, NULL, RT_MULTRET, arguments.values, arguments.n);
    rt_unwind_pop(&unwind_head, &arguments.base);
    held_array_release(&arguments.base);
}

// How many of a resume's values coresume gives: pico-8's coresume hands them back through a table, unpacked to the
// border Lua 5.2's # finds in a table built of them, which drops trailing nils and can drop more before them.
static uint16_t resumed_border(const rt_value* values, uint16_t count) {
    if (values[count - 1].tag != RT_NIL) return count;
    uint16_t i = 0, j = count;
    while (j - i > 1) {
        uint16_t m = (i + j) / 2;
        if (values[m - 1].tag == RT_NIL) j = m;
        else i = m;
    }
    return i;
}

// what coresume gives back once the coroutine suspended or its body returned
static void co_returned(rt_co* co, rt_value* out, uint8_t nout) {
    rt_value results[RT_EXPAND_INLINE + 1];
    uint16_t count;
    rt_value* values;
    if (co->suspending) {
        co->suspending = false;
        co->status = CO_SUSPENDED;
        // yield's values; the results of the body's last call are released unused
        rt_value* unused = rt_expand_results(results, 0, &count);
        rt_expand_end(unused, results, 0, count);
        values = rt_scratch(results, RT_EXPAND_INLINE + 1, (uint32_t)co->ntransfer + 1);
        for (uint16_t i = 0; i < co->ntransfer; i++) values[i + 1] = co->transfer[i];
        count = co->ntransfer + 1;
        values[0] = RT_TRUE_V;
        rt_return(out, nout, values, resumed_border(values, count));
        rt_scratch_free(values, results);
        co_set_transfer(co, NULL, 0);
        return;
    }
    co->status = CO_DEAD;
    values = rt_expand_results(results, 1, &count);
    values[0] = RT_TRUE_V;
    rt_return(out, nout, values, resumed_border(values, count));
    rt_expand_end(values, results, 1, count);
}

// Whether co_run came back without an error ending the coroutine. The C library's setjmp, whose longjmp knows to
// spill the ESP32's register windows, in a function of its own, as one that calls setjmp keeps nothing in registers
// across it, which in coresume would slow every resume.
RT_COLD static __attribute__((noinline)) bool co_run_caught(rt_co* co, co_catch* catching) {
    if (setjmp(catching->at) != 0) return false;
    co_run(co);
    return true;
}

RT_COLD static void co_return_failure(rt_value* out, uint8_t nout, rt_value owned_message) {
    rt_value failed[2] = {RT_FALSE_V, owned_message};
    rt_return(out, nout, failed, 2);
    rt_decref(owned_message);
}

RT_COLD void rt_bi_coresume(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_value cov = rt_arg(args, nargs, 0);
    if (cov.tag != RT_THREAD) rt_raise("bad argument #1 to 'coresume' (coroutine expected, got %s)", rt_typename(cov));
    rt_co* co = coroutines.items[cov.idx];
    if (co->status != CO_SUSPENDED) {
        const char* msg = co->status == CO_DEAD ? "cannot resume dead coroutine" : "cannot resume non-suspended coroutine";
        co_return_failure(out, nout, rt_str_new((const uint8_t*)msg, strlen(msg)));
        return;
    }
    // the coroutine stays alive while it runs, whatever its body does with the last other reference
    rt_incref(cov);
    rt_co* outer = co_current;
    if (outer != NULL) outer->status = CO_NORMAL;
    co_current = co;
    co->status = CO_RUNNING;
    co_set_transfer(co, nargs > 1 ? args + 1 : NULL, nargs > 1 ? nargs - 1 : 0);
    // fields set one by one, as an initializer would clear the jmp_buf too
    co_catch catching;
    catching.chain = unwind_head;
    catching.arena = *frame_arena;
    co->catching = &catching;
    if (co_run_caught(co, &catching)) {
        if (unwind_head != catching.chain) rt_error("a frame left its coroutine without letting go of its unwind record");
        co_returned(co, out, nout);
    } else {
        co->status = CO_DEAD;
        co_set_transfer(co, NULL, 0);
        rt_value message = co->error;
        co->error = RT_NIL_V;
        co_return_failure(out, nout, message);
    }
    co->catching = NULL;
    co_current = outer;
    if (outer != NULL) outer->status = CO_RUNNING;
    rt_decref(cov);
}

RT_COLD void rt_bi_costatus(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_value cov = rt_arg(args, nargs, 0);
    if (cov.tag != RT_THREAD) rt_raise("bad argument #1 to 'costatus' (coroutine expected, got %s)", rt_typename(cov));
    _Static_assert(NAME_SUSPENDED + CO_RUNNING == NAME_RUNNING && NAME_SUSPENDED + CO_NORMAL == NAME_NORMAL
                   && NAME_SUSPENDED + CO_DEAD == NAME_DEAD, "a coroutine's status picks its name");
    rt_value s = name_value(NAME_SUSPENDED + ((rt_co*)coroutines.items[cov.idx])->status);
    rt_return(out, nout, &s, 1);
}

RT_COLD void rt_bi_yield(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    // compiled yields are suspension points; reaching the builtin means yield was called as a value
    rt_error("attempt to yield across a call that can't be resumed (yield called indirectly)");
}

// ======================================================================
// operators
// ======================================================================


// Calls a metamethod's handler. Compiled code may pass borrowed values, and user code in the handler could free
// them, or the handler itself by dropping its metatable, mid-call; they're held until it returns.
typedef struct {
    rt_unwind base;
    rt_value handler;
    const rt_value* args;
    uint16_t nargs;
} held_call;

static void held_call_release(rt_unwind* unwind) {
    held_call* held = (held_call*)unwind;
    for (uint16_t i = 0; i < held->nargs; i++) rt_decref(held->args[i]);
    rt_decref(held->handler);
}

static void call_mm(rt_value* out, uint8_t nout, rt_value handler, const rt_value* args, uint16_t nargs) {
    rt_incref(handler);
    for (uint16_t i = 0; i < nargs; i++) rt_incref(args[i]);
    held_call held = {.handler = handler, .args = args, .nargs = nargs};
    rt_unwind_push(&unwind_head, &held.base, held_call_release);
    rt_call(out, nout, handler, args, nargs);
    rt_unwind_pop(&unwind_head, &held.base);
    held_call_release(&held.base);
}

static void call_binary_mm(rt_value* out, rt_value handler, rt_value a, rt_value b) {
    rt_value args[2] = {a, b};
    call_mm(out, 1, handler, args, 2);
}

// results of function __index handlers read through rt_get have no other owner; they live here until
// overwritten, long enough for the immediate use a borrowed read is for
#define BORROW_RING 32
static rt_value borrow_ring[BORROW_RING];
static uint8_t borrow_next;

// numbers, and strings that spell one: lua coerces those wherever it wants a number
static bool coerce_number(rt_value v, fix32_t* n) {
    if (v.tag == RT_NUM) {
        *n = v.num;
        return true;
    }
    return rt_is_str(v) && rt_parse_number(rt_str_data(v), rt_str_len(v), n);
}

// pico-8 indexes strings by position, rounded down and counted from the end when negative, a string spelling a
// number included; since 0.2.5d a position past either end gives nil rather than sub's "", which carts walking a
// string until s[i] is nil rely on, and any other key gives nil
static void string_index(rt_value* out, rt_value s, rt_value key) {
    fix32_t position;
    if (!coerce_number(key, &position)) {
        rt_store(out, RT_NIL_V);
        return;
    }
    int32_t len = rt_str_len(s);
    int32_t i = position.i;
    int32_t at = i > 0 ? i - 1 : len + i;
    if (at < 0 || at >= len) {
        rt_store(out, RT_NIL_V);
        return;
    }
    rt_move(out, rt_str_char(rt_str_data(s)[at]));
}

rt_value rt_get(rt_value obj, rt_value key) {
    for (uint8_t depth = 0; depth < 100; depth++) {
        if (rt_is_str(obj)) {
            rt_value* slot = &borrow_ring[borrow_next];
            borrow_next = (borrow_next + 1) % BORROW_RING;
            string_index(slot, obj, key);
            return *slot;
        }
        if (!rt_is_table(obj)) rt_raise("attempt to index a %s value", rt_typename(obj));
        rt_value raw = rawget_borrowed(tab(obj), key);
        if (raw.tag != RT_NIL) return raw;
        rt_value handler = metamethod(obj, NAME_INDEX);
        if (handler.tag == RT_NIL) return RT_NIL_V;
        if (rt_is_fun(handler)) {
            rt_value* slot = &borrow_ring[borrow_next];
            borrow_next = (borrow_next + 1) % BORROW_RING;
            call_binary_mm(slot, handler, obj, key);
            return *slot;
        }
        obj = handler;
    }
    rt_raise("loop in gettable");
}

// What t holds of key, where a row says its layout keeps it, in its hash part for a layout the row knows lacks it,
// and through its layout's index for a layout the row doesn't know, such as one past those the compiler expected
static __attribute__((noinline)) rt_value row_rawget_elsewhere(rt_table* t, uint32_t place, rt_value key) {
    if (place == 0) {
        uint16_t field = shape_find(table_layout(t), key);
        if (field != UINT16_MAX) return slot_load(table_values(t), place_of(table_layout(t), field));
    }
    rt_entry* e = hash_find(t, key);
    return e ? e->value : RT_NIL_V;
}
// the slot the row names, inline as every level of a walk reads two
static inline __attribute__((always_inline)) rt_value row_rawget(rt_table* t, const uint32_t* row, uint16_t n,
                                                                 rt_value key) {
    uint32_t place = t->layout < n ? row[t->layout] : 0;
    if (!RT_PLACE_PRESENT(place)) return row_rawget_elsewhere(t, place, key);
    rt_slot_kind kind = RT_PLACE_KIND(place);
    uint16_t offset = RT_PLACE_OFFSET(place);
    // a row gives a boxed slot's offset in bytes, a layout's places its index
    return slot_load(table_values(t), (slot_place){kind, RT_PLACE_BIT(place),
                                                   kind == RT_SLOT_BOXED ? offset / sizeof(rt_value) : offset});
}

// t[key] for a t whose __index is handler, other than a table, apart from the walk so that it keeps no frame
static __attribute__((noinline)) rt_value index_handler(rt_value handler, rt_value t, rt_value key) {
    if (rt_is_fun(handler)) {
        rt_value* slot = &borrow_ring[borrow_next];
        borrow_next = (borrow_next + 1) % BORROW_RING;
        call_binary_mm(slot, handler, t, key);
        return *slot;
    }
    // a string's own indexing, or the error for indexing anything else
    return rt_get(handler, key);
}

// rt_get's walk up the __index tables from a table that lacks the key, reading each metatable's __index and each
// __index table's key where the rows say their layouts keep them
rt_value rt_inherit(rt_value t, const rt_inherit_rows* rows) {
    rt_value index = name_value(NAME_INDEX);
    rt_value key = RT_CONST_STR(rows->key);
    for (uint8_t depth = 0; depth < 100; depth++) {
        uint16_t meta = tab(t)->meta;
        if (meta == 0) return RT_NIL_V;
        rt_value handler = row_rawget(tables.items[meta - 1], rows->index_row, rows->index_n, index);
        if (handler.tag == RT_NIL) return RT_NIL_V;
        if (rt_type_of(handler) != RT_TYPE_TAB) return index_handler(handler, t, key);
        rt_value found = row_rawget(tab(handler), rows->key_row, rows->key_n, key);
        if (found.tag != RT_NIL) return found;
        t = handler;
    }
    rt_raise("loop in gettable");
}

// the array element a number key names, nil if there's none there
static rt_value present_element(const rt_table* t, int32_t key) {
    const rt_table_parts* parts = &t->parts;
    uint16_t i;
    if (!rt_element_index(parts, key, &i)) return RT_NIL_V;
    return element_load(t, i);
}

// out of rt_get_num, which then keeps no value across a call on its paths for boxed and number arrays
static __attribute__((noinline)) rt_value element_or_get(rt_value obj, int32_t key, uint16_t i) {
    const rt_table* t = tab(obj);
    rt_value element = element_load(t, i);
    return element.tag != RT_NIL ? element : rt_get(obj, RT_NUM_BITS(key));
}

rt_value rt_get_num(rt_value obj, int32_t key) {
    if (rt_is_table(obj)) {
        const rt_table* t = tab(obj);
        const rt_table_parts* parts = &t->parts;
        uint16_t i;
        // a present element is found before any metatable would be asked; the reads the compiler couldn't type are
        // mostly of boxed or number arrays, so those two are read here and only the other kinds call out
        if (rt_element_index(parts, key, &i)) {
            if (t->elements == RT_SLOT_NUMBER) return RT_NUM_BITS(((const int32_t*)parts->arr)[i]);
            if (t->elements != RT_SLOT_BOXED) return element_or_get(obj, key, i);
            rt_value element = ((const rt_value*)parts->arr)[i];
            if (element.tag != RT_NIL) return element;
        }
    }
    return rt_get(obj, RT_NUM_BITS(key));
}

// Whether a read of elements as `kind` reads a table's array part, as lbw/slots.py joins the kinds of the tables a
// read can reach: one kept as that kind; one of handles of its type, for a kind that tests each handle's tag; and an
// empty one, which every read misses, as the array part of a site nothing ever stores an element into is. The
// first is the one a walk meets at every step, so it is tested where the walk is and the others out of line.
static bool reads_as_another(const rt_table* t, rt_slot_kind kind) {
    if (t->parts.arr_len == 0) return true;
    return rt_kind_repr(kind) == RT_REPR_HANDLE && rt_kind_holds(kind) == RT_HOLDS_TAG_SAYS
           && rt_kind_repr(t->elements) == RT_REPR_HANDLE && rt_kind_type(t->elements) == rt_kind_type(kind);
}

static inline __attribute__((always_inline)) bool reads_as(const rt_table* t, rt_slot_kind kind) {
    return t->elements == kind || reads_as_another(t, kind);
}

RT_COLD rt_table* rt_checked_elements(rt_value t, rt_slot_kind kind, rt_slot_counting counting) {
    if (!rt_is_table(t)) rt_index_fail(t);
    rt_table* table = tab(t);
    if (!reads_as(table, kind)) rt_error("element access to an array of another kind");
    if (counting == RT_COUNTING_NEVER && elements_counting(table) != RT_COUNTING_NEVER && table->parts.arr_len) {
        rt_error("an element read as never counting from an array that may hold what counts");
    }
    return table;
}

RT_COLD rt_table* rt_checked_element(rt_value t, int32_t key, rt_slot_kind kind, rt_slot_counting counting) {
    rt_table* table = rt_checked_elements(t, kind, counting);
    uint16_t i;
    if (!rt_element_index(&table->parts, key, &i) || element_load(table, i).tag == RT_NIL) {
        rt_error("no element at a key the compiler proved has one");
    }
    return table;
}

// the table an access the compiler typed writes, checked: a wrong proof would write the elements as another kind
static rt_table* typed_table(rt_value obj, rt_slot_kind elements) {
    rt_table* t = tab(obj);
    if (t->elements != elements) rt_error("element access to an array of another kind");
    return t;
}

RT_COLD void rt_check_elements(rt_value t, rt_slot_kind kind) {
    if (rt_is_table(t)) (void)typed_table(t, kind);
}

// the table a typed read walks, checked as rt_checked_elements checks it
static inline __attribute__((always_inline)) rt_table* read_table(rt_value obj, rt_slot_kind kind,
                                                                  rt_slot_counting counting) {
    rt_table* t = tab(obj);
    if (!reads_as(t, kind)) rt_error("element access to an array of another kind");
    if (counting == RT_COUNTING_NEVER && !(t->flags & RT_TABLE_UNCOUNTED_ELEMENTS) && t->parts.arr_len) {
        rt_error("an element read as never counting from an array that may hold what counts");
    }
    return t;
}

// A write of a value of an array's kind, not nil, one past the array part's last element, as rt_rawset appends it,
// when the array has room for it; false, with nothing done, when it must grow first, which rt_rawset does. A key one
// past the array can't be in the hash part, but those after it there continue the sequence once it is written.
static inline __attribute__((always_inline)) bool append_element(rt_table* t, rt_slot_kind kind, rt_value value,
                                                                 value_hand hand) {
    const rt_table_parts* read = &t->parts;
    // past Lua's array part the key is a node of Lua's, which rt_rawset counts
    if (read->arr_len >= read->arr_cap || read->arr_len >= t->lua_array) return false;
    rt_table_parts* parts = &t->parts;
    uint16_t i = parts->arr_len++;
    switch (rt_kind_repr(kind)) {
        case RT_REPR_BOXED:
            if (hand == VALUE_LENT) rt_incref(value);
            ((rt_value*)parts->arr)[i] = value;
            break;
        case RT_REPR_WORD:
            ((int32_t*)parts->arr)[i] = value.num.bits;
            break;
        case RT_REPR_BYTE:
            ((uint8_t*)parts->arr)[i] = rt_shape_truth(value);
            break;
        case RT_REPR_HANDLE:
            ((uint16_t*)parts->arr)[i] = value_handle(value, kind, elements_counting(t));
            if (hand == VALUE_LENT) rt_incref(value);
            break;
    }
    if (hash_cap(t)) array_absorb_from_hash(t);
    return true;
}

// t[key] = value appends when key is one past the array part and no metatable could take the write instead
static inline bool appends_at(const rt_table* t, int32_t key) {
    return t->meta == 0 && key > 0 && (key & 0xFFFF) == 0 && ((uint32_t)key >> 16) == t->parts.arr_len + 1u;
}

void rt_set_element_boxed(rt_value obj, int32_t key, rt_value value) {
    if (rt_is_table(obj) && value.tag != RT_NIL) {
        rt_table* t = tab(obj);
        rt_table_parts* parts = &t->parts;
        uint16_t i;
        if (rt_element_index(parts, key, &i) && ((rt_value*)parts->arr)[i].tag != RT_NIL) {
            rt_value old = ((rt_value*)parts->arr)[i];
            rt_incref(value);
            ((rt_value*)parts->arr)[i] = value;
            rt_decref(old);
            return;
        }
        if (appends_at(t, key) && append_element(t, RT_SLOT_BOXED, value, VALUE_LENT)) return;
    }
    rt_setindex(obj, RT_NUM_BITS(key), value);
}

void rt_set_element_number(rt_value obj, int32_t key, int32_t bits) {
    if (rt_is_table(obj)) {
        rt_table* t = tab(obj);
        rt_table_parts* parts = &t->parts;
        uint16_t i;
        // a number array holds no nil, so every element within it is present
        if (rt_element_index(parts, key, &i)) {
            ((int32_t*)parts->arr)[i] = bits;
            return;
        }
        if (appends_at(t, key) && append_element(t, RT_SLOT_NUMBER, RT_NUM_BITS(bits), VALUE_LENT)) return;
    }
    rt_setindex(obj, RT_NUM_BITS(key), RT_NUM_BITS(bits));
}

void rt_set_element_handle(rt_value obj, int32_t key, rt_slot_kind kind, rt_value value) {
    if (rt_is_table(obj) && value.tag != RT_NIL) {
        rt_table* t = tab(obj);
        rt_table_parts* parts = &t->parts;
        uint16_t i;
        if (rt_element_index(parts, key, &i) && ((uint16_t*)parts->arr)[i]) {
            uint16_t* slot = &((uint16_t*)parts->arr)[i];
            rt_value old = handle_value(kind, *slot - 1u);
            *slot = value_handle(value, kind, elements_counting(t));
            rt_incref(value);
            rt_decref(old);
            return;
        }
        if (appends_at(t, key) && append_element(t, kind, value, VALUE_LENT)) return;
    }
    rt_setindex(obj, RT_NUM_BITS(key), value);
}

void rt_set_element_truth(rt_value obj, int32_t key, rt_value value) {
    if (rt_is_table(obj) && value.tag != RT_NIL) {
        rt_table* t = tab(obj);
        rt_table_parts* parts = &t->parts;
        uint16_t i;
        if (rt_element_index(parts, key, &i) && ((uint8_t*)parts->arr)[i]) {
            ((uint8_t*)parts->arr)[i] = rt_shape_truth(value);
            return;
        }
        if (appends_at(t, key) && append_element(t, RT_SLOT_TRUTH, value, VALUE_LENT)) return;
    }
    rt_setindex(obj, RT_NUM_BITS(key), value);
}

// add(t, v) writes at #t + 1, the end of the array part in a table without holes; one that keeps Lua's sizes finds
// its border as # does, and position 32768 is rt_rawseti_past_keys', after which the table keeps them
static inline __attribute__((always_inline)) bool add_element(rt_table* t, rt_slot_kind kind, rt_value value,
                                                              value_hand hand) {
    return !lua_kept(t) && t->parts.arr_len < 32767 && append_element(t, kind, value, hand);
}

// add(t, nil) adds nothing, but for the key it writes, which takes a node in Lua as any write does
static void add_nil(rt_value t) {
    if (lua_kept(tab(t))) (void)rt_std_add(t, RT_NIL_V);
}

// add(t, v) is raw in pico-8, so no __newindex takes it. A nil v adds nothing, as nothing is at that key to clear, and
// anything but a table is quietly ignored, as rt_std_add does; growing the array is left to it.
void rt_append_boxed(rt_value t, rt_value value) {
    if (!rt_is_table(t)) return;
    if (value.tag == RT_NIL) {
        add_nil(t);
        return;
    }
    if (!add_element(typed_table(t, RT_SLOT_BOXED), RT_SLOT_BOXED, value, VALUE_LENT)) (void)rt_std_add(t, value);
}

void rt_append_boxed_owned(rt_value t, rt_value owned) {
    if (!rt_is_table(t)) {
        rt_decref(owned);
        return;
    }
    if (owned.tag == RT_NIL) {
        add_nil(t);
        return;
    }
    if (add_element(typed_table(t, RT_SLOT_BOXED), RT_SLOT_BOXED, owned, VALUE_GIVEN)) return;
    (void)rt_std_add(t, owned);
    rt_decref(owned);
}

void rt_append_number(rt_value t, int32_t bits) {
    if (!rt_is_table(t)) return;
    if (!add_element(typed_table(t, RT_SLOT_NUMBER), RT_SLOT_NUMBER, RT_NUM_BITS(bits), VALUE_LENT)) (void)rt_std_add(t, RT_NUM_BITS(bits));
}

void rt_append_handle(rt_value t, rt_slot_kind kind, rt_value value) {
    if (!rt_is_table(t)) return;
    if (value.tag == RT_NIL) {
        add_nil(t);
        return;
    }
    if (!add_element(typed_table(t, kind), kind, value, VALUE_LENT)) (void)rt_std_add(t, value);
}

void rt_append_handle_owned(rt_value t, rt_slot_kind kind, rt_value owned) {
    if (!rt_is_table(t)) {
        rt_decref(owned);
        return;
    }
    if (owned.tag == RT_NIL) {
        add_nil(t);
        return;
    }
    if (add_element(typed_table(t, kind), kind, owned, VALUE_GIVEN)) return;
    (void)rt_std_add(t, owned);
    rt_decref(owned);
}

void rt_append_truth(rt_value t, rt_value value) {
    if (!rt_is_table(t)) return;
    if (value.tag == RT_NIL) {
        add_nil(t);
        return;
    }
    if (!add_element(typed_table(t, RT_SLOT_TRUTH), RT_SLOT_TRUTH, value, VALUE_LENT)) (void)rt_std_add(t, value);
}

// t[i] for an all() step over an array of a kind every caller passes as a constant, so only its case is compiled
static inline __attribute__((always_inline)) rt_value all_element(rt_table* table, int16_t i, rt_slot_kind kind,
                                                                   rt_slot_counting counting) {
    const rt_table_parts* parts = &table->parts;
    if (i < 1 || i > parts->arr_len) return rawget_borrowed(table, RT_INT(i));
    switch (kind) {
        case RT_SLOT_BOXED:
            return ((const rt_value*)parts->arr)[i - 1];
        case RT_SLOT_NUMBER:
            return RT_NUM_BITS(((const int32_t*)parts->arr)[i - 1]);
        case RT_SLOT_TRUTH: {
            uint8_t truth = ((const uint8_t*)parts->arr)[i - 1];
            return truth ? (rt_value){.tag = RT_BOOL, .b = truth - 1u} : RT_NIL_V;
        }
        case RT_SLOT_STRING:
        case RT_SLOT_TABLE:
        case RT_SLOT_COUNTED_TABLE:
        case RT_SLOT_FUNCTION: {
            uint16_t handle = ((const uint16_t*)parts->arr)[i - 1];
            return handle ? rt_kept_handle_value(pinned, kind, counting, handle - 1u) : RT_NIL_V;
        }
        case RT_SLOT_MAYBE_NUMBER:
            break;
    }
    rt_error("an array part kept as slot kind %u", (unsigned)kind);
}

// rt_all_next_borrowed and rt_all_next, reading elements as all_element does
static inline __attribute__((always_inline)) rt_value all_next_borrowed_of(rt_value t, int32_t* cursor, rt_slot_kind kind,
                                                                            rt_slot_counting counting) {
    if (t.tag == RT_NIL) return RT_NIL_V;
    rt_table* table = read_table(t, kind, counting);
    int16_t i = (int16_t)*cursor;
    rt_value next = all_element(table, i, kind, counting);
    if (next.tag == RT_NIL) {
        int16_t len = (int16_t)table_length(t, table);
        while (next.tag == RT_NIL && i <= len) {
            i++;
            next = all_element(table, i, kind, counting);
        }
    }
    *cursor = i + 1;
    return next;
}

static inline __attribute__((always_inline)) rt_value all_next_of(rt_value t, int32_t* cursor, rt_value* last, rt_slot_kind kind,
                                                                   rt_slot_counting counting) {
    if (t.tag == RT_NIL) return RT_NIL_V;
    int16_t i = (int16_t)*cursor;
    rt_table* table = read_table(t, kind, counting);
    rt_value cur = all_element(table, i, kind, counting);
    if (key_eq(cur, *last)) {
        i++;
    } else {
        // __eq's call holds both while it runs, so an error in it leaves nothing held here
        if (rt_eq(cur, *last)) i++;
    }
    // __eq can run anything, the table's kind changing included
    table = read_table(t, kind, counting);
    rt_value next = all_element(table, i, kind, counting);
    if (next.tag == RT_NIL) {
        int16_t len = (int16_t)table_length(t, table);
        while (next.tag == RT_NIL && i <= len) {
            i++;
            next = all_element(table, i, kind, counting);
        }
    }
    rt_incref(next);
    rt_move(last, next);
    *cursor = i;
    return next;
}

rt_value rt_all_next_borrowed_boxed(rt_value t, int32_t* cursor) {
    return all_next_borrowed_of(t, cursor, RT_SLOT_BOXED, RT_COUNTING_MAYBE);
}

rt_value rt_all_next_borrowed_number(rt_value t, int32_t* cursor) {
    return all_next_borrowed_of(t, cursor, RT_SLOT_NUMBER, RT_COUNTING_MAYBE);
}

rt_value rt_all_next_borrowed_truth(rt_value t, int32_t* cursor) {
    return all_next_borrowed_of(t, cursor, RT_SLOT_TRUTH, RT_COUNTING_MAYBE);
}

// one step for each kind and counting, so each one's facts fold
#define BORROWED_STEP(kind, counting) \
    (counting == RT_COUNTING_NEVER ? all_next_borrowed_of(t, cursor, kind, RT_COUNTING_NEVER) \
                                   : all_next_borrowed_of(t, cursor, kind, RT_COUNTING_MAYBE))
#define STEP(kind, counting) \
    (counting == RT_COUNTING_NEVER ? all_next_of(t, cursor, last, kind, RT_COUNTING_NEVER) \
                                   : all_next_of(t, cursor, last, kind, RT_COUNTING_MAYBE))

rt_value rt_all_next_borrowed_handle(rt_value t, int32_t* cursor, rt_slot_kind kind, rt_slot_counting counting) {
    switch (kind) {
        case RT_SLOT_STRING: return BORROWED_STEP(RT_SLOT_STRING, counting);
        case RT_SLOT_TABLE: return BORROWED_STEP(RT_SLOT_TABLE, counting);
        // an array of tables that may be pinned keeps them as RT_SLOT_TABLE
        case RT_SLOT_COUNTED_TABLE: return all_next_borrowed_of(t, cursor, RT_SLOT_COUNTED_TABLE, RT_COUNTING_MAYBE);
        case RT_SLOT_FUNCTION: return BORROWED_STEP(RT_SLOT_FUNCTION, counting);
        case RT_SLOT_BOXED:
        case RT_SLOT_MAYBE_NUMBER:
        case RT_SLOT_NUMBER:
        case RT_SLOT_TRUTH:
            break;
    }
    rt_error("not a handle kind: %u", (unsigned)kind);
}

rt_value rt_all_next_boxed(rt_value t, int32_t* cursor, rt_value* last) {
    return all_next_of(t, cursor, last, RT_SLOT_BOXED, RT_COUNTING_MAYBE);
}

rt_value rt_all_next_number(rt_value t, int32_t* cursor, rt_value* last) {
    return all_next_of(t, cursor, last, RT_SLOT_NUMBER, RT_COUNTING_MAYBE);
}

rt_value rt_all_next_truth(rt_value t, int32_t* cursor, rt_value* last) {
    return all_next_of(t, cursor, last, RT_SLOT_TRUTH, RT_COUNTING_MAYBE);
}

rt_value rt_all_next_handle(rt_value t, int32_t* cursor, rt_value* last, rt_slot_kind kind,
                            rt_slot_counting counting) {
    // as handle_value tests it
    if (kind == RT_SLOT_COUNTED_TABLE) return all_next_of(t, cursor, last, RT_SLOT_COUNTED_TABLE, RT_COUNTING_MAYBE);
    switch (kind) {
        case RT_SLOT_STRING: return STEP(RT_SLOT_STRING, counting);
        case RT_SLOT_TABLE: return STEP(RT_SLOT_TABLE, counting);
        case RT_SLOT_COUNTED_TABLE: return all_next_of(t, cursor, last, RT_SLOT_COUNTED_TABLE, RT_COUNTING_MAYBE);
        case RT_SLOT_FUNCTION: return STEP(RT_SLOT_FUNCTION, counting);
        case RT_SLOT_BOXED:
        case RT_SLOT_MAYBE_NUMBER:
        case RT_SLOT_NUMBER:
        case RT_SLOT_TRUTH:
            break;
    }
    rt_error("not a handle kind: %u", (unsigned)kind);
}
#undef BORROWED_STEP
#undef STEP

static inline __attribute__((always_inline)) void handles_from(const rt_table* t, rt_slot_kind kind,
                                                               int16_t first, int16_t last, rt_value* out) {
    for (int32_t i = first; i <= last; i++) out[i - first] = handle_element(t, kind, i - 1);
}

bool rt_array_values(rt_value tv, int16_t first, int16_t last, rt_value* out) {
    const rt_table* t = tab(tv);
    const rt_table_parts* parts = &t->parts;
    if (first < 1 || last > parts->arr_len) return false;
    // the kind is the table's, so one loop per kind rather than a kind test per element
    switch ((rt_slot_kind)t->elements) {
        case RT_SLOT_BOXED:
            memcpy(out, &((const rt_value*)parts->arr)[first - 1], (last - first + 1) * sizeof(rt_value));
            break;
        case RT_SLOT_NUMBER:
            for (int32_t i = first; i <= last; i++) out[i - first] = RT_NUM_BITS(((const int32_t*)parts->arr)[i - 1]);
            break;
        case RT_SLOT_STRING: handles_from(t, RT_SLOT_STRING, first, last, out); break;
        case RT_SLOT_TABLE: handles_from(t, RT_SLOT_TABLE, first, last, out); break;
        case RT_SLOT_COUNTED_TABLE: handles_from(t, RT_SLOT_COUNTED_TABLE, first, last, out); break;
        case RT_SLOT_FUNCTION: handles_from(t, RT_SLOT_FUNCTION, first, last, out); break;
        case RT_SLOT_TRUTH:
            for (int32_t i = first; i <= last; i++) out[i - first] = element_load(t, i - 1);
            break;
        case RT_SLOT_MAYBE_NUMBER: rt_error("an array part kept as slot kind %u", (unsigned)t->elements);
    }
    return true;
}

void rt_array_remove(rt_value tv, uint16_t at) {
    rt_table* t = tab(tv);
    rt_table_parts* parts = &t->parts;
    uint16_t len = table_length(tv, t);
    if (at < 1 || at > len) rt_error("removal outside 1..#t");
    // pico-8 moves t[at + 1..#t] down one and sets t[#t] to nil, which past the array part's end, or Lua's, is key by
    // key
    if (len != parts->arr_len || len > t->lua_array) {
        for (uint16_t i = at; i < len; i++) rt_rawset(tv, RT_INT(i), rawget_borrowed(t, RT_INT(i + 1)));
        rt_rawset(tv, RT_INT(len), RT_NIL_V);
        return;
    }
    rt_decref(element_load(t, at - 1));
    size_t size = element_size(t->elements);
    uint8_t* arr = parts->arr;
    memmove(arr + (at - 1) * size, arr + at * size, (parts->arr_len - at) * size);
    // the last element moved down, so dropping it needs no release; nils it uncovers at the end go too
    parts->arr_len--;
    while (parts->arr_len > 0 && element_load(t, parts->arr_len - 1).tag == RT_NIL) parts->arr_len--;
}

void rt_set_num(rt_value obj, int32_t key, rt_value value) {
    // a nil shrinks the array when it lands at its end, which the full write does
    if (rt_is_table(obj) && value.tag != RT_NIL) {
        rt_table* t = tab(obj);
        // a present element never asks __newindex
        if (present_element(t, key).tag != RT_NIL) {
            element_store(t, ((uint32_t)key >> 16) - 1, value);
            return;
        }
    }
    rt_setindex(obj, RT_NUM_BITS(key), value);
}

void rt_index(rt_value* out, rt_value obj, rt_value key) {
    // bounded, so a metatable cycle errors instead of hanging
    for (uint8_t depth = 0; depth < 100; depth++) {
        if (rt_is_table(obj)) {
            rt_value raw = rawget_borrowed(tab(obj), key);
            if (raw.tag != RT_NIL) {
                rt_store(out, raw);
                return;
            }
            rt_value handler = metamethod(obj, NAME_INDEX);
            if (handler.tag == RT_NIL) {
                rt_store(out, RT_NIL_V);
                return;
            }
            if (rt_is_fun(handler)) {
                call_binary_mm(out, handler, obj, key);
                return;
            }
            obj = handler;
            continue;
        }
        if (rt_is_str(obj)) {
            string_index(out, obj, key);
            return;
        }
        rt_raise("attempt to index a %s value", rt_typename(obj));
    }
    rt_raise("loop in gettable");
}

RT_COLD _Noreturn void rt_index_fail(rt_value t) {
    rt_raise("attempt to index a %s value", rt_typename(t));
}

// a checking build's compiled access verifies the compiler's proof here: a wrong one would read another table's memory
RT_COLD rt_value* rt_checked_values(rt_value obj, const rt_layout* layout) {
    if (!rt_is_table(obj)) rt_error("field access to a %s value", rt_typename(obj));
    const rt_layout* found = table_layout(tab(obj));
    if (found == NULL || found->id != layout->id) rt_error("field access to a table of another shape");
    return table_values(tab(obj));
}

RT_COLD rt_value rt_checked_meta(rt_value obj) {
    if (!rt_is_table(obj)) rt_error("metatable of a %s value", rt_typename(obj));
    uint16_t meta = tab(obj)->meta;
    if (meta == 0) rt_error("a table the compiler proved has a metatable has none");
    return rt_handle_value(pinned, RT_SLOT_TABLE, meta - 1u);
}

RT_COLD uint32_t rt_checked_place(rt_value obj, const uint32_t* row, uint16_t n) {
    if (!rt_is_table(obj)) rt_error("field access to a %s value", rt_typename(obj));
    const rt_layout* found = table_layout(tab(obj));
    uint16_t i = found != NULL ? found->id : 0u;
    if (i >= n || row[i] == 0) rt_error("field access to a table of a shape the compiler didn't expect");
    return row[i];
}

static slot_place place_from(uint32_t place) {
    rt_slot_kind kind = RT_PLACE_KIND(place);
    uint16_t offset = RT_PLACE_OFFSET(place);
    return kind == RT_SLOT_BOXED ? (slot_place){kind, 0, offset / sizeof(rt_value)} : (slot_place){kind, RT_PLACE_BIT(place), offset};
}

// t[key] = value through __newindex, which takes its own references of what it keeps
static void put_asking(rt_value obj, uint16_t key, rt_value value, value_hand hand) {
    rt_setindex(obj, RT_CONST_STR(key), value);
    if (hand == VALUE_GIVEN) rt_decref(value);
}

static inline __attribute__((always_inline)) void put(rt_value obj, uint32_t place, uint16_t key, rt_value value,
                                                      value_hand hand) {
    if (!rt_is_table(obj)) rt_index_fail(obj);
    if (!RT_PLACE_PRESENT(place)) {
        put_asking(obj, key, value, hand);
        return;
    }
    rt_table* t = tab(obj);
    rt_value* values = table_values(t);
    slot_place at = place_from(place);
    // an absent key asks __newindex like any other write; without a metatable there is none to ask
    if (t->meta && slot_load(values, at).tag == RT_NIL) {
        put_asking(obj, key, value, hand);
        return;
    }
    slot_store(t, values, at, value, hand);
}

void rt_put(rt_value obj, uint32_t place, uint16_t key, rt_value value) {
    put(obj, place, key, value, VALUE_LENT);
}

void rt_put_owned(rt_value obj, uint32_t place, uint16_t key, rt_value owned) {
    put(obj, place, key, owned, VALUE_GIVEN);
}


void rt_setindex(rt_value obj, rt_value key, rt_value value) {
    // bounded, so a metatable cycle errors instead of overflowing the stack
    for (uint8_t depth = 0; depth < 100; depth++) {
        if (!rt_is_table(obj)) rt_raise("attempt to index a %s value", rt_typename(obj));
        rt_value handler = metamethod(obj, NAME_NEWINDEX);
        if (handler.tag == RT_NIL || rawget_borrowed(tab(obj), key).tag != RT_NIL) {
            rt_rawset(obj, key, value);
            return;
        }
        if (rt_is_fun(handler)) {
            rt_value args[3] = {obj, key, value};
            call_mm(NULL, 0, handler, args, 3);
            return;
        }
        obj = handler;
    }
    rt_raise("loop in settable");
}

RT_COLD _Noreturn void rt_arith_fail(uint32_t tag) {
    rt_raise("attempt to perform arithmetic on a %s value", rt_typename((rt_value){.tag = tag}));
}

fix32_t rt_tonumber_arith_slow(rt_value v) {
    fix32_t n;
    if (coerce_number(v, &n)) return n;
    rt_raise("attempt to perform arithmetic on a %s value", rt_typename(v));
}

fix32_t rt_for_number_slow(rt_value v, const char* what) {
    fix32_t n;
    if (coerce_number(v, &n)) return n;
    rt_raise("'for' %s must be a number", what);
}

static fix32_t number_arith(char op, fix32_t a, fix32_t b) {
    switch (op) {
        case '+': return fix32_add(a, b);
        case '-': return fix32_sub(a, b);
        case '*': return fix32_mul(a, b);
        case '/': return fix32_div(a, b);
        case '\\': return fix32_fdiv(a, b);
        case '%': return fix32_mod(a, b);
        case '^': return fix32_pow(a, b);
    }
    rt_error("unknown arithmetic operator '%c'", op);
}

void rt_arith(rt_value* out, char op, rt_value a, rt_value b) {
    if (a.tag == RT_NUM && b.tag == RT_NUM) {
        rt_move(out, RT_NUM_V(number_arith(op, a.num, b.num)));
        return;
    }
    fix32_t x, y;
    if (coerce_number(a, &x) && coerce_number(b, &y)) {
        rt_arith(out, op, RT_NUM_V(x), RT_NUM_V(y));
        return;
    }
    runtime_name name;
    switch (op) {
        case '+': name = NAME_ADD; break;
        case '-': name = NAME_SUB; break;
        case '*': name = NAME_MUL; break;
        case '/': name = NAME_DIV; break;
        case '\\': name = NAME_IDIV; break;
        case '%': name = NAME_MOD; break;
        case '^': name = NAME_POW; break;
        default: rt_error("unknown arithmetic operator '%c'", op);
    }
    rt_value handler = metamethod(a, name);
    if (handler.tag == RT_NIL) handler = metamethod(b, name);
    if (handler.tag == RT_NIL) {
        rt_tonumber_arith(coerce_number(a, &x) ? b : a);
    }
    call_binary_mm(out, handler, a, b);
}

int32_t rt_npow(int32_t a, int32_t b) {
    return fix32_pow(fix32_from_bits(a), fix32_from_bits(b)).bits;
}

void rt_unm_slow(rt_value* out, rt_value a) {
    fix32_t x;
    if (coerce_number(a, &x)) {
        rt_move(out, RT_NUM_V(fix32_invert_sign(x)));
        return;
    }
    rt_value handler = metamethod(a, NAME_UNM);
    if (handler.tag == RT_NIL) rt_tonumber_arith(a);
    call_binary_mm(out, handler, a, a);
}

void rt_len(rt_value* out, rt_value a) {
    if (rt_is_str(a)) {
        rt_move(out, RT_INT(rt_str_len(a)));
        return;
    }
    if (rt_is_table(a)) {
        rt_value handler = metamethod(a, NAME_LEN);
        if (handler.tag != RT_NIL) {
            call_binary_mm(out, handler, a, RT_NIL_V);
            return;
        }
        rt_move(out, RT_INT(rt_rawlen(a)));
        return;
    }
    rt_raise("attempt to get length of a %s value", rt_typename(a));
}

bool rt_iteration_mm(rt_value* out, uint8_t nout, rt_value t, rt_iteration kind) {
    rt_value handler = kind == RT_ITERATE_PAIRS ? metamethod(t, NAME_PAIRS) : metamethod(t, NAME_IPAIRS);
    if (handler.tag == RT_NIL) return false;
    rt_value results[3] = {RT_NIL_V, RT_NIL_V, RT_NIL_V};
    call_mm(results, 3, handler, &t, 1);
    rt_return(out, nout, results, 3);
    for (uint8_t i = 0; i < 3; i++) rt_release(&results[i]);
    return true;
}

void rt_bitop(rt_value* out, char op, rt_value a, rt_value b) {
    fix32_t x = rt_tonumber_arith(a), y = rt_tonumber_arith(b);
    fix32_t r;
    switch (op) {
        case '&': r = fix32_band(x, y); break;
        case '|': r = fix32_bor(x, y); break;
        case '^': r = fix32_bxor(x, y); break;
        case '<': r = fix32_shl(x, y); break;
        case '>': r = fix32_shr(x, y); break;
        case 'l': r = fix32_lshr(x, y); break;
        case 'L': r = fix32_rotl(x, y); break;
        case 'R': r = fix32_rotr(x, y); break;
        default: rt_error("unknown bitwise operator '%c'", op);
    }
    rt_move(out, RT_NUM_V(r));
}

void rt_bnot(rt_value* out, rt_value a) {
    rt_move(out, RT_NUM_V(fix32_bnot(rt_tonumber_arith(a))));
}

static uint8_t* builder_bytes(rt_builder* b) {
    return b->heap ? b->heap : b->place;
}

static void builder_reserve(rt_builder* b, uint32_t extra) {
    uint32_t need = b->len + extra;
    if (need > 0xFFFF) rt_error("string too long");
    uint32_t cap = b->heap ? b->cap : sizeof b->place;
    if (need <= cap) return;
    while (cap < need) cap *= 2;
    uint8_t* grown = b->heap ? realloc(b->heap, cap) : malloc(cap);
    if (grown == NULL) rt_error("out of memory building a string");
    if (!b->heap) memcpy(grown, b->place, b->len);
    b->heap = grown;
    b->cap = cap;
}

static void builder_put(rt_builder* b, const uint8_t* data, uint32_t n) {
    builder_reserve(b, n);
    if (n) memcpy(builder_bytes(b) + b->len, data, n);
    b->len += n;
}

// appends the string form of a string or number, or returns false for other types
static bool builder_put_value(rt_builder* b, rt_value v) {
    if (rt_is_str(v)) {
        builder_put(b, rt_str_data(v), rt_str_len(v));
        return true;
    }
    if (v.tag == RT_NUM) {
        char numbuf[MAX_STR_LEN_FIX32 + 1];
        print_fix32(v.num, numbuf);
        builder_put(b, (const uint8_t*)numbuf, strlen(numbuf));
        return true;
    }
    return false;
}

// an append changes the string the local holds, so the one it held goes, after its bytes were copied
static void builder_unshare(rt_builder* b) {
    if (b->stale) {
        b->len = 0;
        b->stale = false;
        builder_put(b, rt_str_data(b->str), rt_str_len(b->str));
    }
}

void rt_builder_set(rt_builder* b, rt_value s) {
    if (!rt_is_str(s)) rt_error("a string local was given a %s", rt_typename(s));
    rt_store(&b->str, s);
    b->stale = true;
}

void rt_builder_append(rt_builder* b, rt_value part) {
    builder_unshare(b);
    if (!builder_put_value(b, part)) rt_error("a string local was appended a %s", rt_typename(part));
    rt_release(&b->str);
}

void rt_builder_byte(rt_builder* b, uint8_t c) {
    builder_unshare(b);
    builder_put(b, &c, 1);
    rt_release(&b->str);
}

rt_value rt_builder_string(rt_builder* b) {
    if (b->str.tag == RT_NIL) b->str = rt_str_new(builder_bytes(b), b->len);
    return b->str;
}

void rt_builder_clear(rt_builder* b) {
    rt_release(&b->str);
    b->len = 0;
    b->stale = false;
}

// a coroutine frame's release can come after its exit already freed it
void rt_builder_free(rt_builder* b) {
    rt_builder_clear(b);
    free(b->heap);
    b->heap = NULL;
}

void rt_concat(rt_value* out, const rt_value* parts, uint8_t n) {
    // one buffer for the whole chain, so no intermediate strings are created
    static rt_builder joined;
    joined.len = 0;
    for (uint8_t i = 0; i < n; i++) {
        if (builder_put_value(&joined, parts[i])) continue;
        // a non-string operand: fall back to pairwise __concat from the left
        rt_value acc = RT_NIL_V;
        if (i == 1) {
            // a single part before it is passed as it is, a number included, as lua passes an operand to __concat
            rt_store(&acc, parts[0]);
        } else if (joined.len > 0 || i > 0) {
            rt_move(&acc, rt_str_new(builder_bytes(&joined), joined.len));
        } else {
            rt_store(&acc, parts[0]);
            i = 1;
            if (i >= n) break;
        }
        held_values held = {.values = &acc, .n = 1};
        rt_unwind_push(&unwind_head, &held.base, held_values_release);
        for (; i < n; i++) {
            if (!rt_is_table(acc) && !rt_is_table(parts[i]) && !rt_is_fun(acc)) {
                // lua names the left operand unless that one is text
                rt_value named = rt_is_str(acc) || acc.tag == RT_NUM ? parts[i] : acc;
                if (!rt_is_str(named) && named.tag != RT_NUM) rt_raise("attempt to concatenate a %s value", rt_typename(named));
                rt_value pair[2] = {acc, parts[i]};
                rt_value joined = RT_NIL_V;
                rt_concat(&joined, pair, 2);
                rt_move(&acc, joined);
                continue;
            }
            rt_value handler = metamethod(acc, NAME_CONCAT);
            if (handler.tag == RT_NIL) handler = metamethod(parts[i], NAME_CONCAT);
            if (handler.tag == RT_NIL) {
                rt_raise("attempt to concatenate a %s value", rt_typename(rt_is_table(acc) ? acc : parts[i]));
            }
            rt_value result = RT_NIL_V;
            call_binary_mm(&result, handler, acc, parts[i]);
            rt_move(&acc, result);
        }
        rt_unwind_pop(&unwind_head, &held.base);
        rt_move(out, acc);
        return;
    }
    rt_move(out, rt_str_new(builder_bytes(&joined), joined.len));
}

// parts that aren't all strings, or too long for rt_tonum_joined's buffer
static rt_value tonum_joined_built(const rt_value* parts, uint8_t n) {
    rt_builder joined = {0};
    for (uint8_t i = 0; i < n; i++) {
        if (builder_put_value(&joined, parts[i])) continue;
        // a part that is neither a string nor a number: the join raises the error, or calls __concat
        free(joined.heap);
        rt_value s = RT_NIL_V;
        rt_concat(&s, parts, n);
        rt_value number = rt_std_tonum(s);
        rt_release(&s);
        return number;
    }
    fix32_t number;
    bool read = rt_parse_number(builder_bytes(&joined), joined.len, &number);
    free(joined.heap);
    return read ? RT_NUM_V(number) : RT_NIL_V;
}

rt_value rt_tonum_joined(const rt_value* parts, uint8_t n) {
    // the parts side by side on the stack, which is all reading the number needs, with no string made, interned
    // or freed; what carts join to read a number is a prefix and a character or a few
    uint8_t bytes[32];
    uint16_t len = 0;
    for (uint8_t i = 0; i < n; i++) {
        if (!rt_is_str(parts[i])) return tonum_joined_built(parts, n);
        const rt_str* part = &strs[parts[i].idx];
        if (len + part->len > sizeof bytes) return tonum_joined_built(parts, n);
        memcpy(bytes + len, part->data, part->len);
        len += part->len;
    }
    fix32_t number;
    return rt_parse_number(bytes, len, &number) ? RT_NUM_V(number) : RT_NIL_V;
}

bool rt_eq(rt_value a, rt_value b) {
    if (key_eq(a, b)) return true;
    if (!rt_is_table(a) || !rt_is_table(b)) return false;
    rt_value handler = metamethod(a, NAME_EQ);
    if (handler.tag == RT_NIL) handler = metamethod(b, NAME_EQ);
    if (handler.tag == RT_NIL) return false;
    rt_value result = RT_NIL_V;
    call_binary_mm(&result, handler, a, b);
    bool eq = rt_truthy(result);
    rt_release(&result);
    return eq;
}

static int str_compare(rt_value a, rt_value b) {
    uint16_t la = rt_str_len(a), lb = rt_str_len(b);
    int c = memcmp(rt_str_data(a), rt_str_data(b), la < lb ? la : lb);
    if (c != 0) return c;
    return (int)la - (int)lb;
}

static bool compare_mm(rt_value a, rt_value b, runtime_name name) {
    rt_value handler = metamethod(a, name);
    if (handler.tag == RT_NIL) handler = metamethod(b, name);
    if (handler.tag == RT_NIL) rt_raise("attempt to compare %s with %s", rt_typename(a), rt_typename(b));
    rt_value result = RT_NIL_V;
    call_binary_mm(&result, handler, a, b);
    bool r = rt_truthy(result);
    rt_release(&result);
    return r;
}

bool rt_lt(rt_value a, rt_value b) {
    if (a.tag == RT_NUM && b.tag == RT_NUM) return a.num.bits < b.num.bits;
    if (rt_is_str(a) && rt_is_str(b)) return str_compare(a, b) < 0;
    return compare_mm(a, b, NAME_LT);
}

bool rt_le(rt_value a, rt_value b) {
    if (a.tag == RT_NUM && b.tag == RT_NUM) return a.num.bits <= b.num.bits;
    if (rt_is_str(a) && rt_is_str(b)) return str_compare(a, b) <= 0;
    return compare_mm(a, b, NAME_LE);
}

void rt_tostring(rt_value* out, rt_value v) {
    char buf[32];
    switch (rt_type_of(v)) {
        case RT_TYPE_STR:
            rt_store(out, v);
            return;
        case RT_TYPE_NUM:
            print_fix32(v.num, buf);
            break;
        case RT_TYPE_NIL:
            rt_move(out, name_value(NAME_NIL));
            return;
        case RT_TYPE_BOOL:
            rt_move(out, name_value(v.b ? NAME_TRUE : NAME_FALSE));
            return;
        case RT_TYPE_TAB:
            rt_address_shown();
            snprintf(buf, sizeof(buf), "table: 0x%08x", v.tag & RT_LOCAL ? (unsigned)(uintptr_t)v.local : (unsigned)v.idx);
            break;
        case RT_TYPE_FUN:
            rt_address_shown();
            snprintf(buf, sizeof(buf), "function: 0x%08x", (unsigned)v.idx);
            break;
        case RT_TYPE_THREAD:
            rt_address_shown();
            snprintf(buf, sizeof(buf), "thread: 0x%08x", (unsigned)v.idx);
            break;
    }
    rt_move(out, rt_str_new((const uint8_t*)buf, strlen(buf)));
}

void rt_peek_op(rt_value* out, uint8_t size, rt_value addr) {
    uint16_t a = (uint16_t)rt_tonumber_arith(addr).i;
    uint32_t v = 0;
    for (uint8_t i = 0; i < size; i++) v |= (uint32_t)rt_peek(a + i) << (8 * i);
    if (size == 4) {
        rt_move(out, RT_NUM_BITS(v));
        return;
    }
    rt_move(out, RT_INT(v));
}

// ======================================================================
// argument helpers
// ======================================================================

// a console function's number argument, as pico-8 reads it: a number, or text spelling one, is that number, and
// anything else is 0 (forlorn passes pal the text of a name it hasn't set yet every frame, holly chasm pokes the
// false of an `and` that failed). Arithmetic stays strict.
int16_t rt_int_value(rt_value v) {
    return rt_num_slow(v, __ZERO).i;
}

// likewise, but nil, or no argument at all, is the default
int16_t rt_opt_int_value(rt_value v, int16_t dflt) {
    return v.tag == RT_NIL ? dflt : rt_num_slow(v, __ZERO).i;
}

int16_t rt_arg_int_slow(const rt_value* args, uint16_t nargs, uint16_t i) {
    return rt_int_value(rt_arg(args, nargs, i));
}

int16_t rt_arg_opt_int_slow(const rt_value* args, uint16_t nargs, uint16_t i, int16_t dflt) {
    return rt_opt_int_value(rt_arg(args, nargs, i), dflt);
}

fix32_t rt_num_slow(rt_value v, fix32_t dflt) {
    if (v.tag == RT_NIL) return dflt;
    fix32_t n;
    return coerce_number(v, &n) ? n : __ZERO;
}

bool rt_arg_opt_bool(const rt_value* args, uint16_t nargs, uint16_t i, bool dflt) {
    rt_value v = rt_arg(args, nargs, i);
    if (v.tag == RT_NIL) return dflt;
    return rt_truthy(v);
}

// ======================================================================
// debugging
// ======================================================================

#ifdef ESP_PLATFORM
#include "esp_memory_utils.h"
// how many of the hot arrays ended up in PSRAM, which hot_realloc only falls back to
RT_COLD uint8_t rt_debug_hot_external(void) {
    const void* hot[] = {table_refs, table_shape, strs, strings_owned, intern, tables.items,
                         closures.items, boxes.items, tables.slots.used, string_slots.used};
    uint8_t external = 0;
    for (size_t i = 0; i < sizeof(hot) / sizeof(hot[0]); i++) external += hot[i] != NULL && esp_ptr_external_ram(hot[i]);
    return external;
}

// how many live tables keep their struct and fields in internal RAM, which malloc gives small blocks while it can
RT_COLD uint16_t rt_debug_tables_internal(void) {
    uint16_t internal = 0;
    for (uint16_t i = 0; i < tables.slots.cap; i++) {
        if (!(tables.slots.used[i / 32] >> (i % 32) & 1) || tables.items[i] == NULL) continue;
        internal += !esp_ptr_external_ram(tables.items[i]);
    }
    return internal;
}

// prints each pool class's free blocks by placement, and the live tables by kind and placement: what decides
// which tables a cart reads from PSRAM
RT_COLD void rt_debug_pool(void) {
    for (uint8_t k = 0; k < POOL_CLASSES; k++) {
        if (pool_count[k] == 0 && pool_taken[k] == 0) continue;
        uint32_t internal = 0;
        for (void* p = pool_free_list[k]; p != NULL; p = *(void**)p) internal += !esp_ptr_external_ram(p);
        printf("pool %u: free %lu (internal %lu, psram %lu), taken this frame %lu\n", (unsigned)pool_class_size(k),
               (unsigned long)pool_count[k], (unsigned long)internal, (unsigned long)(pool_count[k] - internal),
               (unsigned long)pool_taken[k]);
    }
    uint32_t live[2][2] = {{0}};
    for (uint16_t i = 0; i < tables.slots.cap; i++) {
        if (!(tables.slots.used[i / 32] >> (i % 32) & 1) || tables.items[i] == NULL) continue;
        rt_table* t = tables.items[i];
        live[t->layout != 0][esp_ptr_external_ram(t)]++;
    }
    printf("tables: with a layout internal %lu, psram %lu; other internal %lu, psram %lu\n", (unsigned long)live[1][0],
           (unsigned long)live[1][1], (unsigned long)live[0][0], (unsigned long)live[0][1]);
}
#endif

// The live tables' memory as this build lays it out, each block as the pools round it: what a change to the
// representation is measured by. Tables in frame storage live in the arena and are left out.
static void debug_tables(void) {
    uint32_t keyed = 0, plain = 0;
    size_t headers = 0, arrays = 0, hashes = 0;
    for (uint16_t i = 0; i < tables.slots.cap; i++) {
        if (!(tables.slots.used[i / 32] >> (i % 32) & 1)) continue;
        rt_table* t = tables.items[i];
        const rt_layout* layout = table_layout(t);
        const rt_table_parts* parts = &t->parts;
        if (layout) {
            keyed++;
            headers += pool_size(sizeof(rt_table) + layout->bytes);
        } else {
            plain++;
            headers += sizeof(rt_table);
        }
        if (parts->arr_cap) arrays += pool_size(parts->arr_cap * element_size(t->elements));
        if (hash_cap(t)) hashes += pool_size(hash_cap(t) * sizeof(rt_entry));
    }
    size_t handles = (size_t)table_hot_cap * 2 * sizeof(uint16_t);
    printf("tables: %lu with a layout, %lu without; bytes: %lu headers and values, %lu arrays, %lu hash parts, "
           "%lu by handle for %u handles\n", (unsigned long)keyed, (unsigned long)plain, (unsigned long)headers,
           (unsigned long)arrays, (unsigned long)hashes, (unsigned long)handles, (unsigned)table_hot_cap);
}

RT_COLD void rt_debug_heap_use(void) {
    for (uint8_t k = 0; k < POOL_CLASSES; k++) {
        const PoolUse* u = &pool_use[k];
        if (u->reused + u->fresh == 0) continue;
        printf("pool use %u: reused %lu, fresh %lu, freed %lu, live %lu, peak %lu\n", (unsigned)pool_class_size(k),
               (unsigned long)u->reused, (unsigned long)u->fresh, (unsigned long)u->freed, (unsigned long)u->live,
               (unsigned long)u->peak);
    }
    for (uint8_t b = 0; b < POOL_BIG_BUCKETS; b++) {
        const PoolUse* u = &pool_big_use[b];
        if (u->fresh == 0) continue;
        printf("pool use up to %luK: fresh %lu, freed %lu, live %lu, peak %lu\n", (unsigned long)(8u << b),
               (unsigned long)u->fresh, (unsigned long)u->freed, (unsigned long)u->live, (unsigned long)u->peak);
    }
    printf("heap use outside the pools: %lu blocks\n", (unsigned long)heap_direct);
    debug_tables();
}

RT_COLD uint16_t rt_debug_tables_used(void) {
    return tables.slots.live;
}

RT_COLD uint16_t rt_debug_strings_used(void) {
    // the one-byte strings come with the table, whatever the cart does
    return string_slots.live == 0 ? 0 : string_slots.live - RT_CHAR_STRS - names_added;
}

RT_COLD uint32_t rt_debug_objects_used(void) {
    return (uint32_t)rt_debug_tables_used() + rt_debug_strings_used() + rt_debug_closures_used() + boxes.slots.live
           + coroutines.slots.live;
}

RT_COLD uint16_t rt_debug_closures_used(void) {
    uint16_t n = 0;
    for (uint16_t i = 0; i < closures.slots.cap; i++) {
        if (i >= pinned.funs && (closures.slots.used[i / 32] & (1u << (i % 32)))) n++;
    }
    return n;
}

RT_COLD uint16_t rt_debug_max_refcount(void) {
    uint16_t max = 0;
    for (uint16_t i = 0; i < string_slots.cap; i++) {
        if (i >= pinned.strs && (string_slots.used[i / 32] & (1u << (i % 32))) && strs[i].refs > max) max = strs[i].refs;
    }
    for (uint16_t i = pinned.tabs; i < tables.slots.cap; i++) {
        if (!(tables.slots.used[i / 32] & (1u << (i % 32)))) continue;
        if (table_refs[i] > max) max = table_refs[i];
    }
    return max;
}

// the unicode .p8 files write for P8SCII 0x10-0xff, so host output shows glyphs as text; the control codes
// below 0x10 print as themselves. Generated from lbw/p8scii.py, which tests/test_lbw_p8scii.py checks it against.
static const char* const P8SCII_UTF8[0xF0] = {
    "\xe2\x96\xae", "\xe2\x96\xa0", "\xe2\x96\xa1", "\xe2\x81\x99", "\xe2\x81\x98", "\xe2\x80\x96", "\xe2\x97\x80", "\xe2\x96\xb6",
    "\xe3\x80\x8c", "\xe3\x80\x8d", "\xc2\xa5", "\xe2\x80\xa2", "\xe3\x80\x81", "\xe3\x80\x82", "\xe3\x82\x9b", "\xe3\x82\x9c",
    " ", "!", "\x22", "#", "$", "%", "&", "'",
    "(", ")", "*", "+", ",", "-", ".", "/",
    "0", "1", "2", "3", "4", "5", "6", "7",
    "8", "9", ":", ";", "<", "=", ">", "\x3f",
    "@", "A", "B", "C", "D", "E", "F", "G",
    "H", "I", "J", "K", "L", "M", "N", "O",
    "P", "Q", "R", "S", "T", "U", "V", "W",
    "X", "Y", "Z", "[", "\x5c", "]", "^", "_",
    "`", "a", "b", "c", "d", "e", "f", "g",
    "h", "i", "j", "k", "l", "m", "n", "o",
    "p", "q", "r", "s", "t", "u", "v", "w",
    "x", "y", "z", "{", "|", "}", "~", "\xe2\x97\x8b",
    "\xe2\x96\x88", "\xe2\x96\x92", "\xf0\x9f\x90\xb1", "\xe2\xac\x87\xef\xb8\x8f", "\xe2\x96\x91", "\xe2\x9c\xbd", "\xe2\x97\x8f", "\xe2\x99\xa5",
    "\xe2\x98\x89", "\xec\x9b\x83", "\xe2\x8c\x82", "\xe2\xac\x85\xef\xb8\x8f", "\xf0\x9f\x98\x90", "\xe2\x99\xaa", "\xf0\x9f\x85\xbe\xef\xb8\x8f", "\xe2\x97\x86",
    "\xe2\x80\xa6", "\xe2\x9e\xa1\xef\xb8\x8f", "\xe2\x98\x85", "\xe2\xa7\x97", "\xe2\xac\x86\xef\xb8\x8f", "\xcb\x87", "\xe2\x88\xa7", "\xe2\x9d\x8e",
    "\xe2\x96\xa4", "\xe2\x96\xa5", "\xe3\x81\x82", "\xe3\x81\x84", "\xe3\x81\x86", "\xe3\x81\x88", "\xe3\x81\x8a", "\xe3\x81\x8b",
    "\xe3\x81\x8d", "\xe3\x81\x8f", "\xe3\x81\x91", "\xe3\x81\x93", "\xe3\x81\x95", "\xe3\x81\x97", "\xe3\x81\x99", "\xe3\x81\x9b",
    "\xe3\x81\x9d", "\xe3\x81\x9f", "\xe3\x81\xa1", "\xe3\x81\xa4", "\xe3\x81\xa6", "\xe3\x81\xa8", "\xe3\x81\xaa", "\xe3\x81\xab",
    "\xe3\x81\xac", "\xe3\x81\xad", "\xe3\x81\xae", "\xe3\x81\xaf", "\xe3\x81\xb2", "\xe3\x81\xb5", "\xe3\x81\xb8", "\xe3\x81\xbb",
    "\xe3\x81\xbe", "\xe3\x81\xbf", "\xe3\x82\x80", "\xe3\x82\x81", "\xe3\x82\x82", "\xe3\x82\x84", "\xe3\x82\x86", "\xe3\x82\x88",
    "\xe3\x82\x89", "\xe3\x82\x8a", "\xe3\x82\x8b", "\xe3\x82\x8c", "\xe3\x82\x8d", "\xe3\x82\x8f", "\xe3\x82\x92", "\xe3\x82\x93",
    "\xe3\x81\xa3", "\xe3\x82\x83", "\xe3\x82\x85", "\xe3\x82\x87", "\xe3\x82\xa2", "\xe3\x82\xa4", "\xe3\x82\xa6", "\xe3\x82\xa8",
    "\xe3\x82\xaa", "\xe3\x82\xab", "\xe3\x82\xad", "\xe3\x82\xaf", "\xe3\x82\xb1", "\xe3\x82\xb3", "\xe3\x82\xb5", "\xe3\x82\xb7",
    "\xe3\x82\xb9", "\xe3\x82\xbb", "\xe3\x82\xbd", "\xe3\x82\xbf", "\xe3\x83\x81", "\xe3\x83\x84", "\xe3\x83\x86", "\xe3\x83\x88",
    "\xe3\x83\x8a", "\xe3\x83\x8b", "\xe3\x83\x8c", "\xe3\x83\x8d", "\xe3\x83\x8e", "\xe3\x83\x8f", "\xe3\x83\x92", "\xe3\x83\x95",
    "\xe3\x83\x98", "\xe3\x83\x9b", "\xe3\x83\x9e", "\xe3\x83\x9f", "\xe3\x83\xa0", "\xe3\x83\xa1", "\xe3\x83\xa2", "\xe3\x83\xa4",
    "\xe3\x83\xa6", "\xe3\x83\xa8", "\xe3\x83\xa9", "\xe3\x83\xaa", "\xe3\x83\xab", "\xe3\x83\xac", "\xe3\x83\xad", "\xe3\x83\xaf",
    "\xe3\x83\xb2", "\xe3\x83\xb3", "\xe3\x83\x83", "\xe3\x83\xa3", "\xe3\x83\xa5", "\xe3\x83\xa7", "\xe2\x97\x9c", "\xe2\x97\x9d",
};

static void print_p8scii(const uint8_t* s, uint16_t len) {
    for (uint16_t i = 0; i < len; i++) {
        if (s[i] < 0x10) {
            putchar(s[i]);
            continue;
        }
        fputs(P8SCII_UTF8[s[i] - 0x10], stdout);
    }
}

void rt_tostr_text(rt_value v, char* buf) {
    switch (rt_type_of(v)) {
        case RT_TYPE_NUM: print_fix32(v.num, buf); return;
        case RT_TYPE_NIL: strcpy(buf, "[nil]"); return;
        case RT_TYPE_BOOL: strcpy(buf, v.b ? "true" : "false"); return;
        case RT_TYPE_TAB: strcpy(buf, "[table]"); return;
        case RT_TYPE_FUN: strcpy(buf, "[function]"); return;
        case RT_TYPE_THREAD: strcpy(buf, "[thread]"); return;
        case RT_TYPE_STR: break;
    }
    rt_error("no tostr text for a %s value", rt_typename(v));
}

RT_COLD void rt_print_value(rt_value v) {
    if (rt_is_str(v)) {
        print_p8scii(rt_str_data(v), rt_str_len(v));
        putchar('\n');
        return;
    }
    char buf[32];
    rt_tostr_text(v, buf);
    printf("%s\n", buf);
}

// ======================================================================
// reset
// ======================================================================

// A cart reset has no surviving handles, so its high-water capacity need not occupy internal RAM.
RT_COLD static void arena_clear(arena* a, void (*release)(void* item)) {
    for (uint16_t i = 0; i < a->slots.cap; i++) {
        if (a->slots.used[i / 32] & (1u << (i % 32))) release(a->items[i]);
    }
    free(a->items);
    a->items = NULL;
    slots_reset(&a->slots);
}

static void release_table(void* item) {
    rt_table* t = item;
    // a pinned table's handle is kept from the start, and its constructor may not have run
    if (t == NULL) return;
    const rt_table_parts* parts = &t->parts;
    // straight to the heap: the pools are emptied too
    free(parts->arr);
    free(parts->hash);
    if (table_owns_block(t)) free(t);
}

static void release_coroutine(void* item) {
    rt_co* co = item;
    for (uint16_t i = 0; i < co->depth; i++) free(co->frames[i]);
    free(co->frames);
    free(co->transfer);
    free(co);
}

RT_COLD void rt_reset(void) {
    // the buffers of the tables in frame storage that an error left live, which no handle reaches
    for (uint16_t i = 0; i < grown_count; i++) {
        rt_table* t = &grown_tables[i]->header;
        if (!(t->flags & RT_TABLE_STORAGE_ARRAY)) free(t->parts.arr);
        free(t->parts.hash);
    }
    arena_reset();

    // Unloading a cart releases its peak metadata as well as its live objects.
    arena_clear(&tables, release_table);
    arena_clear(&closures, free);
    arena_clear(&coroutines, release_coroutine);
    arena_clear(&boxes, free);
    for (uint16_t i = 0; i < string_slots.cap; i++) {
        if (strings_owned[i / 32] & (1u << (i % 32))) pool_release((void*)strs[i].data, strs[i].len ? strs[i].len : 1);
    }
    free(strs);
    free(strings_owned);
    strs = NULL;
    strings_owned = NULL;
    slots_reset(&string_slots);
    free(intern);
    intern = NULL;
    intern_cap = intern_filled = 0;
    free(table_refs);
    free(table_shape);
    free(table_counts);
    table_refs = table_shape = NULL;
    table_counts = NULL;
    table_hot_cap = 0;
    cart_view = NULL;
    env_table = RT_NIL_V;
    cart_layouts = NULL;
    cart_layout_count = 0;
    for (uint16_t i = 0; i < table_chunk_count; i++) free(table_chunks[i]);
    free(table_chunks);
    table_chunks = NULL;
    table_chunk_count = 0;
    pinned = (rt_pinned){0};
    for (uint8_t k = 0; k < POOL_CLASSES; k++) {
        while (pool_free_list[k] != NULL) {
            void* p = pool_free_list[k];
            POOL_UNPOISON(p, pool_class_size(k));
            pool_free_list[k] = *(void**)p;
            free(p);
        }
        pool_count[k] = pool_taken[k] = pool_keep[k] = 0;
    }
    memset(pool_use, 0, sizeof(pool_use));
    memset(pool_big_use, 0, sizeof(pool_big_use));
    heap_direct = 0;
    // what these held pointed into the objects just freed
    rt_mret_n = 0;
    memset(borrow_ring, 0, sizeof(borrow_ring));
    borrow_next = 0;
    co_current = NULL;
    co_pending_resumable = false;
    unwind_head = NULL;
}
