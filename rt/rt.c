#include "rt.h"
#include "builtins.h"

#include <stdarg.h>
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

static void slots_grow(handle_slots* slots) {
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
    slots->used[word] |= 1u << (idx % 32);
    if (slots->used[word] == UINT32_MAX) {
        slots->available[word / 32] &= ~(1u << (word % 32));
        if (slots->available[word / 32] == 0) slots->nonfull &= ~(1u << (word / 32));
    }
    slots->live++;
    return idx;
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

static uint16_t arena_alloc(arena* a, void* item) {
    uint16_t cap = a->slots.cap;
    uint16_t idx = slots_take(&a->slots, HANDLES_FRESH);
    if (cap != a->slots.cap) {
        a->items = hot_realloc(a->items, a->slots.cap * sizeof(void*));
        if (!a->items) rt_error("out of memory growing an arena");
        memset(a->items + cap, 0, (a->slots.cap - cap) * sizeof(void*));
    }
    a->items[idx] = item;
    return idx;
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
__attribute__((weak)) _Noreturn void rt_error(const char* fmt, ...) {
    va_list ap;
    va_start(ap, fmt);
    printf("runtime error: ");
    vprintf(fmt, ap);
    printf("\n");
    va_end(ap);
    fflush(stdout);
    abort();
}

// weak: the compiler's runtime gives up on working out a call at compile time that shows an object's address,
// which differs when the cart runs
__attribute__((weak)) void rt_address_shown(void) {
}

const char* rt_typename(rt_value v) {
    switch (v.tag) {
        case RT_NIL: return "nil";
        case RT_BOOL: return "boolean";
        case RT_NUM: return "number";
        case RT_STR: return "string";
        case RT_TAB:
        case RT_LOCAL_TAB: return "table";
        case RT_FUN: return "function";
        case RT_THREAD: return "thread";
    }
    return "?";
}

void rt_check_kind(rt_value v, uint8_t kinds, const char* where) {
    uint8_t kind = 0;
    switch (v.tag) {
        case RT_NIL: kind = RT_KIND_NIL; break;
        case RT_BOOL: kind = v.b ? RT_KIND_TRUE : RT_KIND_FALSE; break;
        case RT_NUM: kind = RT_KIND_NUM; break;
        case RT_STR: kind = RT_KIND_STR; break;
        case RT_TAB:
        case RT_LOCAL_TAB: kind = RT_KIND_TAB; break;
        case RT_FUN: kind = RT_KIND_FUN; break;
        case RT_THREAD: kind = RT_KIND_THREAD; break;
    }
    if (!(kind & kinds)) rt_error("%s: a %s, which the compiler proved it can't be (kinds 0x%02x)", where, rt_typename(v), kinds);
}

void rt_check_empty(rt_value v, const char* where) {
    if (v.tag != RT_NIL) rt_error("%s: a slot holds a %s, which the compiler proved it can't hold anything yet", where, rt_typename(v));
}

// ======================================================================
// strings: interned, so equal contents share one id
// ======================================================================

#define PINNED 0xFFFF

typedef struct {
    const uint8_t* data;
    uint32_t hash;
    uint16_t len;
    uint16_t refs;   // PINNED for constants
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

typedef enum { STRING_OWNED, STRING_PINNED, STRING_BORROWED } string_mode;

static uint16_t str_intern(const uint8_t* data, uint16_t len, string_mode mode) {
    // made with the table, pinned, and kept out of the intern table
    if (len == 1) return data[0];
    uint32_t hash = hash_bytes(data, len);
    uint16_t id = intern_find(data, len, hash);
    if (id != INTERN_EMPTY) {
        if (mode != STRING_OWNED) {
            strs[id].refs = PINNED;
        } else {
            // checked like every other reference: past the limit it would silently become PINNED and never be freed
            rt_incref_obj(RT_STR_V(id));
        }
        return id;
    }
    // keep the table at most 3/4 full, counting tombstones
    if ((intern_filled + 1) * 4 > intern_cap * 3) intern_grow();
    id = str_alloc_slot();
    rt_str* s = &strs[id];
    if (mode == STRING_BORROWED) {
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
    s->refs = mode == STRING_OWNED ? 1 : PINNED;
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
        strs[id] = (rt_str){.data = &char_bytes[c], .hash = hash_bytes(&char_bytes[c], 1), .len = 1, .refs = PINNED};
    }
}

void rt_register_const_strs(const rt_const_str* consts, uint16_t n, uint16_t* ids) {
    for (uint16_t i = 0; i < n; i++) {
        ids[i] = str_intern((const uint8_t*)consts[i].data, consts[i].len, STRING_PINNED);
    }
}

// the one-byte strings and a cart's constants are handles 0..n-1 and all pinned, so whether a string is one needs
// no memory access
static uint16_t cart_strs;

void rt_register_cart_strs(const char* bytes, const uint16_t* offsets, uint16_t n, uint16_t* ids) {
    if (string_slots.live != 0) rt_error("a cart's constants must be the runtime's first strings");
    strings_start();
    for (uint16_t i = 0; i < n; i++) {
        ids[i] = str_intern((const uint8_t*)bytes + offsets[i], offsets[i + 1] - offsets[i], STRING_BORROWED);
    }
    cart_strs = RT_CHAR_STRS + n;
    // the compiler laid out the cart's constructors for these handles
    for (uint16_t i = 0; i < n; i++) {
        if (ids[i] != RT_CHAR_STRS + i) rt_error("cart constant %u got string handle %u", i, ids[i]);
    }
}

rt_value rt_str_new(const uint8_t* data, uint16_t len) {
    if (len == 1) return rt_str_char(data[0]);
    return RT_STR_V(str_intern(data, len, STRING_OWNED));
}

const uint8_t* rt_str_data(rt_value s) {
    return strs[s.idx].data;
}

uint16_t rt_str_len(rt_value s) {
    return strs[s.idx].len;
}

static void str_decref(uint16_t id) {
    rt_str* s = &strs[id];
    if (s->refs == PINNED) return;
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
_Static_assert(sizeof(rt_table_storage) == 40, "local table storage must match the compiler frame budget");
#endif

static size_t element_size(uint8_t elements) {
    switch (elements) {
        case RT_SLOT_BOXED: return sizeof(rt_value);
        case RT_SLOT_NUMBER: return 4;
        case RT_SLOT_TRUTH: return 1;
        default: return 2;
    }
}

static const rt_table_parts* table_read_parts(const rt_table* t) {
    static const rt_table_parts empty;
    if (t->kind == TABLE_DICTIONARY) return &t->dictionary;
    return t->shaped.extra ? t->shaped.extra : &empty;
}

typedef struct rt_local_parts {
    rt_table_parts parts;
    struct rt_local_parts* next;
    struct rt_local_parts** previous;
} rt_local_parts;

static rt_local_parts* local_parts;

static rt_table_parts* table_write_parts(rt_table* t) {
    if (t->kind == TABLE_DICTIONARY) return &t->dictionary;
    if (t->shaped.extra) return t->shaped.extra;
    if (!t->shaped.local || t->shaped.local->table.tag != RT_LOCAL_TAB) {
        t->shaped.extra = pool_alloc(sizeof(rt_table_parts));
        return t->shaped.extra;
    }
    rt_local_parts* extra = pool_alloc(sizeof(rt_local_parts));
    extra->next = local_parts;
    extra->previous = &local_parts;
    if (local_parts) local_parts->previous = &extra->next;
    local_parts = extra;
    t->shaped.extra = &extra->parts;
    return t->shaped.extra;
}

static rt_table_storage* table_storage(rt_table* t) {
    return (rt_table_storage*)((char*)t - offsetof(rt_table_storage, header));
}

// The tables the compiler proved die with a frame are built in the arena: a frame notes where the arena reached
// when it started and rewinds to that when it returns, so they take nothing from the heap or the table handles.
// Its chunks stay once taken for the frames after, so it holds the most any chain of frames used until the cart
// ends; an error ends the cart, which rt_reset rewinds all of.
#define ARENA_CHUNK 4096
typedef struct {
    uint8_t* data;
    uint32_t size;
} arena_chunk;
static arena_chunk* arena_chunks;
static uint16_t arena_chunk_count, arena_chunk_cap;
static uint16_t arena_current;
static uint32_t arena_used;
// the storage taken last, whose `below` lead to the rest
static rt_table_storage* arena_live;

rt_arena_mark rt_arena_now(void) {
    return (rt_arena_mark){.chunk = arena_current, .used = arena_used, .live = arena_live};
}

static rt_value* storage_fields(rt_table_storage* storage) {
    return (rt_value*)(storage + 1);
}

static void table_destroy(rt_table* t);

// what a table in the storage holds goes back once nothing can read the table, which the compiler proved by the
// storage's next table or the frame's end; a build checking that proof wants it already released by then
static void storage_retire(rt_table_storage* storage) {
    if (storage->table.tag == RT_NIL) return;
#ifdef RT_CHECK_LOCAL_LIFETIMES
    rt_error("local table outlived its storage");
#endif
    table_destroy(&storage->header);
}

void rt_arena_rewind(rt_arena_mark mark) {
    while (arena_live != mark.live) {
        rt_table_storage* storage = arena_live;
        arena_live = storage->below;
        storage_retire(storage);
    }
    for (uint16_t i = mark.chunk; i < arena_chunk_count && i <= arena_current; i++) {
        uint32_t from = i == mark.chunk ? mark.used : 0;
        POOL_POISON(arena_chunks[i].data + from, arena_chunks[i].size - from);
    }
    arena_current = mark.chunk;
    arena_used = mark.used;
}

// the chunk after the current one, big enough for a block of size bytes: the chunks past the current one hold
// nothing, so one too small is replaced
static void arena_next(uint32_t size) {
    uint16_t next = arena_chunk_count ? arena_current + 1 : 0;
    if (next == arena_chunk_count) {
        if (arena_chunk_count == arena_chunk_cap) {
            arena_chunk_cap = arena_chunk_cap ? arena_chunk_cap * 2 : 8;
            arena_chunks = realloc(arena_chunks, arena_chunk_cap * sizeof(arena_chunk));
            if (arena_chunks == NULL) rt_error("out of memory for the frame arena");
        }
        arena_chunks[arena_chunk_count++] = (arena_chunk){0};
    }
    arena_chunk* chunk = &arena_chunks[next];
    if (chunk->size < size) {
        free(chunk->data);
        chunk->size = size > ARENA_CHUNK ? size : ARENA_CHUNK;
        chunk->data = xmalloc(chunk->size);
        POOL_POISON(chunk->data, chunk->size);
    }
    arena_current = next;
    arena_used = 0;
}

void* rt_arena_take(uint32_t bytes) {
    uint32_t size = (bytes + 7u) & ~7u;
    if (arena_chunk_count == 0 || arena_used + size > arena_chunks[arena_current].size) arena_next(size);
    uint8_t* p = arena_chunks[arena_current].data + arena_used;
    arena_used += size;
    POOL_UNPOISON(p, size);
    return p;
}

rt_table_storage* rt_arena_storage(uint16_t capacity) {
    rt_table_storage* storage = rt_arena_take(sizeof(rt_table_storage) + capacity * sizeof(rt_value));
    storage->table = RT_NIL_V;
    storage->below = arena_live;
    storage->capacity = capacity;
    storage->refs = 0;
    arena_live = storage;
    return storage;
}

static void arena_reset(void) {
    for (uint16_t i = 0; i < arena_chunk_count; i++) {
        POOL_UNPOISON(arena_chunks[i].data, arena_chunks[i].size);
        free(arena_chunks[i].data);
    }
    free(arena_chunks);
    arena_chunks = NULL;
    arena_chunk_count = arena_chunk_cap = 0;
    arena_current = 0;
    arena_used = 0;
    arena_live = NULL;
}

// The smallest hash part or layout index, as lbw/layout.py's capacity() starts from. hash_home shifts a 32-bit
// product right by one more than the capacity's leading zeros, which for a capacity of one is the whole width.
#define HASH_MIN_CAP 4

// A local table whose elements live in its storage's buffer, about to take a heap buffer: the elements move to the
// heap under a shaped table of no keys, whose parts are tracked like any local shaped table's, so an error unwinding
// the frame still frees them.
static const uint8_t no_keys_index[HASH_MIN_CAP];
static const rt_layout no_keys = {.cap = HASH_MIN_CAP, .index = no_keys_index};

static rt_table_parts* table_heap_parts(rt_table* t) {
    if (!t->storage_array) return table_write_parts(t);
    rt_table_parts old = t->dictionary;
    if (old.hash_cap) rt_error("local table's hash part outside the heap");
    t->storage_array = false;
    t->kind = TABLE_SHAPED;
    t->shaped.layout = &no_keys;
    t->shaped.local = table_storage(t);
    t->shaped.extra = NULL;
    t->shaped.release_slots = 0;
    rt_table_parts* parts = table_write_parts(t);
    size_t size = element_size(t->elements);
    parts->arr = pool_alloc(old.arr_cap * size);
    parts->arr_cap = pool_size(old.arr_cap * size) / size;
    parts->arr_len = old.arr_len;
    memcpy(parts->arr, old.arr, old.arr_len * size);
    return parts;
}

static const rt_layout* table_layout(const rt_table* t) {
    return t->kind == TABLE_SHAPED ? t->shaped.layout : NULL;
}

static rt_value* table_values(rt_table* t) {
    if (t->kind != TABLE_SHAPED) rt_error("fields of a dictionary table");
    return t->shaped.local ? storage_fields(t->shaped.local) : (rt_value*)(t + 1);
}

static rt_table* tab(rt_value t) {
    return t.tag == RT_LOCAL_TAB ? &t.local->header : tables.items[t.idx];
}

// What refcounting and field access touch on every table, by handle and apart from the structs: these arrays
// stay small enough for internal RAM, while the structs and their buffers sit in PSRAM. A shaped table's layout
// and field array are fixed for its lifetime, so cached addressing stays valid until it is freed.
static uint16_t* table_refs;
static uint16_t* table_shape;       // the layout id of a shaped table, 0 for any other
static rt_value** table_fields;     // a shaped table's field values
static uint16_t table_hot_cap;

static void table_hot_grow(void) {
    if (table_hot_cap >= tables.slots.cap) return;
    table_refs = hot_realloc(table_refs, tables.slots.cap * sizeof(uint16_t));
    table_shape = hot_realloc(table_shape, tables.slots.cap * sizeof(uint16_t));
    table_fields = hot_realloc(table_fields, tables.slots.cap * sizeof(rt_value*));
    if (table_refs == NULL || table_shape == NULL || table_fields == NULL) rt_error("out of memory for tables");
    table_hot_cap = tables.slots.cap;
}

// A shaped table that owns its fields is one pool block: its struct, then the values. Other handled tables' structs
// live in chunks that are allocated once and never move or go back to the heap, so making one takes a free
// handle and its slot, with no allocation.
#define TABLE_CHUNK 64
static rt_table** table_chunks;
static uint16_t table_chunk_count;

static rt_table* table_slot(uint16_t idx) {
    uint16_t chunk = idx / TABLE_CHUNK;
    if (chunk >= table_chunk_count) {
        table_chunks = realloc(table_chunks, (chunk + 1) * sizeof(rt_table*));
        if (table_chunks == NULL) rt_error("out of memory for tables");
        while (table_chunk_count <= chunk) table_chunks[table_chunk_count++] = xmalloc(TABLE_CHUNK * sizeof(rt_table));
    }
    return &table_chunks[chunk][idx % TABLE_CHUNK];
}

static bool table_owns_block(const rt_table* t) {
    return t->kind == TABLE_SHAPED && t->shaped.local == NULL;
}

const rt_value* rt_array_span(rt_value t, int16_t first, int16_t last) {
    rt_table* tb = tab(t);
    const rt_table_parts* parts = table_read_parts(tb);
    if (tb->elements != RT_SLOT_BOXED || first < 1 || last > parts->arr_len) return NULL;
    return &((const rt_value*)parts->arr)[first - 1];
}

// Constant strings and static closures are pinned: their counts never change, but finding that out through
// rt_incref/rt_decref costs a call. Tables hold many of them (constant keys, methods copied into every
// object), so building and freeing a table checks for them here first.
static inline bool pinned(rt_value v) {
    if (v.tag == RT_STR) return v.idx < cart_strs || strs[v.idx].refs == PINNED;
    if (v.tag == RT_FUN) return ((rt_closure*)closures.items[v.idx])->refs == PINNED;
    return false;
}

static inline void field_incref(rt_value v) {
    if (v.tag >= RT_COUNTED_FIRST && !pinned(v)) rt_incref_obj(v);
}

static inline void field_decref(rt_value v) {
    if (v.tag >= RT_COUNTED_FIRST && !pinned(v)) rt_decref_obj(v);
}

#define RELEASE_SLOTS 32
static inline void mark_release(uint32_t* slots, uint16_t slot, rt_value key, rt_value value) {
    bool releasable = (key.tag >= RT_COUNTED_FIRST && !pinned(key)) || (value.tag >= RT_COUNTED_FIRST && !pinned(value));
    if (releasable && slot < RELEASE_SLOTS) *slots |= 1u << slot;
}

static rt_value table_new(uint16_t narr, uint16_t nhash, uint16_t inline_bytes, rt_slot_kind elements);

static const rt_tag handle_tags[] = {[RT_SLOT_STRING] = RT_STR, [RT_SLOT_TABLE] = RT_TAB, [RT_SLOT_FUNCTION] = RT_FUN};

// an array part's element as a value, a handle borrowed
static rt_value element_load(uint8_t elements, const rt_table_parts* parts, uint16_t i) {
    // the generic paths serve what the compiler couldn't type, mostly boxed arrays, so those skip the dispatch
    if (__builtin_expect(elements == RT_SLOT_BOXED, 1)) return ((const rt_value*)parts->arr)[i];
    switch (elements) {
        case RT_SLOT_NUMBER:
            return RT_NUM_BITS(((const int32_t*)parts->arr)[i]);
        case RT_SLOT_TRUTH: {
            uint8_t truth = ((const uint8_t*)parts->arr)[i];
            return truth ? (rt_value){.tag = RT_BOOL, .b = truth - 1u} : RT_NIL_V;
        }
        default: {
            uint16_t handle = ((const uint16_t*)parts->arr)[i];
            return handle ? (rt_value){.tag = handle_tags[elements], .idx = handle - 1u} : RT_NIL_V;
        }
    }
}

// writes a borrowed value into an element that holds nothing to release, taking its reference; a value of a kind
// the array doesn't keep means the compiler's proof was wrong
static void element_init(uint8_t elements, rt_table_parts* parts, uint16_t i, rt_value value) {
    if (__builtin_expect(elements == RT_SLOT_BOXED, 1)) {
        field_incref(value);
        ((rt_value*)parts->arr)[i] = value;
        return;
    }
    switch (elements) {
        case RT_SLOT_NUMBER:
            if (value.tag != RT_NUM) rt_error("a %s value in an array kept for numbers", rt_typename(value));
            ((int32_t*)parts->arr)[i] = value.num.bits;
            return;
        case RT_SLOT_TRUTH:
            ((uint8_t*)parts->arr)[i] = rt_shape_truth(value);
            return;
        default:
            ((uint16_t*)parts->arr)[i] = rt_shape_handle(value, handle_tags[elements]);
            field_incref(value);
            return;
    }
}

static void element_store(uint8_t elements, rt_table_parts* parts, uint16_t i, rt_value value) {
    rt_value old = element_load(elements, parts, i);
    element_init(elements, parts, i, value);
    field_decref(old);
}

// a nil written over an element: only the last of a number array can take one, as that shrinks the array
static void element_clear(uint8_t elements, rt_table_parts* parts, uint16_t i) {
    if (elements == RT_SLOT_NUMBER) {
        if (i + 1u != parts->arr_len) rt_error("a nil inside an array kept for numbers");
        return;
    }
    rt_value old = element_load(elements, parts, i);
    if (elements == RT_SLOT_BOXED) {
        ((rt_value*)parts->arr)[i] = RT_NIL_V;
    } else if (elements == RT_SLOT_TRUTH) {
        ((uint8_t*)parts->arr)[i] = 0;
    } else {
        ((uint16_t*)parts->arr)[i] = 0;
    }
    field_decref(old);
}

// after the element at the end was cleared, so # stays a border
static void array_shrink(uint8_t elements, rt_table_parts* parts) {
    parts->arr_len--;
    while (parts->arr_len > 0 && element_load(elements, parts, parts->arr_len - 1).tag == RT_NIL) parts->arr_len--;
}

// A shaped table's references are its boxed slots and then its handles, numbered in that order, so release_slots
// says which of the first 32 hold one whatever their kind.
static rt_value ref_load(const rt_layout* layout, rt_value* values, uint16_t ref) {
    if (ref < layout->boxed) return values[ref];
    uint16_t nth = ref - layout->boxed;
    uint16_t handle = RT_SLOT(values, uint16_t, layout->handles + nth * 2u);
    if (!handle) return RT_NIL_V;
    rt_tag tag = nth < layout->strings ? RT_STR : nth < layout->strings + layout->tables ? RT_TAB : RT_FUN;
    return (rt_value){.tag = tag, .idx = handle - 1u};
}

static uint16_t ref_count(const rt_layout* layout) {
    return layout->boxed + layout->strings + layout->tables + layout->functions;
}


rt_value* rt_shape_begin(const rt_layout* layout, rt_table_storage* storage, rt_value* table) {
    if (storage && storage->capacity < layout->n) rt_error("invalid local table storage");
    if (storage) storage_retire(storage);
    rt_value tv = storage ? (rt_value){.tag = RT_LOCAL_TAB, .local = storage}
                          : table_new(0, 0, layout->bytes, layout->elements);
    rt_table* t = tab(tv);
    t->elements = layout->elements;
    if (storage) {
        storage->refs = 1;
        // arena memory still holds what an earlier frame built there, which may have been an array in its storage
        t->storage_array = false;
        t->meta = 0;
        t->shaped.extra = NULL;
        t->shaped.release_slots = 0;
    }
    // Shared keys need no per-instance clearing; the cart writes every value slot next.
    t->kind = TABLE_SHAPED;
    t->shaped.layout = layout;
    t->shaped.local = storage;
    rt_value* fields = table_values(t);
    // the cart writes every value and presence word next, the nils too, so they aren't cleared here
    if (storage) {
        storage->table = tv;
    } else {
        table_shape[tv.idx] = layout->id;
        table_fields[tv.idx] = fields;
    }
    *table = tv;
    return fields;
}

void* rt_array_begin(uint16_t n, rt_slot_kind elements, rt_table_storage* storage, rt_value* table) {
    if (storage == NULL) {
        *table = table_new(n, 0, 0, elements);
        rt_table_parts* parts = &tab(*table)->dictionary;
        parts->arr_len = n;
        return parts->arr;
    }
    if (storage->capacity < n) rt_error("invalid local table storage");
    storage_retire(storage);
    rt_table* t = &storage->header;
    memset(t, 0, sizeof(*t));
    t->kind = TABLE_DICTIONARY;
    t->storage_array = true;
    t->elements = elements;
    t->dictionary.arr = storage_fields(storage);
    t->dictionary.arr_cap = storage->capacity;
    t->dictionary.arr_len = n;
    storage->refs = 1;
    storage->table = (rt_value){.tag = RT_LOCAL_TAB, .local = storage};
    *table = storage->table;
    return storage_fields(storage);
}

void rt_values_from_nums(rt_value* values, const int32_t* nums, uint16_t n) {
    for (uint16_t i = 0; i < n; i++) values[i] = RT_NUM_BITS(nums[i]);
}

void rt_values_from_strs(rt_value* values, const uint16_t* strs, uint16_t n) {
    for (uint16_t i = 0; i < n; i++) values[i] = RT_STR_V(strs[i]);
}

void rt_array_trim(rt_value tv) {
    rt_table* t = tab(tv);
    rt_table_parts* parts = table_write_parts(t);
    // a nil at the end shrinks the sequence, so # stays a border
    while (parts->arr_len > 0 && element_load(t->elements, parts, parts->arr_len - 1).tag == RT_NIL) parts->arr_len--;
}

void rt_shape_refs(rt_value tv, const uint8_t* checked_refs, uint8_t nchecked) {
    rt_table* t = tab(tv);
    rt_value* fields = table_values(t);
    // constant keys are pinned, so they need no reference
    for (uint8_t j = 0; j < nchecked; j++) {
        uint8_t i = checked_refs[j];
        rt_value value = ref_load(t->shaped.layout, fields, i);
        if (value.tag < RT_COUNTED_FIRST || pinned(value)) continue;
        rt_incref_obj(value);
        if (i < RELEASE_SLOTS) t->shaped.release_slots |= 1u << i;
    }
}

static rt_value table_new(uint16_t narr, uint16_t nhash, uint16_t inline_bytes, rt_slot_kind elements) {
    uint16_t idx = arena_alloc(&tables, NULL);
    rt_table* t = inline_bytes ? pool_take(sizeof(rt_table) + inline_bytes) : table_slot(idx);
    tables.items[idx] = t;
    memset(t, 0, sizeof(*t));
    t->elements = elements;
    table_hot_grow();
    table_refs[idx] = 1;
    table_shape[idx] = 0;
    rt_table_parts* parts = table_write_parts(t);
    if (narr) {
        size_t size = element_size(elements);
        parts->arr = pool_alloc(narr * size);
        parts->arr_cap = pool_size(narr * size) / size;
    }
    if (nhash) {
        uint16_t cap = HASH_MIN_CAP;
        while (cap * 3 < nhash * 4) cap *= 2;
        parts->hash = pool_alloc(cap * sizeof(rt_entry));
        parts->hash_cap = cap;
    }
    return (rt_value){.tag = RT_TAB, .idx = idx};
}

rt_value rt_table_new(uint16_t narr, uint16_t nhash) {
    return table_new(narr, nhash, 0, RT_SLOT_BOXED);
}

rt_value rt_table_new_typed(uint16_t narr, uint16_t nhash, rt_slot_kind elements) {
    return table_new(narr, nhash, 0, elements);
}

// ---- tables from the cart's data (lbw/tabledata.py) ----
enum { DATA_SHAPED, DATA_POSITIONAL, DATA_DICTIONARY };
#define DATA_BEGIN 3
#define DATA_IN_STORAGE (1 << 2)
#define DATA_WITH_ENTRIES (1 << 3)
#define DATA_ELEMENTS_SHIFT 4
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
static rt_value data_item(const uint8_t** at, const rt_value* refs) {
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
            return RT_STR_V(data_count(at));
        case DATA_TABLE:
            return refs[data_count(at)];
    }
    rt_error("invalid table data");
}

// a handle slot's value as the data has it, plus one: a cart's constant string is pinned, so it takes no reference,
// and a table is the run's reference plus one, made its handle plus one with its reference taken
static uint16_t data_handle(const uint8_t** at, uint8_t kind, const rt_value* refs) {
    uint32_t data = data_count(at);
    if (!data || kind == RT_SLOT_STRING) return (uint16_t)data;
    rt_value value = refs[data - 1];
    if (kind != RT_SLOT_TABLE || value.tag != RT_TAB) rt_error("a %s value in a field kept for tables", rt_typename(value));
    field_incref(value);
    return (uint16_t)(value.idx + 1u);
}

// n elements kept as `elements` into an array part that holds nothing yet, each with its reference
static void data_elements(const uint8_t** at, uint8_t elements, void* arr, uint16_t n, const rt_value* refs) {
    for (uint16_t i = 0; i < n; i++) {
        switch (elements) {
            case RT_SLOT_BOXED: {
                rt_value value = data_item(at, refs);
                field_incref(value);
                ((rt_value*)arr)[i] = value;
                break;
            }
            case RT_SLOT_NUMBER:
                ((int32_t*)arr)[i] = data_number_code(data_count64(at));
                break;
            case RT_SLOT_TRUTH:
                ((uint8_t*)arr)[i] = *(*at)++;
                break;
            default:
                ((uint16_t*)arr)[i] = data_handle(at, elements, refs);
        }
    }
}

// every slot of a layout, in the order of their kinds, so each unboxed one is written as the cart's constructors
// write them
static void data_slots(const uint8_t** at, rt_value tv, rt_value* fields, const rt_layout* layout, const rt_value* refs) {
    rt_table* t = tab(tv);
    uint16_t ref = 0;
    for (; ref < layout->boxed; ref++) {
        rt_value value = data_item(at, refs);
        fields[ref] = value;
        if (value.tag < RT_COUNTED_FIRST || pinned(value)) continue;
        rt_incref_obj(value);
        if (ref < RELEASE_SLOTS) t->shaped.release_slots |= 1u << ref;
    }
    uint8_t* unboxed = (uint8_t*)(fields + layout->boxed);
    // each 32 maybe-numbers after the word of their presence bits
    for (uint8_t i = 0; i < layout->maybe_numbers; i++) {
        uint8_t* group = unboxed + (i / 32u) * 33u * 4u;
        if (i % 32u == 0) RT_SLOT(group, uint32_t, 0) = 0;
        uint64_t code = data_count64(at);
        RT_SLOT(group, int32_t, 4u + (i % 32u) * 4u) = code ? data_number_code(code - 1) : 0;
        if (code) RT_SLOT(group, uint32_t, 0) |= 1u << (i % 32u);
    }
    int32_t* numbers = &RT_SLOT(fields, int32_t, layout->handles - layout->numbers * 4u);
    for (uint8_t i = 0; i < layout->numbers; i++) numbers[i] = data_number_code(data_count64(at));
    uint16_t* handles = &RT_SLOT(fields, uint16_t, layout->handles);
    uint16_t nhandles = layout->strings + layout->tables + layout->functions;
    for (uint16_t i = 0; i < nhandles; i++, ref++) {
        uint8_t kind = i < layout->strings ? RT_SLOT_STRING : i < layout->strings + layout->tables ? RT_SLOT_TABLE
                                                                                                   : RT_SLOT_FUNCTION;
        handles[i] = data_handle(at, kind, refs);
        if (kind != RT_SLOT_STRING && handles[i] && ref < RELEASE_SLOTS) t->shaped.release_slots |= 1u << ref;
    }
    uint8_t* truths = (uint8_t*)(handles + nhandles);
    uint8_t ntruths = layout->n - layout->boxed - layout->maybe_numbers - layout->numbers - nhandles;
    memcpy(truths, *at, ntruths);
    *at += ntruths;
}

void rt_tables_from_data(const uint8_t* data, const rt_layout* const* layouts, rt_table_storage* const* storages,
                         const rt_value* inputs, rt_value* outputs) {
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
        uint8_t elements = first >> DATA_ELEMENTS_SHIFT;
        rt_value tv;
        switch (first & DATA_BEGIN) {
            case DATA_SHAPED: {
                const rt_layout* layout = layouts[data_count(&at)];
                rt_table_storage* storage = first & DATA_IN_STORAGE ? storages[data_count(&at)] : NULL;
                rt_value* fields = rt_shape_begin(layout, storage, &tv);
                data_slots(&at, tv, fields, layout, refs);
                break;
            }
            case DATA_POSITIONAL: {
                uint16_t n = (uint16_t)data_count(&at);
                rt_table_storage* storage = first & DATA_IN_STORAGE ? storages[data_count(&at)] : NULL;
                void* arr = rt_array_begin(n, elements, storage, &tv);
                data_elements(&at, elements, arr, n, refs);
                break;
            }
            case DATA_DICTIONARY: {
                uint16_t narr = (uint16_t)data_count(&at), nhash = (uint16_t)data_count(&at);
                uint16_t n = (uint16_t)data_count(&at);
                tv = table_new(narr, nhash, 0, elements);
                rt_table_parts* parts = &tab(tv)->dictionary;
                data_elements(&at, elements, parts->arr, n, refs);
                parts->arr_len = n;
                break;
            }
            default:
                rt_error("invalid table data");
        }
        refs[i] = tv;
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

static void table_parts_free(uint8_t elements, const rt_table_parts* parts) {
    // numbers and truths hold no references
    if (elements != RT_SLOT_NUMBER && elements != RT_SLOT_TRUTH) {
        for (uint16_t i = 0; i < parts->arr_len; i++) field_decref(element_load(elements, parts, i));
    }
    if (parts->hash_cap > RELEASE_SLOTS) {
        for (uint16_t i = 0; i < parts->hash_cap; i++) {
            if (parts->hash[i].key.tag == RT_NIL || parts->hash[i].key.tag == RT_DEAD) continue;
            field_decref(parts->hash[i].key);
            field_decref(parts->hash[i].value);
        }
    } else {
        // only the slots marked as holding something to release; the buffer is often in PSRAM, so not
        // reading it at all is what makes freeing cheap
        for (uint32_t slots = parts->release_slots; slots; slots &= slots - 1) {
            rt_entry* e = &parts->hash[__builtin_ctz(slots)];
            if (e->key.tag == RT_NIL || e->key.tag == RT_DEAD) continue;
            field_decref(e->key);
            field_decref(e->value);
        }
    }
    pool_release(parts->arr, parts->arr_cap * element_size(elements));
    pool_release(parts->hash, parts->hash_cap * sizeof(rt_entry));
}

static void table_destroy(rt_table* t) {
    bool direct = t->kind == TABLE_SHAPED && t->shaped.local && t->shaped.local->table.tag == RT_LOCAL_TAB;
    if (t->kind == TABLE_SHAPED) {
        const rt_layout* layout = t->shaped.layout;
        rt_value* values = table_values(t);
        uint16_t refs = ref_count(layout);
        if (refs > RELEASE_SLOTS) {
            for (uint16_t ref = 0; ref < refs; ref++) field_decref(ref_load(layout, values, ref));
        } else {
            for (uint32_t slots = t->shaped.release_slots; slots; slots &= slots - 1) {
                field_decref(ref_load(layout, values, __builtin_ctz(slots)));
            }
        }
        if (t->shaped.local) t->shaped.local->table = RT_NIL_V;
        if (t->shaped.extra) {
            table_parts_free(t->elements, t->shaped.extra);
            if (direct) {
                rt_local_parts* extra = (rt_local_parts*)t->shaped.extra;
                *extra->previous = extra->next;
                if (extra->next) extra->next->previous = extra->previous;
                pool_release(extra, sizeof(*extra));
            } else {
                pool_release(t->shaped.extra, sizeof(rt_table_parts));
            }
        }
    } else if (t->storage_array) {
        // a hash part would have moved the elements to the heap first
        for (uint16_t i = 0; i < t->dictionary.arr_len; i++) field_decref(element_load(t->elements, &t->dictionary, i));
        table_storage(t)->table = RT_NIL_V;
    } else {
        table_parts_free(t->elements, &t->dictionary);
    }
    if (t->meta) rt_decref((rt_value){.tag = RT_TAB, .idx = t->meta - 1u});
    if (table_owns_block(t)) pool_release(t, sizeof(rt_table) + t->shaped.layout->bytes);
}

static void table_free(uint16_t idx) {
    rt_table* t = tables.items[idx];
    // free first, so a cycle back to this table can't release it twice
    arena_free(&tables, idx);
    table_shape[idx] = 0;
    table_fields[idx] = NULL;
    table_destroy(t);
}

// Keys hash by handle. A cart's constant strings are the first ones the runtime interns, in order, so their
// handles are known at compile time and the compiler can lay out constructors (lbw/layout.py); consecutive
// handles also rarely collide in a small table.
// The slot comes from the product's top bits, which every bit of the key reaches; the low bits of a product only
// see the key's low bits, and a whole number's low half is all zeros.
static uint16_t hash_home(rt_value k, uint16_t cap) {
    uint32_t bits = k.tag == RT_LOCAL_TAB ? (uint32_t)(uintptr_t)k.local : k.idx;
    // a number's integer part is its high half: swapped to the low half, consecutive integers spread as
    // consecutive handles do
    if (k.tag == RT_NUM) bits = bits >> 16 | bits << 16;
    // folding the high half into the low one evens out keys that differ in few bits, as aligned pointers and the
    // fractions of one integer do
    bits ^= bits >> 16;
    return ((bits ^ (k.tag << 28)) * 2654435761u) >> (__builtin_clz(cap) + 1);
}

static bool key_eq(rt_value a, rt_value b) {
    return a.tag == b.tag && (a.tag == RT_LOCAL_TAB ? a.local == b.local : a.idx == b.idx);
}

static uint16_t shape_find(const rt_layout* shape, rt_value key) {
    if (shape == NULL || key.tag != RT_STR) return UINT16_MAX;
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
    if (slot < layout->boxed) return (slot_place){RT_SLOT_BOXED, 0, slot};
    uint16_t nth = slot - layout->boxed;
    uint16_t at = layout->boxed * sizeof(rt_value);
    if (nth < layout->maybe_numbers) {
        return (slot_place){RT_SLOT_MAYBE_NUMBER, nth, at + (nth / 32u) * 33u * 4u + 4u + (nth % 32u) * 4u};
    }
    nth -= layout->maybe_numbers;
    at += ((layout->maybe_numbers + 31u) / 32u) * 4u + layout->maybe_numbers * 4u;
    if (nth < layout->numbers) return (slot_place){RT_SLOT_NUMBER, 0, at + nth * 4u};
    nth -= layout->numbers;
    at = layout->handles;
    const uint8_t counts[] = {layout->strings, layout->tables, layout->functions};
    for (rt_slot_kind kind = RT_SLOT_STRING; kind <= RT_SLOT_FUNCTION; kind++) {
        uint8_t count = counts[kind - RT_SLOT_STRING];
        if (nth < count) return (slot_place){kind, 0, at + nth * 2u};
        nth -= count;
        at += count * 2u;
    }
    return (slot_place){RT_SLOT_TRUTH, 0, at + nth};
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
        case RT_SLOT_TRUTH: {
            uint8_t truth = RT_SLOT(values, uint8_t, place.offset);
            return truth ? (rt_value){.tag = RT_BOOL, .b = truth - 1u} : RT_NIL_V;
        }
        default: {
            uint16_t handle = RT_SLOT(values, uint16_t, place.offset);
            return handle ? (rt_value){.tag = handle_tags[place.kind], .idx = handle - 1u} : RT_NIL_V;
        }
    }
}

// stores a borrowed value into a slot, taking its reference and releasing what the slot held; a value of a kind
// the slot doesn't keep means the compiler's proof was wrong
static void slot_store(rt_table* t, rt_value* values, slot_place place, rt_value value) {
    switch (place.kind) {
        case RT_SLOT_BOXED:
            rt_store(&values[place.offset], value);
            mark_release(&t->shaped.release_slots, place.offset, RT_NIL_V, value);
            return;
        case RT_SLOT_MAYBE_NUMBER:
            if (value.tag == RT_NIL) {
                RT_PRESENCE(values, place.offset, place.bit) &= ~(1u << (place.bit % 32u));
                return;
            }
            rt_shape_maybe_number(values, place.offset, place.bit, value);
            return;
        case RT_SLOT_NUMBER:
            if (value.tag != RT_NUM) rt_error("a %s value in a field kept for numbers", rt_typename(value));
            RT_SLOT(values, int32_t, place.offset) = value.num.bits;
            return;
        case RT_SLOT_TRUTH:
            RT_SLOT(values, uint8_t, place.offset) = rt_shape_truth(value);
            return;
        default: {
            uint16_t* slot = &RT_SLOT(values, uint16_t, place.offset);
            uint16_t old = *slot;
            *slot = rt_shape_handle(value, handle_tags[place.kind]);
            field_incref(value);
            const rt_layout* layout = t->shaped.layout;
            mark_release(&t->shaped.release_slots, layout->boxed + (place.offset - layout->handles) / 2u, RT_NIL_V, value);
            if (old) field_decref((rt_value){.tag = handle_tags[place.kind], .idx = old - 1u});
            return;
        }
    }
}

// array index for integer keys 1..65535, or 0
static uint16_t array_key(rt_value k) {
    if (k.tag != RT_NUM || k.num.f != 0 || k.num.i <= 0) return 0;
    return (uint16_t)k.num.i;
}

static rt_entry* hash_find(rt_table* t, rt_value key) {
    const rt_table_parts* parts = table_read_parts(t);
    if (parts->hash_cap == 0) return NULL;
    uint16_t mask = parts->hash_cap - 1;
    for (uint16_t i = hash_home(key, parts->hash_cap);; i = (i + 1) & mask) {
        rt_entry* e = &parts->hash[i];
        if (e->key.tag == RT_NIL) return NULL;
        if (e->key.tag != RT_DEAD && key_eq(e->key, key)) return e;
    }
}

static void hash_grow(rt_table* t);

// takes ownership of the references in key and value
static void hash_insert_owned(rt_table* t, rt_value key, rt_value value) {
    const rt_table_parts* read = table_read_parts(t);
    if ((uint32_t)(read->hash_filled + 1) * 4 > (uint32_t)read->hash_cap * 3) hash_grow(t);
    rt_table_parts* parts = table_write_parts(t);
    uint16_t mask = parts->hash_cap - 1;
    uint16_t i = hash_home(key, parts->hash_cap);
    while (parts->hash[i].key.tag != RT_NIL && parts->hash[i].key.tag != RT_DEAD) i = (i + 1) & mask;
    if (parts->hash[i].key.tag == RT_NIL) parts->hash_filled++;
    parts->hash[i].key = key;
    parts->hash[i].value = value;
    mark_release(&parts->release_slots, i, key, value);
}

static void hash_grow(rt_table* t) {
    rt_table_parts* parts = table_heap_parts(t);
    uint16_t old_cap = parts->hash_cap;
    rt_entry* old = parts->hash;
    uint16_t live = 0;
    for (uint16_t i = 0; i < old_cap; i++) {
        if (old[i].key.tag != RT_NIL && old[i].key.tag != RT_DEAD && old[i].value.tag != RT_NIL) live++;
    }
    uint32_t cap = HASH_MIN_CAP;
    while (cap * 3 <= (uint32_t)(live + 1) * 4) cap *= 2;
    if (cap > 0x8000) rt_error("table too large");
    parts->hash = pool_alloc(cap * sizeof(rt_entry));
    parts->hash_cap = cap;
    parts->hash_filled = 0;
    // reinserting marks the slots in their new places
    parts->release_slots = 0;
    for (uint16_t i = 0; i < old_cap; i++) {
        if (old[i].key.tag == RT_NIL || old[i].key.tag == RT_DEAD) continue;
        if (old[i].value.tag == RT_NIL) {
            rt_decref(old[i].key);
            continue;
        }
        hash_insert_owned(t, old[i].key, old[i].value);
    }
    pool_release(old, old_cap * sizeof(rt_entry));
}

static void array_reserve(rt_table* t, uint16_t n) {
    if (n <= table_read_parts(t)->arr_cap) return;
    rt_table_parts* parts = table_heap_parts(t);
    if (n <= parts->arr_cap) return;
    uint32_t cap = parts->arr_cap ? parts->arr_cap : 4;
    while (cap < n) cap *= 2;
    if (cap > 0xFFFF) rt_error("table array too large");
    size_t size = element_size(t->elements);
    void* grown = pool_alloc(cap * size);
    if (parts->arr_cap) memcpy(grown, parts->arr, parts->arr_cap * size);
    pool_release(parts->arr, parts->arr_cap * size);
    parts->arr = grown;
    parts->arr_cap = pool_size(cap * size) / size;
}

// Room for n elements, exactly when the array is empty but never less than array_reserve's first buffer, which a
// table adding a few more after the loop would otherwise outgrow at once: a loop reserving again for each of its
// runs over a table it keeps growing still doubles, so the copies stay linear in what it holds.
static void array_room(rt_table* t, uint32_t n) {
    if (n > 0xFFFF || n <= table_read_parts(t)->arr_cap) return;
    rt_table_parts* parts = table_heap_parts(t);
    if (n <= parts->arr_cap) return;
    uint32_t cap = n > 2u * parts->arr_cap ? n : 2u * parts->arr_cap;
    if (cap < 4) cap = 4;
    if (cap > 0xFFFF) cap = 0xFFFF;
    size_t size = element_size(t->elements);
    void* grown = pool_alloc(cap * size);
    if (parts->arr_cap) memcpy(grown, parts->arr, parts->arr_cap * size);
    pool_release(parts->arr, parts->arr_cap * size);
    parts->arr = grown;
    parts->arr_cap = pool_size(cap * size) / size;
}

void rt_reserve_appends(rt_value tv, int32_t n) {
    if (tv.tag == RT_NIL || n <= 0) return;
    rt_table* t = tab(tv);
    array_room(t, table_read_parts(t)->arr_len + (uint32_t)n);
}

void rt_reserve_elements(rt_value tv, int32_t n) {
    if (tv.tag == RT_NIL || n <= 0) return;
    array_room(tab(tv), (uint32_t)n);
}

// after the array grew by one, keys that followed it in the hash part now continue the sequence
static void array_absorb_from_hash(rt_table* t) {
    while (table_read_parts(t)->hash_cap) {
        rt_value next_key = RT_INT(table_read_parts(t)->arr_len + 1);
        rt_entry* e = hash_find(t, next_key);
        if (e == NULL || e->value.tag == RT_NIL) return;
        array_reserve(t, table_read_parts(t)->arr_len + 1);
        rt_table_parts* parts = table_write_parts(t);
        element_init(t->elements, parts, parts->arr_len++, e->value);
        rt_decref(e->key);
        rt_decref(e->value);
        e->key.tag = RT_DEAD;
        e->value = RT_NIL_V;
    }
}

void rt_rawget(rt_value* out, rt_value tv, rt_value key) {
    rt_table* t = tab(tv);
    const rt_table_parts* parts = table_read_parts(t);
    uint16_t ak = array_key(key);
    if (ak && ak <= parts->arr_len) {
        rt_store(out, element_load(t->elements, parts, ak - 1));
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
    const rt_table_parts* parts = table_read_parts(t);
    uint16_t ak = array_key(key);
    if (ak && ak <= parts->arr_len) return element_load(t->elements, parts, ak - 1);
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
    while (next.tag == RT_NIL && i <= table_read_parts(table)->arr_len) {
        i++;
        next = rawget_borrowed(table, RT_INT(i));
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
    switch (t.tag) {
        case RT_NIL: return 0;
        case RT_STR: return rt_str_len(t);
        default: return rt_rawlen(t);
    }
}

rt_value rt_all_next(rt_value t, int32_t* cursor, rt_value* last) {
    if (t.tag == RT_NIL) return RT_NIL_V;
    // a string's characters can't move under the loop, so the step needs no element given last
    if (t.tag == RT_STR) return rt_all_next_string(t, cursor);
    int16_t i = (int16_t)*cursor;
    rt_table* table = tab(t);
    rt_value cur = rawget_borrowed(table, RT_INT(i));
    if (key_eq(cur, *last)) {
        i++;
    } else {
        rt_incref(cur);
        bool equal = rt_eq(cur, *last);
        rt_decref(cur);
        if (equal) i++;
    }
    table = tab(t);
    uint16_t len = table_read_parts(table)->arr_len;
    rt_value next = rawget_borrowed(table, RT_INT(i));
    while (next.tag == RT_NIL && i <= len) {
        i++;
        next = rawget_borrowed(table, RT_INT(i));
    }
    rt_incref(next);
    rt_move(last, next);
    rt_incref(next);
    *cursor = i;
    return next;
}

void rt_rawset(rt_value tv, rt_value key, rt_value value) {
    if (key.tag == RT_NIL) rt_error("table index is nil");
    rt_table* t = tab(tv);
    uint16_t field = shape_find(table_layout(t), key);
    if (field != UINT16_MAX) {
        slot_store(t, table_values(t), place_of(table_layout(t), field), value);
        return;
    }
    const rt_table_parts* read = table_read_parts(t);
    uint16_t ak = array_key(key);
    if (ak && ak <= read->arr_len) {
        rt_table_parts* parts = table_write_parts(t);
        if (value.tag != RT_NIL) {
            element_store(t->elements, parts, ak - 1, value);
            return;
        }
        element_clear(t->elements, parts, ak - 1);
        if (ak == parts->arr_len) array_shrink(t->elements, parts);
        return;
    }
    if (ak && ak == read->arr_len + 1 && value.tag != RT_NIL) {
        // a key equal to the array length + 1 can't also be in the hash part
        array_reserve(t, ak);
        rt_table_parts* parts = table_write_parts(t);
        element_init(t->elements, parts, parts->arr_len++, value);
        if (parts->hash_cap) array_absorb_from_hash(t);
        return;
    }
    rt_entry* e = hash_find(t, key);
    if (e) {
        // a cleared entry keeps its key until the next rehash, so next() can continue past it during a
        // traversal that clears fields, which Lua allows
        rt_store(&e->value, value);
        rt_table_parts* parts = table_write_parts(t);
        mark_release(&parts->release_slots, e - parts->hash, e->key, value);
        return;
    }
    if (value.tag == RT_NIL) return;
    rt_incref(key);
    rt_incref(value);
    hash_insert_owned(t, key, value);
}

uint16_t rt_rawlen(rt_value tv) {
    return table_read_parts(tab(tv))->arr_len;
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
    rt_error("invalid key to 'next'");
}

// the first entry at or after *pos, borrowed, leaving *pos just past it; false when there is none
static inline __attribute__((always_inline)) bool entry_from(rt_table* t, const rt_table_parts* parts,
                                                             const rt_layout* layout, uint32_t* pos, rt_value* key,
                                                             rt_value* value) {
    uint16_t nfields = layout ? layout->n : 0;
    uint32_t at = *pos;
    for (; at < parts->arr_len; at++) {
        rt_value v = element_load(t->elements, parts, at);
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
        *key = RT_STR_V(layout->keys[field]);
        *value = v;
        return true;
    }
    for (uint32_t i = at - parts->arr_len - nfields; i < parts->hash_cap; i++) {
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
static bool continues_at(const rt_table_parts* parts, const rt_layout* layout, uint32_t pos, rt_value key) {
    if (pos == 0) return key.tag == RT_NIL;
    uint16_t nfields = layout ? layout->n : 0;
    uint32_t at = pos - 1;
    if (at < parts->arr_len) return key_eq(key, RT_INT(pos));
    at -= parts->arr_len;
    if (at < nfields) return key.tag == RT_STR && key.idx == layout->keys[at];
    at -= nfields;
    if (at >= parts->hash_cap) return false;
    const rt_entry* e = &parts->hash[at];
    uint16_t ak = array_key(key);
    return e->key.tag != RT_DEAD && key_eq(e->key, key) && !(ak && ak <= parts->arr_len);
}

bool rt_next(rt_value tv, rt_value key, rt_value* out_key, rt_value* out_value) {
    rt_table* t = tab(tv);
    const rt_table_parts* parts = table_read_parts(t);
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
            rt_error("invalid key to 'next'");
        }
    }
    for (; pos < parts->arr_len; pos++) {
        rt_value value = element_load(t->elements, parts, pos);
        if (value.tag == RT_NIL) continue;
        rt_store(out_key, RT_INT(pos + 1));
        rt_store(out_value, value);
        return true;
    }
    for (; pos < parts->arr_len + nfields; pos++) {
        uint16_t field = pos - parts->arr_len;
        rt_value value = slot_load(table_values(t), place_of(table_layout(t), field));
        if (value.tag == RT_NIL) continue;
        rt_store(out_key, RT_STR_V(table_layout(t)->keys[field]));
        rt_store(out_value, value);
        return true;
    }
    for (uint32_t i = pos - parts->arr_len - nfields; i < parts->hash_cap; i++) {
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
    const rt_table_parts* parts = table_read_parts(t);
    const rt_layout* layout = table_layout(t);
    uint32_t pos = *cursor;
    if (!continues_at(parts, layout, pos, *last)) pos = next_position(t, parts, layout, *last);
    rt_value k, v;
    if (!entry_from(t, parts, layout, &pos, &k, &v)) {
        if (value != NULL) rt_release(value);
        return RT_NIL_V;
    }
    *cursor = pos;
    rt_store(last, k);
    if (value != NULL) rt_store(value, v);
    rt_incref(k);
    return k;
}

rt_value rt_pairs_next_borrowed(rt_value tv, int32_t* cursor, rt_value* value) {
    *value = RT_NIL_V;
    if (tv.tag == RT_NIL) return RT_NIL_V;
    rt_table* t = tab(tv);
    const rt_table_parts* parts = table_read_parts(t);
    const rt_layout* layout = table_layout(t);
    uint32_t pos = *cursor;
    rt_value k;
    if (!entry_from(t, parts, layout, &pos, &k, value)) return RT_NIL_V;
    *cursor = pos;
    return k;
}

// inext's own index arithmetic, in 16 bits
static rt_value ipairs_element(rt_value tv, int32_t* cursor, int16_t* key) {
    if (tv.tag == RT_NIL) return RT_NIL_V;
    *key = (int16_t)(*cursor + 1);
    return rawget_borrowed(tab(tv), RT_INT(*key));
}

rt_value rt_ipairs_next(rt_value tv, int32_t* cursor, rt_value* value) {
    int16_t key;
    rt_value v = ipairs_element(tv, cursor, &key);
    if (v.tag == RT_NIL) {
        rt_release(value);
        return RT_NIL_V;
    }
    *cursor = key;
    rt_store(value, v);
    return RT_INT(key);
}

rt_value rt_ipairs_next_borrowed(rt_value tv, int32_t* cursor, rt_value* value) {
    int16_t key;
    rt_value v = ipairs_element(tv, cursor, &key);
    if (value != NULL) *value = v;
    if (v.tag == RT_NIL) return RT_NIL_V;
    *cursor = key;
    return RT_INT(key);
}

void rt_table_setlist(rt_value tv, uint16_t first, const rt_value* values, uint16_t n) {
    for (uint16_t i = 0; i < n; i++) {
        rt_rawset(tv, RT_INT(first + i), values[i]);
    }
}

void rt_setmetatable(rt_value tv, rt_value meta) {
    if (!rt_is_table(tv)) rt_error("setmetatable on a %s value", rt_typename(tv));
    if (meta.tag == RT_LOCAL_TAB) rt_error("local table used as a metatable");
    if (meta.tag != RT_TAB && meta.tag != RT_NIL) rt_error("metatable must be a table or nil");
    rt_table* t = tab(tv);
    rt_value old = t->meta ? (rt_value){.tag = RT_TAB, .idx = t->meta - 1u} : RT_NIL_V;
    rt_incref(meta);
    t->meta = meta.tag == RT_TAB ? meta.idx + 1 : 0;
    rt_decref(old);
}

rt_value rt_getmetatable(rt_value tv) {
    if (!rt_is_table(tv)) return RT_NIL_V;
    rt_table* t = tab(tv);
    return t->meta ? (rt_value){.tag = RT_TAB, .idx = t->meta - 1u} : RT_NIL_V;
}

// metamethod names are interned on first use and pinned
static rt_value metaname(const char* name, uint16_t* cache) {
    if (*cache == 0) *cache = str_intern((const uint8_t*)name, strlen(name), STRING_BORROWED) + 1;
    return RT_STR_V(*cache - 1u);
}

// type()'s answers, by tag, interned and pinned like the metamethod names, so asking allocates nothing
static uint16_t type_names[8];

rt_value rt_type_name(rt_value v) {
    _Static_assert(RT_THREAD < 8, "a tag indexes type_names");
    return metaname(rt_typename(v), &type_names[v.tag]);
}

static rt_value metamethod(rt_value v, const char* name, uint16_t* cache) {
    rt_value meta = rt_getmetatable(v);
    if (meta.tag == RT_NIL) return RT_NIL_V;
    return rawget_borrowed(tab(meta), metaname(name, cache));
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
} rt_co;

static void coroutine_free(uint16_t idx);

void rt_incref_obj(rt_value v) {
    switch (v.tag) {
        case RT_STR:
            if (strs[v.idx].refs != PINNED) {
                if (strs[v.idx].refs == PINNED - 1) rt_error("string reference count overflow");
                strs[v.idx].refs++;
            }
            return;
        case RT_LOCAL_TAB:
#ifdef RT_CHECK_LOCAL_LIFETIMES
            if (v.local->refs == UINT16_MAX) rt_error("table reference count overflow");
            v.local->refs++;
#endif
            return;
        case RT_TAB:
            if (table_refs[v.idx] == UINT16_MAX) rt_error("table reference count overflow");
            table_refs[v.idx]++;
            return;
        case RT_FUN: {
            rt_closure* c = closures.items[v.idx];
            if (c->refs == PINNED) return;
            if (c->refs == PINNED - 1) rt_error("closure reference count overflow");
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
    switch (v.tag) {
        case RT_STR:
            str_decref(v.idx);
            return;
        case RT_LOCAL_TAB:
#ifdef RT_CHECK_LOCAL_LIFETIMES
            if (v.local->refs == 0) rt_error("table released more times than referenced");
            if (--v.local->refs == 0) table_destroy(&v.local->header);
#endif
            return;
        case RT_TAB:
            if (table_refs[v.idx] == 0) rt_error("table released more times than referenced");
            if (--table_refs[v.idx] == 0) table_free(v.idx);
            return;
        case RT_FUN: {
            rt_closure* c = closures.items[v.idx];
            if (c->refs == PINNED) return;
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
    return (rt_value){.tag = RT_FUN, .idx = c->idx};
}

rt_closure* rt_closure_get(rt_value f) {
    return closures.items[f.idx];
}

void rt_closure_static(rt_value* out, rt_fn fn, uint32_t* cache) {
    if (*cache == 0) {
        rt_value f = rt_closure_new(fn, 0, NULL);
        rt_closure_get(f)->refs = PINNED;
        *cache = f.idx + 1;
    }
    rt_move(out, (rt_value){.tag = RT_FUN, .idx = *cache - 1});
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

static uint16_t mm_call;

// set by resumable call sites just before they dispatch, and taken by the frame of a resumable callee; any
// other call clears it, so a frame only learns it may suspend when nothing but resumable frames lie below
static bool co_pending_resumable;

static void call_mm(rt_value* out, uint8_t nout, rt_value handler, const rt_value* args, uint16_t nargs);

// a call of what isn't a function, kept out of rt_call: the room its arguments take with the value in front would
// otherwise be in the frame of every call between the cart's functions, a recursive one's at every level
static __attribute__((noinline)) void call_through_metamethod(rt_value* out, uint8_t nout, rt_value f,
                                                              const rt_value* args, uint16_t nargs) {
    rt_value handler = metamethod(f, "__call", &mm_call);
    if (handler.tag == RT_NIL) rt_error("attempt to call a %s value", rt_typename(f));
    rt_value inline_buf[RT_EXPAND_INLINE + 1];
    rt_value* with_self = rt_scratch(inline_buf, RT_EXPAND_INLINE + 1, (uint32_t)nargs + 1);
    with_self[0] = f;
    if (nargs) memcpy(with_self + 1, args, nargs * sizeof(rt_value));
    call_mm(out, nout, handler, with_self, nargs + 1);
    rt_scratch_free(with_self, inline_buf);
}

void rt_call(rt_value* out, uint8_t nout, rt_value f, const rt_value* args, uint16_t nargs) {
    co_pending_resumable = false;
    if (f.tag != RT_FUN) {
        call_through_metamethod(out, nout, f, args, nargs);
        return;
    }
    rt_closure* c = rt_closure_get(f);
    c->fn(c, out, nout, args, nargs);
}

void rt_method_call(rt_value* out, uint8_t nout, rt_value name, const rt_value* args, uint16_t nargs) {
    rt_value method = RT_NIL_V;
    rt_index(&method, args[0], name);
    if (method.tag == RT_NIL) {
        rt_error("attempt to call method '%.*s' (a nil value)", rt_str_len(name), rt_str_data(name));
    }
    rt_call(out, nout, method, args, nargs);
    rt_release(&method);
}

// ======================================================================
// coroutines
// ======================================================================

static rt_co* co_current;

static void co_set_transfer(rt_co* co, const rt_value* values, uint16_t n) {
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
    if (f->self != NULL) rt_decref((rt_value){.tag = RT_FUN, .idx = f->self->idx});
    free(f);
}

static void coroutine_free(uint16_t idx) {
    rt_co* co = coroutines.items[idx];
    arena_free(&coroutines, idx);
    // dropped while suspended: its frames still own their values
    for (uint16_t i = co->depth; i > 0; i--) {
        co->frames[i - 1]->release(co->frames[i - 1]);
        frame_free(co->frames[i - 1]);
    }
    free(co->frames);
    co_set_transfer(co, NULL, 0);
    rt_decref(co->body);
    free(co);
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
    if (self != NULL) rt_incref((rt_value){.tag = RT_FUN, .idx = self->idx});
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
    if (f.tag != RT_FUN) {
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
        rt_error("attempt to call method '%.*s' (a nil value)", rt_str_len(name), rt_str_data(name));
    }
    bool suspended = rt_rcall(out, nout, method, args, nargs);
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
    if (f.tag != RT_FUN) return tail_hold(f, NULL, NULL, args, nargs);
    rt_closure* c = rt_closure_get(f);
    return tail_hold(f, c->fn, c, args, nargs);
}

rt_tail* rt_tail_method(rt_value name, const rt_value* args, uint16_t nargs) {
    rt_value method = RT_NIL_V;
    rt_index(&method, args[0], name);
    if (method.tag == RT_NIL) {
        rt_error("attempt to call method '%.*s' (a nil value)", rt_str_len(name), rt_str_data(name));
    }
    rt_tail* tail = rt_tail_value(method, args, nargs);
    rt_release(&method);
    return tail;
}

rt_tail* rt_tail_static(rt_fn fn, rt_closure* self, const rt_value* args, uint16_t nargs) {
    rt_value held = self != NULL ? (rt_value){.tag = RT_FUN, .idx = self->idx} : RT_NIL_V;
    return tail_hold(held, fn, self, args, nargs);
}

void rt_tail_call(rt_value* out, uint8_t nout, void* frame, rt_tail* tail) {
    rt_frame* f = frame;
    // the callee is entered as the caller was, so it may suspend where the caller could have
    bool may_suspend = f->may_suspend;
    f->release(f);
    rt_frame_leave(f);
    if (tail->fn == NULL) {
        rt_call(out, nout, tail->held, tail->args, tail->nargs);
    } else {
        co_pending_resumable = may_suspend;
        tail->fn(tail->self, out, nout, tail->args, tail->nargs);
    }
    for (uint16_t i = 0; i < tail->nargs; i++) rt_release(&tail->args[i]);
    rt_release(&tail->held);
    free(tail);
}

bool rt_yield_point(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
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

void rt_bi_cocreate(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_value body = rt_arg(args, nargs, 0);
    if (body.tag != RT_FUN) rt_error("bad argument #1 to 'cocreate' (function expected, got %s)", rt_typename(body));
    rt_co* co = xcalloc(1, sizeof(rt_co));
    co->body = body;
    rt_incref(body);
    co->refs = 1;
    co->status = CO_SUSPENDED;
    rt_value v = {.tag = RT_THREAD, .idx = arena_alloc(&coroutines, co)};
    rt_return(out, nout, &v, 1);
    rt_decref(v);
}

void rt_bi_coresume(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_value cov = rt_arg(args, nargs, 0);
    if (cov.tag != RT_THREAD) rt_error("bad argument #1 to 'coresume' (coroutine expected, got %s)", rt_typename(cov));
    rt_co* co = coroutines.items[cov.idx];
    if (co->status != CO_SUSPENDED) {
        rt_value failed[2] = {RT_FALSE_V, RT_NIL_V};
        const char* msg = co->status == CO_DEAD ? "cannot resume dead coroutine" : "cannot resume non-suspended coroutine";
        failed[1] = rt_str_new((const uint8_t*)msg, strlen(msg));
        rt_return(out, nout, failed, 2);
        rt_decref(failed[1]);
        return;
    }
    // the coroutine stays alive while it runs, whatever its body does with the last other reference
    rt_incref(cov);
    rt_co* outer = co_current;
    if (outer != NULL) outer->status = CO_NORMAL;
    co_current = co;
    co->status = CO_RUNNING;
    co_set_transfer(co, nargs > 1 ? args + 1 : NULL, nargs > 1 ? nargs - 1 : 0);

    rt_value results[RT_EXPAND_INLINE + 1];
    uint16_t count;
    if (!co->started) {
        co->started = true;
        // the first resume passes its values as the body's arguments
        rt_value* call_args = co->transfer;
        uint16_t ncall = co->ntransfer;
        co->transfer = NULL;
        co->ntransfer = 0;
        co_pending_resumable = true;
        rt_closure* c = rt_closure_get(co->body);
        c->fn(c, NULL, RT_MULTRET, call_args, ncall);
        for (uint16_t i = 0; i < ncall; i++) rt_release(&call_args[i]);
        free(call_args);
    } else {
        co->resuming = true;
        co->resume_depth = 0;
        co_resume_callee(NULL, RT_MULTRET);
    }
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
        rt_return(out, nout, values, count);
        rt_scratch_free(values, results);
        co_set_transfer(co, NULL, 0);
    } else {
        co->status = CO_DEAD;
        values = rt_expand_results(results, 1, &count);
        values[0] = RT_TRUE_V;
        rt_return(out, nout, values, count);
        rt_expand_end(values, results, 1, count);
    }
    co_current = outer;
    if (outer != NULL) outer->status = CO_RUNNING;
    rt_decref(cov);
}

void rt_bi_costatus(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    rt_value cov = rt_arg(args, nargs, 0);
    if (cov.tag != RT_THREAD) rt_error("bad argument #1 to 'costatus' (coroutine expected, got %s)", rt_typename(cov));
    static const char* names[] = {"suspended", "running", "normal", "dead"};
    const char* name = names[((rt_co*)coroutines.items[cov.idx])->status];
    rt_value s = rt_str_new((const uint8_t*)name, strlen(name));
    rt_return(out, nout, &s, 1);
    rt_decref(s);
}

void rt_bi_yield(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    // compiled yields are suspension points; reaching the builtin means yield was called as a value
    rt_error("attempt to yield across a call that can't be resumed (yield called indirectly)");
}

// ======================================================================
// operators
// ======================================================================

static uint16_t mm_index, mm_newindex, mm_add, mm_sub, mm_mul, mm_div, mm_mod, mm_pow, mm_idiv, mm_unm,
    mm_len, mm_concat, mm_eq, mm_lt, mm_le, mm_pairs, mm_ipairs;

// Calls a metamethod's handler. Compiled code may pass borrowed values, and user code in the handler could free
// them, or the handler itself by dropping its metatable, mid-call; they're held until it returns.
static void call_mm(rt_value* out, uint8_t nout, rt_value handler, const rt_value* args, uint16_t nargs) {
    rt_incref(handler);
    for (uint16_t i = 0; i < nargs; i++) rt_incref(args[i]);
    rt_call(out, nout, handler, args, nargs);
    for (uint16_t i = 0; i < nargs; i++) rt_decref(args[i]);
    rt_decref(handler);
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
    return v.tag == RT_STR && rt_parse_number(rt_str_data(v), rt_str_len(v), n);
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
        if (obj.tag == RT_STR) {
            rt_value* slot = &borrow_ring[borrow_next];
            borrow_next = (borrow_next + 1) % BORROW_RING;
            string_index(slot, obj, key);
            return *slot;
        }
        if (!rt_is_table(obj)) rt_error("attempt to index a %s value", rt_typename(obj));
        rt_value raw = rawget_borrowed(tab(obj), key);
        if (raw.tag != RT_NIL) return raw;
        rt_value handler = metamethod(obj, "__index", &mm_index);
        if (handler.tag == RT_NIL) return RT_NIL_V;
        if (handler.tag == RT_FUN) {
            rt_value* slot = &borrow_ring[borrow_next];
            borrow_next = (borrow_next + 1) % BORROW_RING;
            call_binary_mm(slot, handler, obj, key);
            return *slot;
        }
        obj = handler;
    }
    rt_error("loop in gettable");
}

// the element a number key names, if it is an integer within the array part
static inline bool element_index(const rt_table_parts* parts, int32_t key, uint16_t* index) {
    uint32_t k = (uint32_t)key >> 16;
    if ((key & 0xFFFF) != 0 || key <= 0 || k > parts->arr_len) return false;
    *index = k - 1;
    return true;
}

// the array element a number key names, nil if there's none there
static rt_value present_element(const rt_table* t, int32_t key) {
    const rt_table_parts* parts = table_read_parts(t);
    uint16_t i;
    if (!element_index(parts, key, &i)) return RT_NIL_V;
    return element_load(t->elements, parts, i);
}

rt_value rt_get_num(rt_value obj, int32_t key) {
    if (rt_is_table(obj)) {
        const rt_table* t = tab(obj);
        const rt_table_parts* parts = table_read_parts(t);
        uint16_t i;
        // a present element is found before any metatable would be asked; the reads the compiler couldn't type are
        // mostly of boxed or number arrays, so those two are read here and only the other kinds call out
        if (element_index(parts, key, &i)) {
            rt_value element = t->elements == RT_SLOT_BOXED   ? ((const rt_value*)parts->arr)[i]
                               : t->elements == RT_SLOT_NUMBER ? RT_NUM_BITS(((const int32_t*)parts->arr)[i])
                                                               : element_load(t->elements, parts, i);
            if (element.tag != RT_NIL) return element;
        }
    }
    return rt_get(obj, RT_NUM_BITS(key));
}

// the table an element read the compiler typed reads, checked: a wrong proof would read the elements as another kind


static rt_table* typed_table(rt_value obj, rt_slot_kind elements);
static rt_slot_kind handle_kind(rt_tag tag);

// the table an element read the compiler typed reads, checked: a wrong proof would read the elements as another kind
static const rt_table_parts* typed_parts(rt_value obj, rt_slot_kind elements) {
    return table_read_parts(typed_table(obj, elements));
}

rt_value rt_get_element_boxed(rt_value obj, int32_t key) {
    if (rt_is_table(obj)) {
        const rt_table_parts* parts = typed_parts(obj, RT_SLOT_BOXED);
        uint16_t i;
        if (element_index(parts, key, &i)) {
            rt_value element = ((const rt_value*)parts->arr)[i];
            if (element.tag != RT_NIL) return element;
        }
    }
    return rt_get(obj, RT_NUM_BITS(key));
}

rt_value rt_get_element_number(rt_value obj, int32_t key) {
    if (rt_is_table(obj)) {
        const rt_table_parts* parts = typed_parts(obj, RT_SLOT_NUMBER);
        uint16_t i;
        // a number array holds no nil, so an element within it is present
        if (element_index(parts, key, &i)) return RT_NUM_BITS(((const int32_t*)parts->arr)[i]);
    }
    return rt_get(obj, RT_NUM_BITS(key));
}

rt_value rt_get_element_handle(rt_value obj, int32_t key, rt_tag tag) {
    if (rt_is_table(obj)) {
        const rt_table_parts* parts = typed_parts(obj, handle_kind(tag));
        uint16_t i;
        if (element_index(parts, key, &i)) {
            uint16_t handle = ((const uint16_t*)parts->arr)[i];
            if (handle) return (rt_value){.tag = tag, .idx = handle - 1u};
        }
    }
    return rt_get(obj, RT_NUM_BITS(key));
}

rt_value rt_get_element_truth(rt_value obj, int32_t key) {
    if (rt_is_table(obj)) {
        const rt_table_parts* parts = typed_parts(obj, RT_SLOT_TRUTH);
        uint16_t i;
        if (element_index(parts, key, &i)) {
            uint8_t truth = ((const uint8_t*)parts->arr)[i];
            if (truth) return (rt_value){.tag = RT_BOOL, .b = truth - 1u};
        }
    }
    return rt_get(obj, RT_NUM_BITS(key));
}

static rt_table* typed_table(rt_value obj, rt_slot_kind elements) {
    rt_table* t = tab(obj);
    if (t->elements != elements) rt_error("element access to an array of another kind");
    return t;
}

// A write of a value of an array's kind, not nil, one past the array part's last element, as rt_rawset appends it,
// when the array has room for it; false, with nothing done, when it must grow first, which rt_rawset does. A key one
// past the array can't be in the hash part, but those after it there continue the sequence once it is written.
static inline __attribute__((always_inline)) bool append_element(rt_table* t, rt_slot_kind kind, rt_value value) {
    const rt_table_parts* read = table_read_parts(t);
    if (read->arr_len >= read->arr_cap) return false;
    rt_table_parts* parts = table_write_parts(t);
    uint16_t i = parts->arr_len++;
    switch (kind) {
        case RT_SLOT_BOXED:
            field_incref(value);
            ((rt_value*)parts->arr)[i] = value;
            break;
        case RT_SLOT_NUMBER:
            ((int32_t*)parts->arr)[i] = value.num.bits;
            break;
        case RT_SLOT_TRUTH:
            ((uint8_t*)parts->arr)[i] = rt_shape_truth(value);
            break;
        default:
            ((uint16_t*)parts->arr)[i] = rt_shape_handle(value, handle_tags[kind]);
            field_incref(value);
            break;
    }
    if (parts->hash_cap) array_absorb_from_hash(t);
    return true;
}

// t[key] = value appends when key is one past the array part and no metatable could take the write instead
static inline bool appends_at(const rt_table* t, int32_t key) {
    return t->meta == 0 && key > 0 && (key & 0xFFFF) == 0 && ((uint32_t)key >> 16) == table_read_parts(t)->arr_len + 1u;
}

void rt_set_element_boxed(rt_value obj, int32_t key, rt_value value) {
    if (rt_is_table(obj) && value.tag != RT_NIL) {
        rt_table* t = typed_table(obj, RT_SLOT_BOXED);
        rt_table_parts* parts = table_write_parts(t);
        uint16_t i;
        if (element_index(parts, key, &i) && ((rt_value*)parts->arr)[i].tag != RT_NIL) {
            rt_value old = ((rt_value*)parts->arr)[i];
            field_incref(value);
            ((rt_value*)parts->arr)[i] = value;
            field_decref(old);
            return;
        }
        if (appends_at(t, key) && append_element(t, RT_SLOT_BOXED, value)) return;
    }
    rt_setindex(obj, RT_NUM_BITS(key), value);
}

void rt_set_element_number(rt_value obj, int32_t key, int32_t bits) {
    if (rt_is_table(obj)) {
        rt_table* t = typed_table(obj, RT_SLOT_NUMBER);
        rt_table_parts* parts = table_write_parts(t);
        uint16_t i;
        // a number array holds no nil, so every element within it is present
        if (element_index(parts, key, &i)) {
            ((int32_t*)parts->arr)[i] = bits;
            return;
        }
        if (appends_at(t, key) && append_element(t, RT_SLOT_NUMBER, RT_NUM_BITS(bits))) return;
    }
    rt_setindex(obj, RT_NUM_BITS(key), RT_NUM_BITS(bits));
}

void rt_set_element_handle(rt_value obj, int32_t key, rt_tag tag, rt_value value) {
    if (rt_is_table(obj) && value.tag != RT_NIL) {
        rt_slot_kind kind = handle_kind(tag);
        rt_table* t = typed_table(obj, kind);
        rt_table_parts* parts = table_write_parts(t);
        uint16_t i;
        if (element_index(parts, key, &i) && ((uint16_t*)parts->arr)[i]) {
            uint16_t* slot = &((uint16_t*)parts->arr)[i];
            rt_value old = {.tag = tag, .idx = *slot - 1u};
            *slot = rt_shape_handle(value, tag);
            field_incref(value);
            field_decref(old);
            return;
        }
        if (appends_at(t, key) && append_element(t, kind, value)) return;
    }
    rt_setindex(obj, RT_NUM_BITS(key), value);
}

void rt_set_element_truth(rt_value obj, int32_t key, rt_value value) {
    if (rt_is_table(obj) && value.tag != RT_NIL) {
        rt_table* t = typed_table(obj, RT_SLOT_TRUTH);
        rt_table_parts* parts = table_write_parts(t);
        uint16_t i;
        if (element_index(parts, key, &i) && ((uint8_t*)parts->arr)[i]) {
            ((uint8_t*)parts->arr)[i] = rt_shape_truth(value);
            return;
        }
        if (appends_at(t, key) && append_element(t, RT_SLOT_TRUTH, value)) return;
    }
    rt_setindex(obj, RT_NUM_BITS(key), value);
}

// add(t, v) is raw in pico-8, so no __newindex takes it. A nil v adds nothing, as nothing is at that key to clear, and
// a nil t is quietly ignored, as rt_std_add does; growing the array is left to it.
void rt_append_boxed(rt_value t, rt_value value) {
    if (t.tag == RT_NIL || value.tag == RT_NIL) return;
    if (!append_element(typed_table(t, RT_SLOT_BOXED), RT_SLOT_BOXED, value)) (void)rt_std_add(t, value);
}

void rt_append_number(rt_value t, int32_t bits) {
    if (t.tag == RT_NIL) return;
    if (!append_element(typed_table(t, RT_SLOT_NUMBER), RT_SLOT_NUMBER, RT_NUM_BITS(bits))) (void)rt_std_add(t, RT_NUM_BITS(bits));
}

void rt_append_handle(rt_value t, rt_tag tag, rt_value value) {
    if (t.tag == RT_NIL || value.tag == RT_NIL) return;
    rt_slot_kind kind = handle_kind(tag);
    if (!append_element(typed_table(t, kind), kind, value)) (void)rt_std_add(t, value);
}

void rt_append_truth(rt_value t, rt_value value) {
    if (t.tag == RT_NIL || value.tag == RT_NIL) return;
    if (!append_element(typed_table(t, RT_SLOT_TRUTH), RT_SLOT_TRUTH, value)) (void)rt_std_add(t, value);
}

// t[i] for an all() step over an array of a kind every caller passes as a constant, so only its case is compiled
static inline __attribute__((always_inline)) rt_value all_element(rt_table* table, int16_t i, rt_slot_kind kind) {
    const rt_table_parts* parts = table_read_parts(table);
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
        default: {
            uint16_t handle = ((const uint16_t*)parts->arr)[i - 1];
            return handle ? (rt_value){.tag = handle_tags[kind], .idx = handle - 1u} : RT_NIL_V;
        }
    }
}

// rt_all_next_borrowed and rt_all_next, reading elements as all_element does
static inline __attribute__((always_inline)) rt_value all_next_borrowed_of(rt_value t, int32_t* cursor, rt_slot_kind kind) {
    if (t.tag == RT_NIL) return RT_NIL_V;
    rt_table* table = typed_table(t, kind);
    int16_t i = (int16_t)*cursor;
    rt_value next = all_element(table, i, kind);
    while (next.tag == RT_NIL && i <= table_read_parts(table)->arr_len) {
        i++;
        next = all_element(table, i, kind);
    }
    *cursor = i + 1;
    return next;
}

static inline __attribute__((always_inline)) rt_value all_next_of(rt_value t, int32_t* cursor, rt_value* last, rt_slot_kind kind) {
    if (t.tag == RT_NIL) return RT_NIL_V;
    int16_t i = (int16_t)*cursor;
    rt_table* table = typed_table(t, kind);
    rt_value cur = all_element(table, i, kind);
    if (key_eq(cur, *last)) {
        i++;
    } else {
        rt_incref(cur);
        bool equal = rt_eq(cur, *last);
        rt_decref(cur);
        if (equal) i++;
    }
    // __eq can run anything, the table's kind changing included
    table = typed_table(t, kind);
    uint16_t len = table_read_parts(table)->arr_len;
    rt_value next = all_element(table, i, kind);
    while (next.tag == RT_NIL && i <= len) {
        i++;
        next = all_element(table, i, kind);
    }
    rt_incref(next);
    rt_move(last, next);
    rt_incref(next);
    *cursor = i;
    return next;
}

rt_value rt_all_next_borrowed_boxed(rt_value t, int32_t* cursor) {
    return all_next_borrowed_of(t, cursor, RT_SLOT_BOXED);
}

rt_value rt_all_next_borrowed_number(rt_value t, int32_t* cursor) {
    return all_next_borrowed_of(t, cursor, RT_SLOT_NUMBER);
}

rt_value rt_all_next_borrowed_truth(rt_value t, int32_t* cursor) {
    return all_next_borrowed_of(t, cursor, RT_SLOT_TRUTH);
}

rt_value rt_all_next_borrowed_handle(rt_value t, int32_t* cursor, rt_tag tag) {
    switch (tag) {
        case RT_STR: return all_next_borrowed_of(t, cursor, RT_SLOT_STRING);
        case RT_TAB: return all_next_borrowed_of(t, cursor, RT_SLOT_TABLE);
        default: return all_next_borrowed_of(t, cursor, RT_SLOT_FUNCTION);
    }
}

rt_value rt_all_next_boxed(rt_value t, int32_t* cursor, rt_value* last) {
    return all_next_of(t, cursor, last, RT_SLOT_BOXED);
}

rt_value rt_all_next_number(rt_value t, int32_t* cursor, rt_value* last) {
    return all_next_of(t, cursor, last, RT_SLOT_NUMBER);
}

rt_value rt_all_next_truth(rt_value t, int32_t* cursor, rt_value* last) {
    return all_next_of(t, cursor, last, RT_SLOT_TRUTH);
}

rt_value rt_all_next_handle(rt_value t, int32_t* cursor, rt_value* last, rt_tag tag) {
    switch (tag) {
        case RT_STR: return all_next_of(t, cursor, last, RT_SLOT_STRING);
        case RT_TAB: return all_next_of(t, cursor, last, RT_SLOT_TABLE);
        default: return all_next_of(t, cursor, last, RT_SLOT_FUNCTION);
    }
}

bool rt_array_values(rt_value tv, int16_t first, int16_t last, rt_value* out) {
    const rt_table* t = tab(tv);
    const rt_table_parts* parts = table_read_parts(t);
    if (first < 1 || last > parts->arr_len) return false;
    // the kind is the table's, so one loop per kind rather than a kind test per element
    switch (t->elements) {
        case RT_SLOT_BOXED:
            memcpy(out, &((const rt_value*)parts->arr)[first - 1], (last - first + 1) * sizeof(rt_value));
            break;
        case RT_SLOT_NUMBER:
            for (int16_t i = first; i <= last; i++) out[i - first] = RT_NUM_BITS(((const int32_t*)parts->arr)[i - 1]);
            break;
        default:
            for (int16_t i = first; i <= last; i++) out[i - first] = element_load(t->elements, parts, i - 1);
            break;
    }
    return true;
}

void rt_array_remove(rt_value tv, uint16_t at) {
    rt_table* t = tab(tv);
    rt_table_parts* parts = table_write_parts(t);
    if (at < 1 || at > parts->arr_len) rt_error("array removal outside the array part");
    field_decref(element_load(t->elements, parts, at - 1));
    size_t size = element_size(t->elements);
    uint8_t* arr = parts->arr;
    memmove(arr + (at - 1) * size, arr + at * size, (parts->arr_len - at) * size);
    // the last element moved down, so dropping it needs no release; nils it uncovers at the end go too
    parts->arr_len--;
    while (parts->arr_len > 0 && element_load(t->elements, parts, parts->arr_len - 1).tag == RT_NIL) parts->arr_len--;
}

void rt_set_num(rt_value obj, int32_t key, rt_value value) {
    // a nil shrinks the array when it lands at its end, which the full write does
    if (rt_is_table(obj) && value.tag != RT_NIL) {
        rt_table* t = tab(obj);
        // a present element never asks __newindex
        if (present_element(t, key).tag != RT_NIL) {
            element_store(t->elements, table_write_parts(t), ((uint32_t)key >> 16) - 1, value);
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
            rt_value handler = metamethod(obj, "__index", &mm_index);
            if (handler.tag == RT_NIL) {
                rt_store(out, RT_NIL_V);
                return;
            }
            if (handler.tag == RT_FUN) {
                call_binary_mm(out, handler, obj, key);
                return;
            }
            obj = handler;
            continue;
        }
        if (obj.tag == RT_STR) {
            string_index(out, obj, key);
            return;
        }
        rt_error("attempt to index a %s value", rt_typename(obj));
    }
    rt_error("loop in gettable");
}

// What a site's cache finds in a table: the values of a shaped table whose layout it names, or a hash entry.
typedef struct {
    rt_value* values;
    rt_value* entry;
} cached;

static slot_place cached_place(const rt_icache* ic) {
    rt_slot_kind kind = ic->slot >> 8;
    return kind == RT_SLOT_BOXED ? (slot_place){RT_SLOT_BOXED, 0, ic->slot} : (slot_place){kind, ic->slot & 0xFF, ic->offset};
}

// where `key` lives, if the site's cache still points at it
static cached icache_hit(rt_value obj, rt_value key, const rt_icache* ic) {
    if (obj.tag == RT_LOCAL_TAB) {
        rt_table* t = &obj.local->header;
        if (ic->cap > 0x8000) {
            bool same = t->kind == TABLE_SHAPED && t->shaped.layout->id == ic->cap;
            return (cached){same ? storage_fields(obj.local) : NULL, NULL};
        }
        const rt_table_parts* parts = table_read_parts(t);
        if (ic->cap == 0 || parts->hash_cap != ic->cap) return (cached){NULL, NULL};
        rt_entry* e = &parts->hash[ic->slot];
        return (cached){NULL, key_eq(e->key, key) ? &e->value : NULL};
    }
    uint16_t idx = obj.idx;
    // a shaped hit never touches the table struct
    if (ic->cap > 0x8000) return (cached){table_shape[idx] == ic->cap ? table_fields[idx] : NULL, NULL};
    rt_table* t = tables.items[idx];
    const rt_table_parts* parts = table_read_parts(t);
    if (ic->cap == 0 || parts->hash_cap != ic->cap) return (cached){NULL, NULL};
    rt_entry* e = &parts->hash[ic->slot];
    return (cached){NULL, key_eq(e->key, key) ? &e->value : NULL};
}

// a miss costs the one lookup an uncached access would make, and teaches the site where the key was
static cached icache_find(rt_table* t, rt_value key, rt_icache* ic) {
    const rt_table_parts* parts = table_read_parts(t);
    uint16_t field = shape_find(table_layout(t), key);
    if (field != UINT16_MAX) {
        slot_place place = place_of(table_layout(t), field);
        ic->cap = table_layout(t)->id;
        ic->slot = place.kind == RT_SLOT_BOXED ? field : (uint16_t)(place.kind << 8 | place.bit);
        ic->offset = place.offset;
        return (cached){table_values(t), NULL};
    }
    rt_entry* e = parts->hash_cap ? hash_find(t, key) : NULL;
    if (e == NULL || e->value.tag == RT_NIL) return (cached){NULL, NULL};
    ic->cap = parts->hash_cap;
    ic->slot = e - parts->hash;
    return (cached){NULL, &e->value};
}

// inlined into rt_get_site: a call level costs every field access a windowed call and return
static inline __attribute__((always_inline)) rt_value get_cached(rt_value obj, rt_value key, rt_icache* ic) {
    if (rt_is_table(obj)) {
        cached found = icache_hit(obj, key, ic);
        if (found.values == NULL && found.entry == NULL) found = icache_find(tab(obj), key, ic);
        rt_value value = found.values ? slot_load(found.values, cached_place(ic)) : found.entry ? *found.entry : RT_NIL_V;
        if (value.tag != RT_NIL) return value;
    }
    // absent keys, __index and everything that isn't a table
    return rt_get(obj, key);
}

// inlined into rt_setindex_site
static inline __attribute__((always_inline)) void set_cached(rt_value obj, rt_value key, rt_value value, rt_icache* ic) {
    if (rt_is_table(obj)) {
        cached found = icache_hit(obj, key, ic);
        if (found.values == NULL && found.entry == NULL) found = icache_find(tab(obj), key, ic);
        // a present key never involves __newindex
        if (found.values != NULL && slot_load(found.values, cached_place(ic)).tag != RT_NIL) {
            slot_store(tab(obj), found.values, cached_place(ic), value);
            return;
        }
        if (found.entry != NULL && found.entry->tag != RT_NIL) {
            rt_store(found.entry, value);
            mark_release(&table_write_parts(tab(obj))->release_slots, ic->slot, key, value);
            return;
        }
    }
    rt_setindex(obj, key, value);
}

// the running cart's sites, registered by its run_main
static rt_icache* site_caches;

void rt_register_sites(rt_icache* sites) {
    site_caches = sites;
}

rt_value rt_get_field(rt_value obj, const rt_layout* layout, uint8_t slot) {
    // the compiler's proof is checked: a wrong one would read another table's memory
    if (!rt_is_table(obj)) rt_error("field read from a non-table value");
    if (slot >= layout->boxed) rt_error("boxed read of an unboxed field");
    rt_value value;
    if (obj.tag == RT_LOCAL_TAB) {
        const rt_table* t = &obj.local->header;
        if (t->kind != TABLE_SHAPED || t->shaped.layout->id != layout->id) rt_error("field read from a table of another shape");
        value = storage_fields(obj.local)[slot];
    } else {
        if (table_shape[obj.idx] != layout->id) rt_error("field read from a table of another shape");
        value = table_fields[obj.idx][slot];
    }
    // a nil field asks __index like any other read
    return value.tag != RT_NIL ? value : rt_get(obj, RT_STR_V(layout->keys[slot]));
}

void rt_set_field(rt_value obj, const rt_layout* layout, uint8_t slot, rt_value value) {
    if (!rt_is_table(obj)) rt_error("field write to a non-table value");
    if (slot >= layout->boxed) rt_error("boxed write of an unboxed field");
    rt_value* field;
    if (obj.tag == RT_LOCAL_TAB) {
        const rt_table* t = &obj.local->header;
        if (t->kind != TABLE_SHAPED || t->shaped.layout->id != layout->id) rt_error("field write to a table of another shape");
        field = &storage_fields(obj.local)[slot];
    } else {
        if (table_shape[obj.idx] != layout->id) rt_error("field write to a table of another shape");
        field = &table_fields[obj.idx][slot];
    }
    rt_table* t = tab(obj);
    // an absent key asks __newindex like any other write; without a metatable there is none to ask
    if (field->tag == RT_NIL && t->meta) {
        rt_setindex(obj, RT_STR_V(layout->keys[slot]), value);
        return;
    }
    rt_store(field, value);
    mark_release(&t->shaped.release_slots, slot, RT_NIL_V, value);
}

// the compiler's proof is checked as rt_get_field checks it
static inline rt_value* unboxed_values(rt_value obj, const rt_layout* layout) {
    if (obj.tag == RT_LOCAL_TAB) {
        const rt_table* t = &obj.local->header;
        if (t->kind != TABLE_SHAPED || t->shaped.layout->id != layout->id) rt_error("unboxed field access to a table of another shape");
        return storage_fields(obj.local);
    }
    if (obj.tag != RT_TAB) rt_error("unboxed field access to a %s value", rt_typename(obj));
    if (table_shape[obj.idx] != layout->id) rt_error("unboxed field access to a table of another shape");
    return table_fields[obj.idx];
}

// an absent field asks __index like any other read; without a metatable there is none to ask
static rt_value absent_read(rt_value obj, const rt_layout* layout, uint8_t slot) {
    if (!tab(obj)->meta) return RT_NIL_V;
    return rt_get(obj, RT_STR_V(layout->keys[slot]));
}

// and an absent one written asks __newindex
static void unboxed_write(rt_value obj, const rt_layout* layout, uint8_t slot, slot_place place, rt_value value) {
    rt_value* values = unboxed_values(obj, layout);
    if (tab(obj)->meta && slot_load(values, place).tag == RT_NIL) {
        rt_setindex(obj, RT_STR_V(layout->keys[slot]), value);
        return;
    }
    slot_store(tab(obj), values, place, value);
}

int32_t rt_get_number(rt_value t, const rt_layout* layout, uint16_t offset) {
    return RT_SLOT(unboxed_values(t, layout), int32_t, offset);
}

void rt_set_number(rt_value t, const rt_layout* layout, uint16_t offset, int32_t bits) {
    RT_SLOT(unboxed_values(t, layout), int32_t, offset) = bits;
}

rt_value rt_get_maybe_number(rt_value t, const rt_layout* layout, uint8_t slot, uint16_t offset, uint8_t bit) {
    rt_value* values = unboxed_values(t, layout);
    if (RT_PRESENCE(values, offset, bit) >> (bit % 32u) & 1) return RT_NUM_BITS(RT_SLOT(values, int32_t, offset));
    return absent_read(t, layout, slot);
}

void rt_set_maybe_number(rt_value t, const rt_layout* layout, uint8_t slot, uint16_t offset, uint8_t bit, rt_value value) {
    unboxed_write(t, layout, slot, (slot_place){RT_SLOT_MAYBE_NUMBER, bit, offset}, value);
}

void rt_set_maybe_number_bits(rt_value t, const rt_layout* layout, uint8_t slot, uint16_t offset, uint8_t bit, int32_t bits) {
    rt_value* values = unboxed_values(t, layout);
    uint32_t* presence = &RT_PRESENCE(values, offset, bit);
    uint32_t mask = 1u << (bit % 32u);
    // writing over an absent field asks __newindex, as any write does
    if (!(*presence & mask) && tab(t)->meta) {
        rt_setindex(t, RT_STR_V(layout->keys[slot]), RT_NUM_BITS(bits));
        return;
    }
    RT_SLOT(values, int32_t, offset) = bits;
    *presence |= mask;
}

static rt_slot_kind handle_kind(rt_tag tag) {
    return tag == RT_STR ? RT_SLOT_STRING : tag == RT_TAB ? RT_SLOT_TABLE : RT_SLOT_FUNCTION;
}

rt_value rt_get_handle(rt_value t, const rt_layout* layout, uint8_t slot, uint16_t offset, rt_tag tag) {
    uint16_t handle = RT_SLOT(unboxed_values(t, layout), uint16_t, offset);
    if (handle) return (rt_value){.tag = tag, .idx = handle - 1u};
    return absent_read(t, layout, slot);
}

void rt_set_handle(rt_value t, const rt_layout* layout, uint8_t slot, uint16_t offset, rt_tag tag, rt_value value) {
    unboxed_write(t, layout, slot, (slot_place){handle_kind(tag), 0, offset}, value);
}

rt_value rt_get_truth(rt_value t, const rt_layout* layout, uint8_t slot, uint16_t offset) {
    uint8_t truth = RT_SLOT(unboxed_values(t, layout), uint8_t, offset);
    if (truth) return (rt_value){.tag = RT_BOOL, .b = truth - 1u};
    return absent_read(t, layout, slot);
}

void rt_set_truth(rt_value t, const rt_layout* layout, uint8_t slot, uint16_t offset, rt_value value) {
    unboxed_write(t, layout, slot, (slot_place){RT_SLOT_TRUTH, 0, offset}, value);
}

rt_value rt_get_site(rt_value obj, uint16_t site) {
    rt_icache* ic = &site_caches[site];
    return get_cached(obj, RT_STR_V(ic->key), ic);
}

void rt_setindex_site(rt_value obj, uint16_t site, rt_value value) {
    rt_icache* ic = &site_caches[site];
    set_cached(obj, RT_STR_V(ic->key), value, ic);
}

void rt_setindex(rt_value obj, rt_value key, rt_value value) {
    // bounded, so a metatable cycle errors instead of overflowing the stack
    for (uint8_t depth = 0; depth < 100; depth++) {
        if (!rt_is_table(obj)) rt_error("attempt to index a %s value", rt_typename(obj));
        rt_value handler = metamethod(obj, "__newindex", &mm_newindex);
        if (handler.tag == RT_NIL || rawget_borrowed(tab(obj), key).tag != RT_NIL) {
            rt_rawset(obj, key, value);
            return;
        }
        if (handler.tag == RT_FUN) {
            rt_value args[3] = {obj, key, value};
            call_mm(NULL, 0, handler, args, 3);
            return;
        }
        obj = handler;
    }
    rt_error("loop in settable");
}

_Noreturn void rt_arith_fail(uint32_t tag) {
    rt_error("attempt to perform arithmetic on a %s value", rt_typename((rt_value){.tag = tag}));
}

fix32_t rt_tonumber_arith_slow(rt_value v) {
    fix32_t n;
    if (coerce_number(v, &n)) return n;
    rt_error("attempt to perform arithmetic on a %s value", rt_typename(v));
}

fix32_t rt_for_number_slow(rt_value v, const char* what) {
    fix32_t n;
    if (coerce_number(v, &n)) return n;
    rt_error("'for' %s must be a number", what);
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
    const char* name;
    uint16_t* cache;
    switch (op) {
        case '+': name = "__add"; cache = &mm_add; break;
        case '-': name = "__sub"; cache = &mm_sub; break;
        case '*': name = "__mul"; cache = &mm_mul; break;
        case '/': name = "__div"; cache = &mm_div; break;
        case '\\': name = "__idiv"; cache = &mm_idiv; break;
        case '%': name = "__mod"; cache = &mm_mod; break;
        case '^': name = "__pow"; cache = &mm_pow; break;
        default: rt_error("unknown arithmetic operator '%c'", op);
    }
    rt_value handler = metamethod(a, name, cache);
    if (handler.tag == RT_NIL) handler = metamethod(b, name, cache);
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
    rt_value handler = metamethod(a, "__unm", &mm_unm);
    if (handler.tag == RT_NIL) rt_tonumber_arith(a);
    call_binary_mm(out, handler, a, a);
}

void rt_len(rt_value* out, rt_value a) {
    if (a.tag == RT_STR) {
        rt_move(out, RT_INT(rt_str_len(a)));
        return;
    }
    if (rt_is_table(a)) {
        rt_value handler = metamethod(a, "__len", &mm_len);
        if (handler.tag != RT_NIL) {
            call_binary_mm(out, handler, a, RT_NIL_V);
            return;
        }
        rt_move(out, RT_INT(rt_rawlen(a)));
        return;
    }
    rt_error("attempt to get length of a %s value", rt_typename(a));
}

bool rt_iteration_mm(rt_value* out, uint8_t nout, rt_value t, rt_iteration kind) {
    rt_value handler = kind == RT_ITERATE_PAIRS ? metamethod(t, "__pairs", &mm_pairs) : metamethod(t, "__ipairs", &mm_ipairs);
    if (handler.tag == RT_NIL) return false;
    rt_value results[3] = {RT_NIL_V, RT_NIL_V, RT_NIL_V};
    call_mm(results, 3, handler, &t, 1);
    rt_return(out, nout, results, 3);
    for (uint8_t i = 0; i < 3; i++) rt_release(&results[i]);
    return true;
}

void rt_bitop(rt_value* out, char op, rt_value a, rt_value b) {
    rt_move(out, RT_NUM_BITS(rt_bitop_value(op, a, b)));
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
    if (v.tag == RT_STR) {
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
    if (s.tag != RT_STR) rt_error("a string local was given a %s", rt_typename(s));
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
        if (joined.len > 0 || i > 0) {
            rt_move(&acc, rt_str_new(builder_bytes(&joined), joined.len));
        } else {
            rt_store(&acc, parts[0]);
            i = 1;
            if (i >= n) break;
        }
        for (; i < n; i++) {
            if (!rt_is_table(acc) && !rt_is_table(parts[i]) && acc.tag != RT_FUN) {
                rt_value pair[2] = {acc, parts[i]};
                rt_value joined = RT_NIL_V;
                rt_concat(&joined, pair, 2);
                rt_move(&acc, joined);
                continue;
            }
            rt_value handler = metamethod(acc, "__concat", &mm_concat);
            if (handler.tag == RT_NIL) handler = metamethod(parts[i], "__concat", &mm_concat);
            if (handler.tag == RT_NIL) {
                rt_error("attempt to concatenate a %s value", rt_typename(rt_is_table(acc) ? acc : parts[i]));
            }
            rt_value result = RT_NIL_V;
            call_binary_mm(&result, handler, acc, parts[i]);
            rt_move(&acc, result);
        }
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
        if (parts[i].tag != RT_STR) return tonum_joined_built(parts, n);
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
    rt_value handler = metamethod(a, "__eq", &mm_eq);
    if (handler.tag == RT_NIL) handler = metamethod(b, "__eq", &mm_eq);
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

static bool compare_mm(rt_value a, rt_value b, const char* name, uint16_t* cache) {
    rt_value handler = metamethod(a, name, cache);
    if (handler.tag == RT_NIL) handler = metamethod(b, name, cache);
    if (handler.tag == RT_NIL) rt_error("attempt to compare %s with %s", rt_typename(a), rt_typename(b));
    rt_value result = RT_NIL_V;
    call_binary_mm(&result, handler, a, b);
    bool r = rt_truthy(result);
    rt_release(&result);
    return r;
}

bool rt_lt(rt_value a, rt_value b) {
    if (a.tag == RT_NUM && b.tag == RT_NUM) return a.num.bits < b.num.bits;
    if (a.tag == RT_STR && b.tag == RT_STR) return str_compare(a, b) < 0;
    return compare_mm(a, b, "__lt", &mm_lt);
}

bool rt_le(rt_value a, rt_value b) {
    if (a.tag == RT_NUM && b.tag == RT_NUM) return a.num.bits <= b.num.bits;
    if (a.tag == RT_STR && b.tag == RT_STR) return str_compare(a, b) <= 0;
    return compare_mm(a, b, "__le", &mm_le);
}

void rt_tostring(rt_value* out, rt_value v) {
    char buf[32];
    switch (v.tag) {
        case RT_STR:
            rt_store(out, v);
            return;
        case RT_NUM:
            print_fix32(v.num, buf);
            break;
        case RT_NIL:
            strcpy(buf, "nil");
            break;
        case RT_BOOL:
            strcpy(buf, v.b ? "true" : "false");
            break;
        case RT_LOCAL_TAB:
            rt_address_shown();
            snprintf(buf, sizeof(buf), "table: 0x%08x", (unsigned)(uintptr_t)v.local);
            break;
        case RT_TAB:
            rt_address_shown();
            snprintf(buf, sizeof(buf), "table: 0x%08x", (unsigned)v.idx);
            break;
        case RT_FUN:
            rt_address_shown();
            snprintf(buf, sizeof(buf), "function: 0x%08x", (unsigned)v.idx);
            break;
        case RT_THREAD:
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
uint8_t rt_debug_hot_external(void) {
    const void* hot[] = {table_refs, table_shape, table_fields, strs, strings_owned, intern, tables.items,
                         closures.items, boxes.items, tables.slots.used, string_slots.used};
    uint8_t external = 0;
    for (size_t i = 0; i < sizeof(hot) / sizeof(hot[0]); i++) external += hot[i] != NULL && esp_ptr_external_ram(hot[i]);
    return external;
}

// how many live tables keep their struct and fields in internal RAM, which malloc gives small blocks while it can
uint16_t rt_debug_tables_internal(void) {
    uint16_t internal = 0;
    for (uint16_t i = 0; i < tables.slots.cap; i++) {
        if (!(tables.slots.used[i / 32] >> (i % 32) & 1) || tables.items[i] == NULL) continue;
        internal += !esp_ptr_external_ram(tables.items[i]);
    }
    return internal;
}

// prints each pool class's free blocks by placement, and the live tables by kind and placement: what decides
// which tables a cart reads from PSRAM
void rt_debug_pool(void) {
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
        live[t->kind == TABLE_SHAPED][esp_ptr_external_ram(t)]++;
    }
    printf("tables: shaped internal %lu, psram %lu; other internal %lu, psram %lu\n", (unsigned long)live[1][0],
           (unsigned long)live[1][1], (unsigned long)live[0][0], (unsigned long)live[0][1]);
}
#endif

void rt_debug_heap_use(void) {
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
}

uint16_t rt_debug_tables_used(void) {
    return tables.slots.live;
}

uint16_t rt_debug_strings_used(void) {
    // the one-byte strings come with the table, whatever the cart does
    return string_slots.live == 0 ? 0 : string_slots.live - RT_CHAR_STRS;
}

uint16_t rt_debug_closures_used(void) {
    uint16_t n = 0;
    for (uint16_t i = 0; i < closures.slots.cap; i++) {
        rt_closure* c = closures.items[i];
        if ((closures.slots.used[i / 32] & (1u << (i % 32))) && c->refs != PINNED) n++;
    }
    return n;
}

uint16_t rt_debug_max_refcount(void) {
    uint16_t max = 0;
    for (uint16_t i = 0; i < string_slots.cap; i++) {
        if ((string_slots.used[i / 32] & (1u << (i % 32))) && strs[i].refs != PINNED && strs[i].refs > max) max = strs[i].refs;
    }
    for (uint16_t i = 0; i < tables.slots.cap; i++) {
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
    switch (v.tag) {
        case RT_NUM: print_fix32(v.num, buf); return;
        case RT_NIL: strcpy(buf, "[nil]"); return;
        case RT_BOOL: strcpy(buf, v.b ? "true" : "false"); return;
        case RT_LOCAL_TAB:
        case RT_TAB: strcpy(buf, "[table]"); return;
        case RT_FUN: strcpy(buf, "[function]"); return;
        case RT_THREAD: strcpy(buf, "[thread]"); return;
        case RT_STR: break;
    }
    rt_error("no tostr text for a %s value", rt_typename(v));
}

void rt_print_value(rt_value v) {
    if (v.tag == RT_STR) {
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
static void arena_clear(arena* a, void (*release)(void* item)) {
    for (uint16_t i = 0; i < a->slots.cap; i++) {
        if (a->slots.used[i / 32] & (1u << (i % 32))) release(a->items[i]);
    }
    free(a->items);
    a->items = NULL;
    slots_reset(&a->slots);
}

static void release_table(void* item) {
    rt_table* t = item;
    const rt_table_parts* parts = table_read_parts(t);
    // straight to the heap: the pools are emptied too
    free(parts->arr);
    free(parts->hash);
    if (t->kind == TABLE_SHAPED) free(t->shaped.extra);
    if (table_owns_block(t)) free(t);
}

static void release_coroutine(void* item) {
    rt_co* co = item;
    for (uint16_t i = 0; i < co->depth; i++) free(co->frames[i]);
    free(co->frames);
    free(co->transfer);
    free(co);
}

void rt_reset(void) {
    arena_reset();
    while (local_parts) {
        rt_local_parts* extra = local_parts;
        local_parts = extra->next;
        free(extra->parts.arr);
        free(extra->parts.hash);
        free(extra);
    }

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
    free(table_fields);
    table_refs = table_shape = NULL;
    table_fields = NULL;
    table_hot_cap = 0;
    for (uint16_t i = 0; i < table_chunk_count; i++) free(table_chunks[i]);
    free(table_chunks);
    table_chunks = NULL;
    table_chunk_count = 0;
    cart_strs = 0;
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
    site_caches = NULL;
    memset(borrow_ring, 0, sizeof(borrow_ring));
    borrow_next = 0;
    co_current = NULL;
    co_pending_resumable = false;
    // the metamethod names were interned strings
    mm_index = mm_newindex = mm_add = mm_sub = mm_mul = mm_div = mm_mod = mm_pow = mm_idiv = mm_unm = 0;
    mm_len = mm_concat = mm_eq = mm_lt = mm_le = mm_call = mm_pairs = mm_ipairs = 0;
    memset(type_names, 0, sizeof(type_names));
    rt_builtins_reset();
}
