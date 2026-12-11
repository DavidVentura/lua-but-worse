#ifndef RT_H
#define RT_H
// Runtime for carts compiled by lbw.
//
// Ownership: every rt_value slot owns a reference to its value. Functions read their inputs as borrowed
// references and write results through `out` pointers: a new reference is taken on the result before the
// destination's previous value is released, so `x = x.child` style aliasing is safe.
#include <stdbool.h>
#include <stdint.h>
#include "../fix32.h"

// The ESP firmware keeps the runtime in IRAM, which is small, as every table access, call and refcount of a cart runs
// through it. What a cart runs at most a few times a frame (setting up and tearing down, errors, debugging, kind
// checks, switching coroutines, positions past 32767) is RT_COLD: it goes in a section that the firmware's linker
// fragment (picopico's esp/linker.lf) places in flash. Each function has a section of its own, as -ffunction-sections
// gives, so the linker can still drop the unused ones.
#ifdef ESP_PLATFORM
#define RT_COLD_SECTION(n) __attribute__((section(".rt_cold." #n)))
#define RT_COLD_NUMBERED(n) RT_COLD_SECTION(n)
#define RT_COLD RT_COLD_NUMBERED(__COUNTER__)
#else
#define RT_COLD
#endif

// What a value is, the low bits of its tag
typedef enum {
    RT_TYPE_NIL = 0,
    RT_TYPE_BOOL,
    RT_TYPE_NUM,
    RT_TYPE_THREAD,
    RT_TYPE_STR,
    RT_TYPE_TAB,
    RT_TYPE_FUN,
} rt_type;
#define RT_TYPE_MASK 7u
// Set in the tag of a value whose object counts its references. An object is pinned or counted from when it is made
// (see rt_pinned), so its values all have the one tag, and testing this bit is all it takes to skip counting both a
// scalar and a pinned object, without a call or a load.
#define RT_COUNTED 8u
// Set in the tag of a table built in a frame's storage, whose payload is then that storage rather than a handle: a
// table is a table by its type alone, and only what reaches into one looks at this bit.
#define RT_LOCAL 16u
// A table in frame storage dies with its frame, or before its storage is next built in, as the compiler proved
// nothing keeps it past either. One the compiler proved holds nothing to release (rt_frame_table) then needs no
// count: nothing need know when it dies. A build checking those proofs counts them too, and stops the cart when one
// is still referenced at its frame's end or held something to release.
#ifdef RT_CHECK_LOCAL_LIFETIMES
#define RT_LOCAL_COUNTED RT_COUNTED
#else
#define RT_LOCAL_COUNTED 0u
#endif
typedef enum {
    RT_NIL = RT_TYPE_NIL,     // zeroed memory is nil
    RT_BOOL = RT_TYPE_BOOL,
    RT_NUM = RT_TYPE_NUM,
    RT_LOCAL_TAB = RT_TYPE_TAB | RT_LOCAL | RT_COUNTED,
    RT_LOCAL_TAB_PLAIN = RT_TYPE_TAB | RT_LOCAL | RT_LOCAL_COUNTED,
    RT_STR_PINNED = RT_TYPE_STR,
    RT_FUN_PINNED = RT_TYPE_FUN,
    RT_TAB_PINNED = RT_TYPE_TAB,
    RT_STR_COUNTED = RT_TYPE_STR | RT_COUNTED,
    RT_TAB = RT_TYPE_TAB | RT_COUNTED,
    RT_FUN_COUNTED = RT_TYPE_FUN | RT_COUNTED,
    RT_THREAD = RT_TYPE_THREAD | RT_COUNTED,   // a coroutine
} rt_tag;

// 8 bytes on 32-bit targets, so a value travels in two registers without repacking. The 64-bit member is what
// keeps it in registers: gcc gives a plain two-word struct no machine mode on Xtensa, so it went through the
// stack at every call.
typedef union {
    struct {
        uint32_t tag;
        union {
            fix32_t num;
            uint32_t b;
            uint32_t idx;   // string id, table or closure handle
            struct rt_table_storage* local;
        };
    };
    uint64_t word;
} rt_value;
_Static_assert(sizeof(rt_value) == 2 * sizeof(uintptr_t), "rt_value must stay two words");

static inline rt_type rt_type_of(rt_value v) {
    return (rt_type)(v.tag & RT_TYPE_MASK);
}
// a table of any kind is one type, tested by an equality of the type's bits rather than a mask of them, whose
// xtensa ball/bnall branches stopped a cart on the board
static inline bool rt_is_table(rt_value v) {
    return rt_type_of(v) == RT_TYPE_TAB;
}
static inline bool rt_is_str(rt_value v) {
    return rt_type_of(v) == RT_TYPE_STR;
}
static inline bool rt_is_fun(rt_value v) {
    return rt_type_of(v) == RT_TYPE_FUN;
}

#define RT_NIL_V          ((rt_value){.tag = RT_NIL, .idx = 0})
#define RT_TRUE_V         ((rt_value){.tag = RT_BOOL, .b = 1})
#define RT_FALSE_V        ((rt_value){.tag = RT_BOOL, .b = 0})
#define RT_BOOL_V(x)      ((rt_value){.tag = RT_BOOL, .b = (x) ? 1 : 0})
#define RT_NUM_BITS(x)    ((rt_value){.tag = RT_NUM, .num = {.bits = (int32_t)(x)}})
#define RT_INT(x)         RT_NUM_BITS((uint32_t)(int16_t)(x) << 16)
#define RT_NUM_V(f)       ((rt_value){.tag = RT_NUM, .num = (f)})
// one of a cart's constant strings, or a one-byte string, which are pinned
#define RT_CONST_STR(id)  ((rt_value){.tag = RT_STR_PINNED, .idx = (id)})

// requested result count meaning "all of them": results go to rt_mret
#define RT_MULTRET 255
// values a call site keeps on its own stack when its last argument expands; more go to the heap
#define RT_EXPAND_INLINE 8

struct rt_closure;
typedef void (*rt_fn)(struct rt_closure* self, rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs);
// builtins have no closure; when one is used as a value the compiler wraps it in a closure
typedef void (*rt_builtin)(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs);

// a captured variable that is assigned after capture, shared by its declaring function and closures
typedef struct {
    rt_value v;
    uint16_t refs;
    uint16_t idx;       // its handle, so rt_reset can find every box
} rt_box;

typedef union {
    rt_value v;     // captured variables that are never reassigned are copied in
    rt_box* box;
} rt_upval;

typedef struct rt_closure {
    rt_fn fn;
    uint16_t refs;
    uint16_t idx;       // its own handle, so a suspended frame can hold a reference to it
    uint8_t nup;
    // bit i % 32 of word i / 32 set when up[i] is a box; the function's own constant, shared by its closures
    const uint32_t* boxed;
    rt_upval up[];
} rt_closure;

// ---- coroutines ----
// Compiled functions that can yield are resumable: everything they keep across a call lives in a heap frame
// that starts with rt_frame, and they re-enter at `resume_at` when their coroutine resumes. Their calls that
// can suspend go through rt_rcall and friends, which return true when the callee suspended; the caller then
// records where to resume and returns too, unwinding to coresume.
typedef struct rt_frame {
    rt_fn fn;
    rt_closure* self;       // referenced while the frame lives; NULL for functions without upvalues
    void (*release)(struct rt_frame* frame);   // drops what the frame owns, for coroutines dropped while suspended
    uint16_t resume_at;     // 0 until the function suspends
    bool resumed;           // entered to continue from resume_at rather than to start
    bool may_suspend;       // entered from a resumable call site, so suspending unwinds only resumable frames
} rt_frame;

// the caller's frame: a new zeroed one of `size` bytes, or, while resuming, the one it suspended in
void* rt_frame_enter(size_t size, rt_fn fn, rt_closure* self, void (*release)(rt_frame*));
void rt_frame_leave(void* frame);
bool rt_rcall(rt_value* out, uint8_t nout, rt_value f, const rt_value* args, uint16_t nargs);
// a method call, whose receiver is the first of its arguments
bool rt_rmethod_call(rt_value* out, uint8_t nout, rt_value name, const rt_value* args, uint16_t nargs);
bool rt_rcall_static(rt_fn fn, rt_closure* self, rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs);
// yield() in a resumable function: suspends and returns true, or, when resumed, writes the resume values
bool rt_yield_point(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs);
// A resumable function's `return f(...)`, made as Lua makes a tail call: the callee and its arguments are held
// (rt_tail_value, rt_tail_method, rt_tail_static), then rt_tail_call lets go of the caller's frame before the
// callee starts, so the callee's frame takes its place in the coroutine and a chain of such calls keeps one.
typedef struct rt_tail rt_tail;
rt_tail* rt_tail_value(rt_value f, const rt_value* args, uint16_t nargs);
rt_tail* rt_tail_method(rt_value name, const rt_value* args, uint16_t nargs);
rt_tail* rt_tail_static(rt_fn fn, rt_closure* self, const rt_value* args, uint16_t nargs);
void rt_tail_call(rt_value* out, uint8_t nout, void* frame, rt_tail* tail);

// ---- reference counting ----
// reference counting for strings, tables and closures; the inline wrappers below keep every other value, and the
// pinned ones, from paying for a call, which matters because most values compiled code moves around are numbers
// called by the engine once per frame: returns memory the runtime kept for reuse but didn't need this frame
void rt_frame_end(void);
// frees every object at once, whatever its count, for a cart that is restarting or being replaced: its
// call stack was abandoned, so counts no longer add up; the runtime is then as fresh as at boot
void rt_reset(void);

void rt_incref_obj(rt_value v);
void rt_decref_obj(rt_value v);
// out of line, rt_release, rt_store and rt_move each made a second call just to test the tag
static inline __attribute__((always_inline)) void rt_incref(rt_value v) {
    if (v.tag & RT_COUNTED) rt_incref_obj(v);
}
static inline __attribute__((always_inline)) void rt_decref(rt_value v) {
    if (v.tag & RT_COUNTED) rt_decref_obj(v);
}
// moves an owned reference into dst, releasing what dst held
static inline void rt_move(rt_value* dst, rt_value owned) {
    rt_value old = *dst;
    *dst = owned;
    rt_decref(old);
}
// takes a new reference to src, then releases what dst held
static inline void rt_store(rt_value* dst, rt_value src) {
    rt_incref(src);
    rt_move(dst, src);
}
static inline void rt_store_ref(rt_value* dst, rt_value src) {
    rt_incref_obj(src);
    rt_move(dst, src);
}
static inline void rt_release(rt_value* slot) {
    rt_value old = *slot;
    *slot = RT_NIL_V;
    rt_decref(old);
}
// the compiler proved the slot holds nothing, so there is no old value to release
static inline void rt_init(rt_value* empty, rt_value src) {
    rt_incref(src);
    *empty = src;
}
static inline void rt_init_ref(rt_value* empty, rt_value src) {
    rt_incref_obj(src);
    *empty = src;
}
// the compiler proved the slot holds a counted table or a coroutine, so its tag needn't be tested
static inline void rt_release_ref(rt_value* slot) {
    rt_value old = *slot;
    *slot = RT_NIL_V;
    rt_decref_obj(old);
}

static inline int32_t rt_nadd(int32_t a, int32_t b) { return (int32_t)((uint32_t)a + (uint32_t)b); }
static inline int32_t rt_nsub(int32_t a, int32_t b) { return (int32_t)((uint32_t)a - (uint32_t)b); }
static inline int32_t rt_nneg(int32_t a) { return (int32_t)(0u - (uint32_t)a); }

rt_box* rt_box_new(rt_value initial);
void rt_box_incref(rt_box* box);
void rt_box_decref(rt_box* box);

// ---- errors ----
// A fault of the runtime, the engine or the compiler's proofs: it stops the cart wherever it happens.
_Noreturn void rt_error(const char* fmt, ...);
// An error of the cart's own code, as pico-8's Lua raises one. Inside a coroutine it ends the coroutine, whose
// coresume gives false and the message, and the cart carries on; anywhere else it stops the cart as rt_error does.
_Noreturn void rt_raise(const char* fmt, ...);

// What a C frame between a coroutine's coresume and an error in it owns, kept on a chain from the innermost frame
// out: the error releases it all before it leaves those frames for the coresume. A resumable function's heap frame
// is its coroutine's already, so only frames that can't suspend keep a record here.
typedef struct rt_unwind {
    struct rt_unwind* below;
    void (*release)(struct rt_unwind* unwind);
} rt_unwind;
// the chain's head, whose address a cart keeps, so the functions of it that can run in a coroutine keep their
// records without calling the runtime
rt_unwind** rt_unwind_head(void);
static inline void rt_unwind_push(rt_unwind** head, rt_unwind* unwind, void (*release)(rt_unwind*)) {
    unwind->below = *head;
    unwind->release = release;
    *head = unwind;
}
static inline void rt_unwind_pop(rt_unwind** head, rt_unwind* unwind) {
    *head = unwind->below;
}
// a function the compiler proved never runs in a coroutine, so keeps no record: a checking build tests it
void rt_check_outside_coroutines(const char* where);
const char* rt_typename(rt_value v);
// the same name as a pinned string, which type() gives
rt_value rt_type_name(rt_value v);
// What a value can be, as the compiler proves it: a set of these. Carts compiled with checked kinds test every
// proof they rely on, so an unsound analysis stops at the first value that breaks it instead of misreading memory.
enum {
    RT_KIND_NIL = 1 << 0,
    RT_KIND_FALSE = 1 << 1,
    RT_KIND_TRUE = 1 << 2,
    RT_KIND_NUM = 1 << 3,
    RT_KIND_STR = 1 << 4,
    RT_KIND_TAB = 1 << 5,
    RT_KIND_FUN = 1 << 6,
    RT_KIND_THREAD = 1 << 7,
};
// where names the value in the cart's source, for the error
void rt_check_kind(rt_value v, uint8_t kinds, const char* where);
void rt_check_empty(rt_value v, const char* where);

// ---- strings ----
// Handle c is the string of the one byte c, made with the string table and never freed: carts take strings apart
// a character at a time, and such a string then costs neither a lookup nor a count.
#define RT_CHAR_STRS 256
static inline rt_value rt_str_char(uint8_t c) {
    return RT_CONST_STR(c);
}
// a cart's own constants of other lengths, which must come out as handles RT_CHAR_STRS + 0..n-1 (see hash_home
// in rt.c): string i is bytes[offsets[i]..offsets[i + 1]), so offsets has n + 1 entries. The runtime's own names
// (type()'s and costatus()'s answers, the metamethods') come next, pinned with them.
void rt_register_cart_strs(const char* bytes, const uint16_t* offsets, uint16_t n, uint16_t* ids);
rt_value rt_str_new(const uint8_t* data, uint16_t len);   // owned
const uint8_t* rt_str_data(rt_value s);
uint16_t rt_str_len(rt_value s);

// ---- tables ----
// a table as Lua's lua_createtable(narr, nhash) makes it, keeping Lua's sizes from there (rt_keep_sizes)
rt_value rt_table_new(uint16_t narr, uint16_t nhash);

#include "slot_kinds.h"
// A constructor whose keys are all constant strings, laid out by the compiler (lbw/layout.py): the shared
// index has `cap` entries, each holding a value-slot index plus one, or zero for an empty slot.
// Its slots are sorted by what each can hold (lbw/slots.py), and the count of each kind says where each slot is: the
// boxed ones first, as rt_values, and the rest unboxed, `bytes` of values in all. The maybe-number slots come in
// groups of 32 after a word whose bits say which of them hold a number, so a slot's word is found from its offset
// and bit alone; then the number slots, both as fix32; then from `handles` the handles, each its index plus one or 0
// for nil, those of each kind that may hold a reference before the kind's `uncounted` others; then a byte for each
// truth slot (0 nil, 1 false, 2 true). Zeroed, every unboxed slot is nil.
typedef struct {
    uint16_t cap;
    uint16_t id;
    uint8_t n;
    // the slots that may hold a reference: the boxed ones, then of each handle kind those but its uncounted ones
    uint8_t refs;
    // the element kind of its tables' array parts, and their rt_slot_counting
    uint8_t elements;
    uint8_t element_counting;
    uint8_t counts[RT_SLOT_KINDS];
    // of each kind's slots, those that never hold a value that counts, which take no reference number
    uint8_t uncounted[RT_SLOT_KINDS];
    uint16_t bytes;
    uint16_t handles;
    const uint16_t* keys;
    const uint8_t* index;
} rt_layout;
// Each handle space starts with its pinned objects, which count no references and live until the cart is reset: the
// strings below `strs` (the one-byte strings, the cart's constants and the runtime's own names), the closures
// below `funs` (one for each of the cart's functions without upvalues, rt_register_closures) and the tables below
// `tabs` (those the compiler proved a global holds for the rest of the run, rt_pin_table). Their tags say so, so a
// value made from a handle alone, as a typed slot or a metatable keeps it, finds its tag here.
typedef struct {
    uint16_t strs;
    uint16_t funs;
    uint16_t tabs;
} rt_pinned;
// forced, as every kind fact is, so that a kind passed as a constant folds to its own few instructions
static inline __attribute__((always_inline)) uint16_t rt_pinned_count(rt_pinned pinned, rt_type type) {
    switch (type) {
        case RT_TYPE_STR: return pinned.strs;
        case RT_TYPE_TAB: return pinned.tabs;
        case RT_TYPE_FUN: return pinned.funs;
        case RT_TYPE_NIL:
        case RT_TYPE_BOOL:
        case RT_TYPE_NUM:
        case RT_TYPE_THREAD:
            break;
    }
    rt_error("no pinned handles of type %u", (unsigned)type);
}
// a handle as a value: a pinned object's tag is its type alone, a counted one's has RT_COUNTED too
static inline __attribute__((always_inline)) rt_value rt_kept_handle_value(rt_pinned pinned, rt_slot_kind kind,
                                                                           rt_slot_counting counting, uint16_t idx) {
    rt_type type = rt_kind_type(kind);
    switch (rt_kept_holds(kind, counting)) {
        case RT_HOLDS_NEVER_COUNTED: return (rt_value){.tag = type, .idx = idx};
        case RT_HOLDS_ALWAYS_COUNTED: return (rt_value){.tag = type | RT_COUNTED, .idx = idx};
        case RT_HOLDS_TAG_SAYS:
            return (rt_value){.tag = idx < rt_pinned_count(pinned, type) ? type : type | RT_COUNTED, .idx = idx};
    }
    rt_error("not a slot kind: %u", (unsigned)kind);
}
static inline __attribute__((always_inline)) rt_value rt_handle_value(rt_pinned pinned, rt_slot_kind kind,
                                                                      uint16_t idx) {
    return rt_kept_handle_value(pinned, kind, RT_COUNTING_MAYBE, idx);
}
_Static_assert((unsigned)RT_STR_PINNED == RT_TYPE_STR && (unsigned)RT_TAB_PINNED == RT_TYPE_TAB
               && (unsigned)RT_FUN_PINNED == RT_TYPE_FUN && (unsigned)RT_STR_COUNTED == (RT_TYPE_STR | RT_COUNTED)
               && (unsigned)RT_TAB == (RT_TYPE_TAB | RT_COUNTED)
               && (unsigned)RT_FUN_COUNTED == (RT_TYPE_FUN | RT_COUNTED),
               "a handle's tag is its type, and RT_COUNTED if counted");
typedef struct rt_entry rt_entry;
typedef struct rt_table_storage rt_table_storage;
// A table's integer keys 1..arr_len, and every key its layout lacks
typedef struct {
    // arr_cap elements of the table's element kind (rt_table.elements)
    void* arr;
    // a power of two of entries, as rt_table.flags says, or NULL
    rt_entry* hash;
    uint16_t arr_len;
    uint16_t arr_cap;
} rt_table_parts;
enum {
    // built in a frame's storage, which holds its struct and values
    RT_TABLE_LOCAL = 1 << 0,
    // its array part is its storage's buffer, which the table doesn't own
    RT_TABLE_STORAGE_ARRAY = 1 << 1,
    // built in a frame's storage as RT_FRAME_PLAIN, which a build checking lifetimes holds it to when it dies
    RT_TABLE_PLAIN = 1 << 2,
    // its array part never holds an element that counts (RT_COUNTING_NEVER), so freeing it reads none
    RT_TABLE_UNCOUNTED_ELEMENTS = 1 << 3,
};
// the high bits of rt_table.flags: the log2 of its hash part's capacity, 0 for none
#define RT_TABLE_HASH_SHIFT 4
// Every table: the values of its layout's slots follow the struct, none for a table of no layout, and its parts hold
// the rest. Six words on 32-bit targets, as a layout of two numbers then fills a pool block of 32 bytes.
typedef struct {
    uint16_t meta;           // metatable handle + 1, 0 for none
    // its layout's id (rt_register_tables), 0 for none
    uint16_t layout;
    // what its array part keeps its elements as (an rt_slot_kind, never a maybe-number), fixed when it is made: a
    // number array holds no nil, which lets it drop the presence bits a maybe-number field needs
    uint8_t elements;
    uint8_t flags;
    // The size Lua 5.2 would give the table's array part, which pico-8's # starts its search for a border from, so a
    // table with holes has the length pico-8 gives it; that size follows from the order its keys came in, which
    // rt_keep_sizes starts keeping. RT_LUA_UNKEPT for a table the compiler proved never has a hole or an integer key
    // past its array part, whose one border is its array part's length.
    uint16_t lua_array;
    // Which of the first 32 places that can hold a reference may hold one to release when the table dies: from bit
    // 0 its layout's references (its boxed slots, then its handles), then its hash slots. The rest hold numbers and
    // pinned constants, which freeing then never reads (see table_destroy).
    uint32_t release;
    rt_table_parts parts;
} rt_table;
#define RT_LUA_UNKEPT 0xFFFF
// What a table counts beside its struct, which keeps the struct at six words: a heap table's are kept by its handle,
// a table in frame storage's in its storage
typedef struct {
    // its hash part's live and dead entries
    uint16_t hash_filled;
    // how many of the nodes Lua 5.2 would give its hash part no key has taken yet, RT_LUA_NO_NODES when Lua would
    // give it none at all (the dummy node, which # tells apart from a full hash part)
    uint16_t lua_free;
} rt_table_counts;
#define RT_LUA_NO_NODES 0xFFFF
struct rt_table_storage {
    // counted by an RT_FRAME_COUNTED table, and by every one when checking lifetimes
    uint16_t refs;
    // its place plus one among the tables in frame storage whose parts came from the pool, 0 if they didn't
    uint16_t grown;
    rt_table_counts counts;
    // aligned past the counts, so the storage has one layout on every 32-bit target, checking lifetimes or not,
    // and its values follow the header as a heap table's do
    _Alignas(8) rt_table header;
    rt_value values[];
};
// What a table built in a frame's storage can come to hold, as the compiler proved it: nothing to release when it
// dies (a reference it counted, a buffer from the pool or a metatable), so it needn't know when that is and counts
// no references; or something, so it counts them and releases what it holds with its last one
typedef enum { RT_FRAME_PLAIN, RT_FRAME_COUNTED } rt_frame_table;
// The bytes of storage for a table of up to n fields, which keep the next storage after them aligned for its values
#define RT_STORAGE_BYTES(n) ((uint32_t)(sizeof(rt_table_storage) + (n) * sizeof(rt_value)))
// The free run of the frame arena's chunk the frames are in, a stack the tables in frame storage live on off the C
// stack. The cart keeps it, so taking from it and giving back compile to a few instructions in the cart, and
// registers it with the runtime, which moves it to another chunk when a frame needs more than this one has. A frame
// notes it when it starts, and sets it back to that when it returns.
typedef struct {
    uint8_t* top;
    uint8_t* end;
} rt_arena;
void rt_register_arena(rt_arena* arena);
// bytes from the start of the next chunk with room for them, which the arena moves on to
uint8_t* rt_arena_next(uint32_t bytes);
// what a rewind to mark gives back is checked for tables left in it when checking lifetimes, and made unusable in
// a sanitized build
void rt_arena_rewound(rt_arena mark);
// a frame that uses the room at the arena's top gives nothing back, so the next frame there finds what it left alive
// when checking lifetimes
void rt_arena_check_free(const uint8_t* taken, uint32_t bytes);
#if defined(__SANITIZE_ADDRESS__)
#include <sanitizer/asan_interface.h>
#endif
// bytes from the arena
static inline uint8_t* rt_arena_take(rt_arena* arena, uint32_t bytes) {
    uint8_t* taken = arena->top;
    if ((uint32_t)(arena->end - taken) < bytes) {
        taken = rt_arena_next(bytes);
    } else {
        arena->top = taken + bytes;
    }
#if defined(__SANITIZE_ADDRESS__)
    ASAN_UNPOISON_MEMORY_REGION(taken, bytes);
#endif
#ifdef RT_CHECK_LOCAL_LIFETIMES
    rt_arena_check_free(taken, bytes);
#endif
    return taken;
}
// a frame's storage for its tables, bytes taken from the arena, which mark notes the arena from before
static inline uint8_t* rt_frame_take(rt_arena* arena, rt_arena* mark, uint32_t bytes) {
    *mark = *arena;
    return rt_arena_take(arena, bytes);
}
// the arena as a frame found it, giving back what the frame took
static inline void rt_frame_rewind(rt_arena* arena, rt_arena mark) {
#if defined(RT_CHECK_LOCAL_LIFETIMES) || defined(__SANITIZE_ADDRESS__)
    rt_arena_rewound(mark);
#endif
    *arena = mark;
}
// Storage for a frame whose tables all die before it calls anything that takes from the arena: the room at the
// arena's top, which the frame uses without taking it, so it neither notes nor rewinds the arena
static inline uint8_t* rt_arena_room(rt_arena* arena, uint32_t bytes) {
    uint8_t* room = rt_arena_take(arena, bytes);
    arena->top = room;
    return room;
}
// A table of this layout, in storage or else on the heap, stored owned into *table (which holds nothing): the
// cart then writes every one of the returned fields before anything reads the table, without references
rt_value* rt_shape_begin(const rt_layout* layout, rt_table_storage* storage, rt_frame_table kind, rt_value* table);
// A constructor of only positional values, in storage or else on the heap, stored owned into *table (which holds
// nothing): the cart then writes every one of the returned n elements, as `elements` keeps them and each with its
// reference, before anything reads the table, and calls rt_array_trim after them if the last can be nil; counting
// says whether any element may count references, for the table's life
void* rt_array_begin(uint16_t n, rt_slot_kind elements, rt_slot_counting counting, rt_table_storage* storage,
                     rt_frame_table kind, rt_value* table);
// rt_shape_begin and rt_array_begin of a constructor the compiler builds on the heap, which pass neither storage nor
// how a table in it counts references
rt_value* rt_shape_new(const rt_layout* layout, rt_value* table);
void* rt_array_new(uint16_t n, rt_slot_kind elements, rt_slot_counting counting, rt_value* table);
// a table whose array part keeps its elements as `elements`, counting as rt_array_begin's, keeping no sizes of Lua's
rt_value rt_table_new_typed(uint16_t narr, uint16_t nhash, rt_slot_kind elements, rt_slot_counting counting);
// A table of a site whose tables can get holes keeps the sizes Lua 5.2 gives its parts from here on: `array` its
// array part's and `nodes` its hash part's (0 for none). Called once what the table was begun with is written and
// before any store through rt_rawset, as what it holds then outside Lua's array part already takes nodes and every
// later store takes them as Lua's.
void rt_keep_sizes(rt_value t, uint16_t array, uint16_t nodes);
// what a table keeps of Lua's sizes: false for one that keeps none, else whether no key Lua holds is a dead one, and
// its sizes as rt_keep_sizes takes them
bool rt_table_sizes(rt_value t, bool* clean, uint16_t* array, uint16_t* nodes);
// Tables whose every entry the compiler worked out, built from the bytes it wrote for them (lbw/tabledata.py):
// the storages they are built in and the tables they hold that the cart had already, as the data names them, and
// the layouts of their shapes by the ids the cart registered; the tables it names as handed out go to outputs, each owned
void rt_tables_from_data(const uint8_t* data, rt_table_storage* const* storages, const rt_value* inputs,
                         rt_value* outputs);
// an unboxed slot of a table's values, at an offset in bytes the compiler worked out from its layout
#define RT_SLOT(values, type, offset) (*(type*)((uint8_t*)(values) + (offset)))
// a value for an unboxed slot or element of a handle kind: the handle as the slot keeps it, with its reference taken
// by rt_shape_refs; a value of a type, or counted when the slot says it never or always is, that the slot doesn't
// keep means the compiler's proof was wrong
static inline uint16_t rt_shape_kept_handle(rt_value value, rt_slot_kind kind, rt_slot_counting counting) {
    if (value.tag == RT_NIL) return 0;
    // a table built in a frame's storage has no handle
    if ((value.tag & (RT_TYPE_MASK | RT_LOCAL)) != rt_kind_type(kind)) {
        rt_error("a %s value in a field kept for another kind", rt_typename(value));
    }
    switch (rt_kept_holds(kind, counting)) {
        case RT_HOLDS_NEVER_COUNTED:
            if (value.tag & RT_COUNTED) rt_error("a counted %s in a place kept for pinned ones", rt_typename(value));
            break;
        case RT_HOLDS_ALWAYS_COUNTED:
            if (!(value.tag & RT_COUNTED)) rt_error("a pinned %s in a place kept for counted ones", rt_typename(value));
            break;
        case RT_HOLDS_TAG_SAYS:
            break;
    }
    return (uint16_t)(value.idx + 1);
}
static inline uint16_t rt_shape_handle(rt_value value, rt_slot_kind kind) {
    return rt_shape_kept_handle(value, kind, RT_COUNTING_MAYBE);
}
static inline int32_t rt_shape_number(rt_value value) {
    if (value.tag != RT_NUM) rt_error("a %s value in a field kept for numbers", rt_typename(value));
    return value.num.bits;
}
static inline uint8_t rt_shape_truth(rt_value value) {
    if (value.tag == RT_NIL) return 0;
    if (value.tag != RT_BOOL) rt_error("a %s value in a field kept for booleans", rt_typename(value));
    return value.b ? 2 : 1;
}
// a maybe-number's presence bits are the word before the group of 32 it is in
#define RT_PRESENCE(values, offset, bit) RT_SLOT(values, uint32_t, (offset) - ((bit) % 32u) * 4u - 4u)
static inline void rt_shape_maybe_number(rt_value* values, uint16_t offset, uint8_t bit, rt_value value) {
    if (value.tag == RT_NIL) return;
    if (value.tag != RT_NUM) rt_error("a %s value in a field kept for numbers", rt_typename(value));
    RT_SLOT(values, int32_t, offset) = value.num.bits;
    RT_PRESENCE(values, offset, bit) |= 1u << (bit % 32u);
}
// a constructor's numbers, kept as fix32 words in the cart's data, written into the values it starts with
void rt_values_from_nums(rt_value* values, const int32_t* nums, uint16_t n);
// and its strings, kept as the handles of the cart's constants
void rt_values_from_strs(rt_value* values, const uint16_t* strs, uint16_t n);
void rt_array_trim(rt_value t);
// takes the references the fields at checked_slots hold, once the cart has written them
void rt_shape_refs(rt_value t, const uint8_t* checked_slots, uint8_t nchecked);
// and the references the fields at given_slots hold, which the cart gave over rather than lent
void rt_shape_given(rt_value t, const uint8_t* given_slots, uint8_t ngiven);
// borrowed; obj[key] for a key the compiler proved is a number, which a present array element answers without
// asking anything else
rt_value rt_get_num(rt_value obj, int32_t key);
// value borrowed; obj[key] = value for a key the compiler proved is a number
void rt_set_num(rt_value obj, int32_t key, rt_value value);
// rt_set_num for a table whose array part the compiler proved keeps that kind, which a checking cart verifies before
// (rt_check_elements); a write that isn't over a present element does everything rt_set_num would
void rt_set_element_boxed(rt_value obj, int32_t key, rt_value value);
void rt_set_element_number(rt_value obj, int32_t key, int32_t bits);
void rt_set_element_handle(rt_value obj, int32_t key, rt_slot_kind kind, rt_value value);
void rt_set_element_truth(rt_value obj, int32_t key, rt_value value);
// add(t, value) for t a table or nil, the table's array part proven to keep that kind, checked
void rt_append_boxed(rt_value t, rt_value value);
void rt_append_number(rt_value t, int32_t bits);
void rt_append_handle(rt_value t, rt_slot_kind kind, rt_value value);
// add(t, owned) for a value the caller no longer reads, whose reference the table takes over
void rt_append_boxed_owned(rt_value t, rt_value owned);
void rt_append_handle_owned(rt_value t, rt_slot_kind kind, rt_value owned);
void rt_append_truth(rt_value t, rt_value value);
// rt_all_next_borrowed and rt_all_next for a table (or nil) whose array part the compiler proved reads as that kind,
// with the handles' counting, as rt_checked_elements checks it
rt_value rt_all_next_borrowed_boxed(rt_value t, int32_t* cursor);
rt_value rt_all_next_borrowed_number(rt_value t, int32_t* cursor);
rt_value rt_all_next_borrowed_handle(rt_value t, int32_t* cursor, rt_slot_kind kind, rt_slot_counting counting);
rt_value rt_all_next_borrowed_truth(rt_value t, int32_t* cursor);
rt_value rt_all_next_boxed(rt_value t, int32_t* cursor, rt_value* last);
rt_value rt_all_next_number(rt_value t, int32_t* cursor, rt_value* last);
rt_value rt_all_next_handle(rt_value t, int32_t* cursor, rt_value* last, rt_slot_kind kind,
                            rt_slot_counting counting);
rt_value rt_all_next_truth(rt_value t, int32_t* cursor, rt_value* last);
// t[first..last], borrowed, into out if all of it lives in t's array part, whatever its elements are kept as
bool rt_array_values(rt_value t, int16_t first, int16_t last, rt_value* out);
// removes t[at] from t's array part, 1 <= at <= #t, moving the elements after it down as rawset would one by one
void rt_array_remove(rt_value t, uint16_t at);
void rt_rawget(rt_value* out, rt_value t, rt_value key);
void rt_rawset(rt_value t, rt_value key, rt_value value);
// t at an integer position, as the C side of pico-8 (split, add, ipairs) reaches it rather than by a number key:
// position 32768 has no key, and past it a position is the key it wraps to (luaH_getint and luaH_setint)
void rt_rawgeti(rt_value* out, rt_value t, int32_t pos);
void rt_rawseti_past_keys(rt_value t, uint32_t pos, rt_value value);
static inline void rt_rawseti(rt_value t, uint32_t pos, rt_value value) {
    if (pos <= 32767) {
        rt_rawset(t, RT_INT(pos), value);
        return;
    }
    rt_rawseti_past_keys(t, pos, value);
}
// The global _ENV of a cart that names it, a table whose metatable reaches the cart's globals by name: those are its
// own fields, so rawget and rawset of it go through that metatable, and its raw parts stay empty.
void rt_register_env(rt_value env);
bool rt_is_env(rt_value t);
uint16_t rt_rawlen(rt_value t);
// iteration: writes the next key/value after `key` (nil to start); returns false at the end
bool rt_next(rt_value t, rt_value key, rt_value* out_key, rt_value* out_value);
// A pairs loop's step over a table or nil, giving what next(t, *last) would: *cursor is where the entry *last came
// from, found again by next's own lookup only when the loop's body moved it. The key comes back lent: it is kept
// in *last, which keeps it alive, and the value goes to *value, owned, unless value is NULL; the key is nil at the end.
rt_value rt_pairs_next(rt_value t, int32_t* cursor, rt_value* last, rt_value* value);
// borrowed, for a loop whose body can't write the table, so no entry can move or go
rt_value rt_pairs_next_borrowed(rt_value t, int32_t* cursor, rt_value* value);
// An ipairs loop's step over a table or nil, giving what inext(t, *cursor) would: the key after *cursor while the
// element there, read raw, isn't nil, and nil from then on. The element goes to *value: owned by rt_ipairs_next,
// borrowed by rt_ipairs_next_borrowed, for a loop whose body can't write the table's elements or that only wants
// the key, which passes NULL.
rt_value rt_ipairs_next(rt_value t, int32_t* cursor, rt_value* value);
rt_value rt_ipairs_next_borrowed(rt_value t, int32_t* cursor, rt_value* value);
void rt_setmetatable(rt_value t, rt_value meta);
rt_value rt_getmetatable(rt_value t);   // borrowed
// appends values[0..n) at positions 1..n of a table being constructed
void rt_table_setlist(rt_value t, uint16_t first, const rt_value* values, uint16_t n);
// a table being constructed has its positional values up to `last`, before they are written: Lua's SETLIST grows
// its array part to hold them first
void rt_table_listed(rt_value t, uint16_t last);

// ---- closures and calls ----
rt_value rt_closure_new(rt_fn fn, uint8_t nup, const uint32_t* boxed);   // owned; caller fills up[]
rt_closure* rt_closure_get(rt_value f);
// The handles below end are each the one pinned closure of a function without upvalues: the runtime's own
// (rt_runtime_closure) and from RT_RUNTIME_CLOSURES the cart's
void rt_register_closures(uint16_t end);
// a closure without upvalues is created once per function, at its handle, and never freed
void rt_closure_static(rt_value* out, rt_fn fn, uint16_t handle);
void rt_call(rt_value* out, uint8_t nout, rt_value f, const rt_value* args, uint16_t nargs);
// calling f where the compiler found it can't be called: the error calling it gives
_Noreturn void rt_call_fails(rt_value f);
// a method call, whose receiver is the first of its arguments
void rt_method_call(rt_value* out, uint8_t nout, rt_value name, const rt_value* args, uint16_t nargs);

// Arrays of values whose length is only known at runtime: `inline_buf` holds `inline_cap` values on the caller's
// stack and serves any request that fits; larger ones come from the heap. rt_scratch_free takes the same buffer.
rt_value* rt_scratch(rt_value* inline_buf, uint16_t inline_cap, uint32_t n);
void rt_scratch_free(rt_value* values, rt_value* inline_buf);

// Arguments of a call whose last expression expands. `inline_buf` has room for fixed + RT_EXPAND_INLINE values;
// the returned array has the expanded values from index `fixed` on, owned by it, and `fixed` free slots in front
// for the caller. rt_expand_end releases the expanded values and the array.
rt_value* rt_expand_results(rt_value* inline_buf, uint16_t fixed, uint16_t* count);   // the pending RT_MULTRET results
rt_value* rt_expand_values(rt_value* inline_buf, uint16_t fixed, const rt_value* values, uint16_t n, uint16_t* count);
// a resumable function's varargs, which its frame keeps across suspensions as its caller's array may not live as
// long: owned, NULL for none
rt_value* rt_values_keep(const rt_value* values, uint16_t n);
void rt_values_drop(rt_value* values, uint16_t n);
void rt_expand_end(rt_value* values, rt_value* inline_buf, uint16_t fixed, uint16_t count);
// the same for a frame an error leaves, which knows the array but not its inline buffer
void rt_expand_drop(rt_value* values, uint16_t fixed, uint16_t count);

// t[first..last] if all of it lives in t's array part as values, else NULL; borrowed, valid until t changes
const rt_value* rt_array_span(rt_value t, int16_t first, int16_t last);
// writes results into the caller's request: out[0..nout) or, for RT_MULTRET, rt_mret; `values` are borrowed
void rt_return(rt_value* out, uint8_t nout, const rt_value* values, uint16_t n);

// ---- operators ----
void rt_index(rt_value* out, rt_value obj, rt_value key);

// obj[key] as a borrowed value, valid until the table changes or user code runs: no reference is taken
rt_value rt_get(rt_value obj, rt_value key);
void rt_setindex(rt_value obj, rt_value key, rt_value value);

// ---- compiled field and element accesses ----
// Where the runtime keeps every table by handle, as a cart's compiled accesses read it: the cart registers a view,
// which the runtime keeps current as its arrays grow
typedef struct {
    // the layout id of a shaped table, 0 for any other
    const uint16_t* shape;
    // a shaped table's values follow its struct
    rt_table* const* items;
    rt_pinned pinned;
} rt_tables_view;
// The cart's view, after the cart registered its strings and closures, whose pinned handles the view carries, and
// its n layouts by id: a cart's layout k has id k + 1, and layouts[0], for the tables of no layout, is NULL. A row
// of where one key is in each layout keeps the entry for the tables of layout id at index id. The first `pinned`
// table handles are kept for the tables rt_pin_table pins, before any table is made.
void rt_register_tables(rt_tables_view* view, const rt_layout* const* layouts, uint16_t n, uint16_t pinned);
// A table just built, which nothing but *table holds yet, that the compiler proved a global holds from then until
// the cart is reset: it moves to its reserved handle, where it counts no references and is never freed.
void rt_pin_table(rt_value* table, uint16_t handle);
// Where a key is in a layout, as the compiler works it out for an access, and in a row of where one key is in each
// layout by id: present, the slot's kind, a maybe-number's presence bit, and its offset in bytes from the values
#define RT_PLACE(kind, bit, offset) (0x80000000u | (uint32_t)(kind) << 24 | (uint32_t)(bit) << 16 | (uint32_t)(offset))
// a row's entry for a layout the access expects without the key; 0 is one it doesn't expect, which a checking build
// reports
#define RT_PLACE_ABSENT 0x40000000u
#define RT_PLACE_PRESENT(place) ((place) >> 31)
#define RT_PLACE_KIND_MASK 7u
_Static_assert(RT_SLOT_KINDS <= RT_PLACE_KIND_MASK + 1, "a place has room for every slot kind");
#define RT_PLACE_KIND(place) ((rt_slot_kind)((place) >> 24 & RT_PLACE_KIND_MASK))
#define RT_PLACE_BIT(place) ((uint8_t)((place) >> 16 & 31u))
#define RT_PLACE_OFFSET(place) ((uint16_t)(place))
// a table's values, for the tables of a layout the compiler proved, which a checking build verifies instead
rt_value* rt_checked_values(rt_value t, const rt_layout* layout);
// a row's place for a table, verified as one of the row's n layouts in a checking build
uint32_t rt_checked_place(rt_value t, const uint32_t* row, uint16_t n);
// t[key] = value, value borrowed, for a key at place in t's layout, asking __newindex when the slot is nil
void rt_put(rt_value t, uint32_t place, uint16_t key, rt_value value);
// the same for a value the caller no longer reads, whose reference the table takes over
void rt_put_owned(rt_value t, uint32_t place, uint16_t key, rt_value owned);
static inline rt_value* rt_values_of(const rt_tables_view* view, rt_value t) {
    return t.tag & RT_LOCAL ? t.local->values : (rt_value*)(view->items[t.idx] + 1);
}
static inline uint16_t rt_layout_of(const rt_tables_view* view, rt_value t) {
    return t.tag & RT_LOCAL ? t.local->header.layout : view->shape[t.idx];
}
_Noreturn void rt_index_fail(rt_value t);
// the values of what the compiler proved is a table or nil, which indexing errors for
static inline rt_value* rt_table_values(const rt_tables_view* view, rt_value t) {
    if (!rt_is_table(t)) rt_index_fail(t);
    return rt_values_of(view, t);
}
// rt_table_values for tables the compiler proved are never built in a frame's storage
static inline rt_value* rt_heap_table_values(const rt_tables_view* view, rt_value t) {
    if (rt_type_of(t) != RT_TYPE_TAB) rt_index_fail(t);
    return (rt_value*)(view->items[t.idx] + 1);
}
// the values of a table the compiler proved is a heap table
static inline rt_value* rt_heap_values(const rt_tables_view* view, rt_value t) {
    return (rt_value*)(view->items[t.idx] + 1);
}
static inline uint16_t rt_table_layout(const rt_tables_view* view, rt_value t) {
    if (!rt_is_table(t)) rt_index_fail(t);
    return rt_layout_of(view, t);
}
// ---- compiled element accesses ----
// The struct of what the compiler proved is a table. These and rt_element_index are a load or two each, which gcc
// at -Os otherwise calls out of line in every cart
static inline __attribute__((always_inline)) rt_table* rt_table_of(const rt_tables_view* view, rt_value t) {
    return t.tag & RT_LOCAL ? &t.local->header : view->items[t.idx];
}
// rt_table_of for tables the compiler proved are never built in a frame's storage
static inline __attribute__((always_inline)) rt_table* rt_heap_table_of(const rt_tables_view* view, rt_value t) {
    return view->items[t.idx];
}
// the struct of what the compiler proved is a table or nil, which indexing errors for
static inline __attribute__((always_inline)) rt_table* rt_indexed_table(const rt_tables_view* view, rt_value t) {
    if (!rt_is_table(t)) rt_index_fail(t);
    return rt_table_of(view, t);
}
static inline __attribute__((always_inline)) rt_table* rt_heap_indexed_table(const rt_tables_view* view,
                                                                           rt_value t) {
    if (!rt_is_table(t)) rt_index_fail(t);
    return view->items[t.idx];
}
// What setting a table's metatable writes: its handle, with the reference the table takes. rt_setmetatable does this
// after its checks, and a cart does only this for a table it just built, which has no metatable to release.
static inline void rt_meta_put(rt_table* t, rt_value meta) {
    rt_incref(meta);
    t->meta = meta.tag == RT_NIL ? 0 : (uint16_t)(meta.idx + 1u);
}
// A checking cart's table for an element access, verified to be a table whose array part reads as `kind`: one that
// keeps it, one of handles of its type for a kind that tests each one's tag, or an empty one, which every read misses;
// and for a read of handles taken as never counting, one that never holds any that do. Indexing what isn't a table
// errors as it would. And for a read the compiler proved finds an element at key, that it does.
rt_table* rt_checked_elements(rt_value t, rt_slot_kind kind, rt_slot_counting counting);
rt_table* rt_checked_element(rt_value t, int32_t key, rt_slot_kind kind, rt_slot_counting counting);
// what a checking cart verifies before it calls rt_set_element_* with a table: that its array part keeps `kind`
void rt_check_elements(rt_value t, rt_slot_kind kind);
// an element of a table's array part as its kind keeps it, at an index within the part
#define RT_ELEMENT(table, type, i) (((type*)(table)->parts.arr)[i])
// the element a number key names, if it is an integer within the array part
static inline __attribute__((always_inline)) bool rt_element_index(const rt_table_parts* parts, int32_t key,
                                                                   uint16_t* index) {
    uint32_t k = (uint32_t)key >> 16;
    if ((key & 0xFFFF) != 0 || key <= 0 || k > parts->arr_len) return false;
    *index = (uint16_t)(k - 1u);
    return true;
}
// elements the compiler proved are there, which an array of truths or handles keeps as nonzero
static inline rt_value rt_truth_element(const rt_table* t, uint16_t i) {
    return (rt_value){.tag = RT_BOOL, .b = RT_ELEMENT(t, const uint8_t, i) - 1u};
}
static inline __attribute__((always_inline)) rt_value rt_handle_element(const rt_tables_view* view, const rt_table* t,
                                                                        uint16_t i, rt_slot_kind kind,
                                                                        rt_slot_counting counting) {
    return rt_kept_handle_value(view->pinned, kind, counting, RT_ELEMENT(t, const uint16_t, i) - 1u);
}
// t[key] for a table whose array part keeps an element kind: the element where the key names one, and otherwise
// everything rt_get asks, __index among it
static inline rt_value rt_number_element_or_get(const rt_table* t, rt_value tv, int32_t key) {
    uint16_t i;
    if (rt_element_index(&t->parts, key, &i)) return RT_NUM_BITS(RT_ELEMENT(t, const int32_t, i));
    return rt_get(tv, RT_NUM_BITS(key));
}
static inline rt_value rt_boxed_element_or_get(const rt_table* t, rt_value tv, int32_t key) {
    uint16_t i;
    if (rt_element_index(&t->parts, key, &i) && RT_ELEMENT(t, const rt_value, i).tag != RT_NIL) {
        return RT_ELEMENT(t, const rt_value, i);
    }
    return rt_get(tv, RT_NUM_BITS(key));
}
static inline rt_value rt_truth_element_or_get(const rt_table* t, rt_value tv, int32_t key) {
    uint16_t i;
    if (rt_element_index(&t->parts, key, &i) && RT_ELEMENT(t, const uint8_t, i)) return rt_truth_element(t, i);
    return rt_get(tv, RT_NUM_BITS(key));
}
static inline __attribute__((always_inline)) rt_value rt_handle_element_or_get(const rt_tables_view* view,
                                                                               const rt_table* t, rt_value tv,
                                                                               int32_t key, rt_slot_kind kind,
                                                                               rt_slot_counting counting) {
    uint16_t i;
    if (rt_element_index(&t->parts, key, &i) && RT_ELEMENT(t, const uint16_t, i)) {
        return rt_handle_element(view, t, i, kind, counting);
    }
    return rt_get(tv, RT_NUM_BITS(key));
}
static inline rt_value rt_maybe_number_at(const rt_value* values, uint16_t offset, uint8_t bit) {
    if (!(RT_PRESENCE(values, offset, bit) >> (bit % 32u) & 1u)) return RT_NIL_V;
    return RT_NUM_BITS(RT_SLOT(values, int32_t, offset));
}
// a handle slot's value, for a kind and a counting every caller passes as constants
static inline __attribute__((always_inline)) rt_value rt_kept_handle_at(rt_pinned pinned, const rt_value* values,
                                                                        uint16_t offset, rt_slot_kind kind,
                                                                        rt_slot_counting counting) {
    uint16_t handle = RT_SLOT(values, uint16_t, offset);
    return handle ? rt_kept_handle_value(pinned, kind, counting, handle - 1u) : RT_NIL_V;
}
static inline __attribute__((always_inline)) rt_value rt_handle_at(rt_pinned pinned, const rt_value* values,
                                                                   uint16_t offset, rt_slot_kind kind) {
    return rt_kept_handle_at(pinned, values, offset, kind, RT_COUNTING_MAYBE);
}
// one reader per handle kind, as a reader taking the kind keeps a branch on it wherever it isn't inlined
static inline rt_value rt_string_at(const rt_tables_view* view, const rt_value* values, uint16_t offset) {
    return rt_handle_at(view->pinned, values, offset, RT_SLOT_STRING);
}
static inline rt_value rt_table_at(const rt_tables_view* view, const rt_value* values, uint16_t offset) {
    return rt_handle_at(view->pinned, values, offset, RT_SLOT_TABLE);
}
// for a slot the compiler proved holds no pinned table, whose handle then needn't be tested, which a checking build
// does instead
static inline rt_value rt_counted_table_at(const rt_tables_view* view, const rt_value* values, uint16_t offset) {
    return rt_handle_at(view->pinned, values, offset, RT_SLOT_COUNTED_TABLE);
}
// slots of what the compiler proved only ever pinned, whose handles needn't be tested
static inline rt_value rt_pinned_string_at(const rt_tables_view* view, const rt_value* values, uint16_t offset) {
    return rt_kept_handle_at(view->pinned, values, offset, RT_SLOT_STRING, RT_COUNTING_NEVER);
}
static inline rt_value rt_pinned_table_at(const rt_tables_view* view, const rt_value* values, uint16_t offset) {
    return rt_kept_handle_at(view->pinned, values, offset, RT_SLOT_TABLE, RT_COUNTING_NEVER);
}
static inline rt_value rt_pinned_function_at(const rt_tables_view* view, const rt_value* values, uint16_t offset) {
    return rt_kept_handle_at(view->pinned, values, offset, RT_SLOT_FUNCTION, RT_COUNTING_NEVER);
}
// rt_kept_handle_at for a slot whose values the compiler proved never or always count, as a checking build reads
// it: the handle's place among the pinned ones has to agree
static inline rt_value rt_checked_handle_at(const rt_tables_view* view, const rt_value* values, uint16_t offset,
                                            rt_slot_kind kind, rt_slot_counting counting) {
    rt_value found = rt_kept_handle_at(view->pinned, values, offset, kind, counting);
    if (found.tag == RT_NIL) return found;
    bool pinned = found.idx < rt_pinned_count(view->pinned, rt_kind_type(kind));
    if (pinned == ((found.tag & RT_COUNTED) != 0)) {
        rt_error("a %s %s in a slot the compiler proved holds %s ones only", pinned ? "pinned" : "counted",
                 rt_typename(found), pinned ? "counted" : "pinned");
    }
    return found;
}
static inline rt_value rt_checked_counted_table_at(const rt_tables_view* view, const rt_value* values, uint16_t offset) {
    return rt_checked_handle_at(view, values, offset, RT_SLOT_COUNTED_TABLE, RT_COUNTING_MAYBE);
}
static inline rt_value rt_function_at(const rt_tables_view* view, const rt_value* values, uint16_t offset) {
    return rt_handle_at(view->pinned, values, offset, RT_SLOT_FUNCTION);
}
static inline rt_value rt_truth_at(const rt_value* values, uint16_t offset) {
    uint8_t truth = RT_SLOT(values, uint8_t, offset);
    return truth ? (rt_value){.tag = RT_BOOL, .b = truth - 1u} : RT_NIL_V;
}
// what a slot holds as a value, borrowed, for a place of any kind
static inline rt_value rt_load(const rt_tables_view* view, const rt_value* values, uint32_t place) {
    uint16_t offset = RT_PLACE_OFFSET(place);
    switch (RT_PLACE_KIND(place)) {
        case RT_SLOT_BOXED: return RT_SLOT(values, rt_value, offset);
        case RT_SLOT_MAYBE_NUMBER: return rt_maybe_number_at(values, offset, RT_PLACE_BIT(place));
        case RT_SLOT_NUMBER: return RT_NUM_BITS(RT_SLOT(values, int32_t, offset));
        case RT_SLOT_TRUTH: return rt_truth_at(values, offset);
        case RT_SLOT_STRING: return rt_string_at(view, values, offset);
        case RT_SLOT_TABLE: return rt_table_at(view, values, offset);
        case RT_SLOT_COUNTED_TABLE: return rt_counted_table_at(view, values, offset);
        case RT_SLOT_FUNCTION: return rt_function_at(view, values, offset);
    }
    rt_error("not a slot kind: %u", (unsigned)RT_PLACE_KIND(place));
}
// what a row's place holds in t, nil where t's layout lacks the key
static inline rt_value rt_place_get(const rt_tables_view* view, rt_value t, uint32_t place) {
    return RT_PLACE_PRESENT(place) ? rt_load(view, rt_values_of(view, t), place) : RT_NIL_V;
}
// rt_place_get for a row whose places are all of one kind
static inline rt_value rt_place_get_as(const rt_tables_view* view, rt_value t, uint32_t place, rt_slot_kind kind) {
    if (!RT_PLACE_PRESENT(place)) return RT_NIL_V;
    return rt_load(view, rt_values_of(view, t), (place & ~(RT_PLACE_KIND_MASK << 24)) | (uint32_t)kind << 24);
}
// the number at a row's place in t, for a row of number slots in every layout
static inline int32_t rt_place_number(const rt_tables_view* view, rt_value t, uint32_t place) {
    return RT_SLOT(rt_values_of(view, t), int32_t, RT_PLACE_OFFSET(place));
}
static inline void rt_place_set_number(const rt_tables_view* view, rt_value t, uint32_t place, int32_t bits) {
    RT_SLOT(rt_values_of(view, t), int32_t, RT_PLACE_OFFSET(place)) = bits;
}
// What rt_inherit reads a key through: the rows of where the key is in each __index table's layout and where __index
// is in each metatable's, one in flash for each key, so a read passes one pointer
typedef struct {
    const uint32_t* key_row;
    const uint32_t* index_row;
    uint16_t key;
    uint16_t key_n;
    uint16_t index_n;
} rt_inherit_rows;
// t[key] where t itself lacks key, found through its metatables' __index tables
rt_value rt_inherit(rt_value t, const rt_inherit_rows* rows);
// a read's value, or when it is nil what rt_inherit finds
static inline rt_value rt_or_inherit(rt_value value, rt_value t, const rt_inherit_rows* rows) {
    return value.tag != RT_NIL ? value : rt_inherit(t, rows);
}
static inline uint16_t rt_meta_handle(const rt_tables_view* view, rt_value t) {
    return t.tag & RT_LOCAL ? t.local->header.meta : view->items[t.idx]->meta;
}
static inline bool rt_has_meta(const rt_tables_view* view, rt_value t) {
    return rt_meta_handle(view, t) != 0;
}
// the metatable of a table the compiler proved has one
static inline rt_value rt_meta_of(const rt_tables_view* view, rt_value t) {
    return rt_handle_value(view->pinned, RT_SLOT_TABLE, rt_meta_handle(view, t) - 1u);
}
// rt_meta_of, verified in a checking build
rt_value rt_checked_meta(rt_value t);
// a read's value, or when it is nil another read's, which the compiler made only of loads
static inline rt_value rt_or(rt_value value, rt_value other) {
    return value.tag != RT_NIL ? value : other;
}
// a read's value, or when it is nil what a full lookup finds, as a metatable may give more
static inline rt_value rt_or_get(rt_value value, rt_value t, uint16_t key) {
    return value.tag != RT_NIL ? value : rt_get(t, RT_CONST_STR(key));
}
static inline rt_value rt_value_at(const rt_value* values, uint16_t slot) {
    return values[slot];
}
static inline int32_t rt_number_at(const rt_value* values, uint16_t offset) {
    return RT_SLOT(values, int32_t, offset);
}
static inline void rt_put_number(rt_value* values, uint16_t offset, int32_t bits) {
    RT_SLOT(values, int32_t, offset) = bits;
}
static inline void rt_put_truth(rt_value* values, uint16_t offset, uint8_t truth) {
    RT_SLOT(values, uint8_t, offset) = truth;
}
// a handle into a slot of a kind that never counts, which has no reference to take or release
static inline void rt_put_handle(rt_value* values, uint16_t offset, uint16_t handle) {
    RT_SLOT(values, uint16_t, offset) = handle;
}
static inline void rt_put_maybe_bits(rt_value* values, uint16_t offset, uint8_t bit, int32_t bits) {
    RT_SLOT(values, int32_t, offset) = bits;
    RT_PRESENCE(values, offset, bit) |= 1u << (bit % 32u);
}
static inline void rt_put_maybe_number(rt_value* values, uint16_t offset, uint8_t bit, rt_value value) {
    if (value.tag == RT_NIL) {
        RT_PRESENCE(values, offset, bit) &= ~(1u << (bit % 32u));
        return;
    }
    rt_shape_maybe_number(values, offset, bit, value);
}
// args[0]:name(args[1..]) for the method the compiler read from args[0], borrowed, which the call holds while it runs
void rt_call_method(rt_value* out, uint8_t nout, rt_value method, uint16_t name, const rt_value* args, uint16_t nargs);
void rt_arith(rt_value* out, char op, rt_value a, rt_value b);  // op: + - * / \ % ^
void rt_unm_slow(rt_value* out, rt_value a);
static inline void rt_unm(rt_value* out, rt_value a) {
    if (a.tag != RT_NUM) {
        rt_unm_slow(out, a);
        return;
    }
    rt_value old = *out;
    *out = RT_NUM_BITS(rt_nneg(a.num.bits));
    rt_decref(old);
}
void rt_len(rt_value* out, rt_value a);
void rt_concat(rt_value* out, const rt_value* parts, uint8_t n);
// A string local that is built by appending: its bytes stay out of the intern table, and only a read of the local
// makes them a string. They start in the frame and move to the heap once they outgrow it.
typedef struct {
    uint8_t* heap;
    uint32_t cap;      // of heap
    uint32_t len;
    bool stale;        // a whole string was stored: its bytes are in str, not here
    rt_value str;      // the string the local holds, kept until the next append
    uint8_t place[16];
} rt_builder;
void rt_builder_set(rt_builder* b, rt_value s);
void rt_builder_append(rt_builder* b, rt_value part);
void rt_builder_byte(rt_builder* b, uint8_t c);
rt_value rt_builder_string(rt_builder* b);   // borrowed from the builder until its next change
void rt_builder_clear(rt_builder* b);
void rt_builder_free(rt_builder* b);
bool rt_eq(rt_value a, rt_value b);
bool rt_lt(rt_value a, rt_value b);
bool rt_le(rt_value a, rt_value b);
static inline bool rt_truthy(rt_value v) {
    return !(v.tag == RT_NIL || (v.tag == RT_BOOL && !v.b));
}
// a number operand is read inline; the slow path coerces strings and raises the error
fix32_t rt_tonumber_arith_slow(rt_value v);
// forced inline: lbw calls this only for operands it couldn't prove are numbers, which mostly still are, so each
// site keeps the tag test and only coercion costs a call; left to itself, -Os would often make every read a call
static inline __attribute__((always_inline)) fix32_t rt_tonumber_arith(rt_value v) {
    return v.tag == RT_NUM ? v.num : rt_tonumber_arith_slow(v);
}
// an operand that can't be a string has nothing to coerce, so anything but a number is an error; one shared call
// that never returns, so the compiler can move every site's failure out of the way
_Noreturn void rt_arith_fail(uint32_t tag);
// forced inline as rt_tonumber_arith is
static inline __attribute__((always_inline)) fix32_t rt_arith_num(rt_value v) {
    if (v.tag != RT_NUM) rt_arith_fail(v.tag);
    return v.num;
}
// a numeric for's start, limit or step (`what`), which a string that spells a number may also be
fix32_t rt_for_number_slow(rt_value v, const char* what);
static inline fix32_t rt_for_number(rt_value v, const char* what) {
    return v.tag == RT_NUM ? v.num : rt_for_number_slow(v, what);
}
// How many steps a numeric for of these 16.16 bits runs, counting its counter as the compiled loop does; past the
// most elements an array can hold, just one more than that, which is all a table grown by the loop needs to know.
static inline int32_t rt_for_steps(int32_t start, int32_t limit, int32_t step) {
    if (step == 0 || (step > 0 ? start > limit : start < limit)) return 0;
    // the distance and the step as magnitudes, both of which fit 32 unsigned bits, for a 32-bit division: carts can't
    // call a 64-bit one (picopico's cart_vector.py)
    uint32_t span = step > 0 ? (uint32_t)limit - (uint32_t)start : (uint32_t)start - (uint32_t)limit;
    uint32_t stride = step > 0 ? (uint32_t)step : -(uint32_t)step;
    uint32_t beyond_first = span / stride;
    return beyond_first >= 0x10000 ? 0x10000 : (int32_t)beyond_first + 1;
}
// Room in a table's array (nil is left alone, as add leaves it) for n more elements after its last, or for n in
// all, before a loop that grows it by that many: one buffer of that size instead of doubling to it. Room is all
// it gives, so the loop's own writes still say what the table holds; a count past what an array can hold is left
// for those writes to refuse where they would.
void rt_reserve_appends(rt_value t, int32_t n);
void rt_reserve_elements(rt_value t, int32_t n);
void rt_bitop(rt_value* out, char op, rt_value a, rt_value b);     // op: & | ^ < (shl) > (shr) l (lshr) L (rotl) R (rotr)
void rt_bnot(rt_value* out, rt_value a);
void rt_tostring(rt_value* out, rt_value v);


// number fast paths; everything else goes through the generic functions above
static inline void rt_add(rt_value* out, rt_value a, rt_value b) {
    if (a.tag == RT_NUM && b.tag == RT_NUM) {
        rt_value old = *out;
        *out = RT_NUM_BITS(rt_nadd(a.num.bits, b.num.bits));
        rt_decref(old);
        return;
    }
    rt_arith(out, '+', a, b);
}
static inline void rt_sub(rt_value* out, rt_value a, rt_value b) {
    if (a.tag == RT_NUM && b.tag == RT_NUM) {
        rt_value old = *out;
        *out = RT_NUM_BITS(rt_nsub(a.num.bits, b.num.bits));
        rt_decref(old);
        return;
    }
    rt_arith(out, '-', a, b);
}
static inline bool rt_lt_fast(rt_value a, rt_value b) {
    if (a.tag == RT_NUM && b.tag == RT_NUM) return a.num.bits < b.num.bits;
    return rt_lt(a, b);
}
static inline bool rt_le_fast(rt_value a, rt_value b) {
    if (a.tag == RT_NUM && b.tag == RT_NUM) return a.num.bits <= b.num.bits;
    return rt_le(a, b);
}
static inline bool rt_eq_fast(rt_value a, rt_value b) {
    if (a.tag != b.tag) return rt_is_table(a) && rt_is_table(b) && rt_eq(a, b);
    if (!rt_is_table(a)) return a.idx == b.idx;   // strings are interned, so ids compare contents
    return rt_eq(a, b);
}

// ---- raw fixed-point arithmetic, for values the compiler proved to be numbers ----
static inline int32_t rt_nmul(int32_t a, int32_t b) { return (int32_t)(((int64_t)a * b) >> 16); }
// Division by a constant, the usual case (x % 16, x \ 8, x / 2), is written out by the compiler, which reduces it to
// shifts and masks; by anything else it's a call to one copy, as dividing 48 bits and pico-8's clamping are too much to
// repeat wherever a cart divides.
static __attribute__((unused)) int32_t rt_ndiv(int32_t a, int32_t b) { return fix32_div(fix32_from_bits(a), fix32_from_bits(b)).bits; }
static __attribute__((unused)) int32_t rt_nidiv(int32_t a, int32_t b) { return fix32_fdiv(fix32_from_bits(a), fix32_from_bits(b)).bits; }
static __attribute__((unused)) int32_t rt_nmod(int32_t a, int32_t b) { return fix32_mod(fix32_from_bits(a), fix32_from_bits(b)).bits; }
// ^ is the only arithmetic on numbers too big to compile into every cart
int32_t rt_npow(int32_t a, int32_t b);

// ---- argument helpers for builtins ----
static inline rt_value rt_arg(const rt_value* args, uint16_t nargs, uint16_t i) {
    return i < nargs ? args[i] : RT_NIL_V;
}
// a number argument is read inline; the slow paths handle nil, defaults, coercion and errors
int16_t rt_arg_int_slow(const rt_value* args, uint16_t nargs, uint16_t i);
int16_t rt_arg_opt_int_slow(const rt_value* args, uint16_t nargs, uint16_t i, int16_t dflt);
int16_t rt_int_value(rt_value v);
int16_t rt_opt_int_value(rt_value v, int16_t dflt);
// A builtin's number argument as pico-8 reads it, which is never an error: nil is the default, a string that spells
// a number is that number, and anything else is 0. Numbers are read inline.
fix32_t rt_num_slow(rt_value v, fix32_t dflt);
static inline fix32_t rt_num_value(rt_value v, fix32_t dflt) {
    return v.tag == RT_NUM ? v.num : rt_num_slow(v, dflt);
}
static inline int16_t rt_arg_int(const rt_value* args, uint16_t nargs, uint16_t i) {
    return i < nargs && args[i].tag == RT_NUM ? args[i].num.i : rt_arg_int_slow(args, nargs, i);
}
static inline int16_t rt_arg_opt_int(const rt_value* args, uint16_t nargs, uint16_t i, int16_t dflt) {
    return i < nargs && args[i].tag == RT_NUM ? args[i].num.i : rt_arg_opt_int_slow(args, nargs, i, dflt);
}
static inline fix32_t rt_arg_num(const rt_value* args, uint16_t nargs, uint16_t i, fix32_t dflt) {
    return rt_num_value(rt_arg(args, nargs, i), dflt);
}
// The _or helpers read a number argument as pico-8's console functions read theirs, by how many arguments the call
// passes: only one it doesn't pass is `absent`, and one it passes reads as a number, nil as 0. The opt helpers above
// take nil for their default too, as Lua's optional arguments do (unpack's, sub's, map's sizes).
static inline int16_t rt_arg_int_or(const rt_value* args, uint16_t nargs, uint16_t i, int16_t absent) {
    return i < nargs ? rt_arg_int(args, nargs, i) : absent;
}
static inline fix32_t rt_arg_num_or(const rt_value* args, uint16_t nargs, uint16_t i, fix32_t absent) {
    return i < nargs ? rt_num_value(args[i], __ZERO) : absent;
}
bool rt_arg_opt_bool(const rt_value* args, uint16_t nargs, uint16_t i, bool dflt);

// ---- console hooks, implemented by the engine (or the test host) ----
uint8_t rt_peek(uint16_t addr);
// tostr of a table, function or coroutine, whose address the compiler's runtime can't give as the cart's
void rt_address_shown(void);
// pico-8's @ (1 byte), % (2 bytes) and $ (4 bytes, as 16.16) peek operators
void rt_peek_op(rt_value* out, uint8_t size, rt_value addr);

// ---- debugging and tests ----
uint16_t rt_debug_tables_used(void);
#ifdef ESP_PLATFORM
uint8_t rt_debug_hot_external(void);
uint16_t rt_debug_tables_internal(void);
void rt_debug_pool(void);
#endif
// what the pools and the heap handed out since the cart started: "pool use ..." lines per size class, then
// "heap use outside the pools: N blocks", then a "tables: ..." line of what the live tables take
void rt_debug_heap_use(void);
uint16_t rt_debug_strings_used(void);
uint16_t rt_debug_closures_used(void);
// every live table, string, closure, box and coroutine the cart made
uint32_t rt_debug_objects_used(void);
uint16_t rt_debug_max_refcount(void);
void rt_print_value(rt_value v);   // printh's format, with a trailing newline
// a value other than a string as pico-8's tostr and printh write it: [nil], [table], [function], [thread], or the
// number or boolean; buf holds 32 bytes
void rt_tostr_text(rt_value v, char* buf);

void rt_all_check(rt_value t);
void rt_pairs_check(rt_value t);
void rt_ipairs_check(rt_value t);
void rt_next_check(rt_value t);
void rt_inext_check(rt_value t);
// the next element, lent from *last, which keeps it to find its place again should the loop's body move it
rt_value rt_all_next(rt_value t, int32_t* cursor, rt_value* last);
// borrowed; for a loop that can't write the table's integer keys, so no element can move or go
rt_value rt_all_next_borrowed(rt_value t, int32_t* cursor);
// all() over a string (or nil): each character as a string of one, from the position the cursor holds on
rt_value rt_all_next_string(rt_value s, int32_t* cursor);
// how many steps all() takes over a table, string or nil
uint16_t rt_all_length(rt_value t);
rt_value rt_std_all(rt_value t);
rt_value rt_std_add(rt_value t, rt_value v);
rt_value rt_std_insert(rt_value t, rt_value v, rt_value position);
rt_value rt_std_add_args(const rt_value* args, uint16_t nargs);
int32_t rt_rnd_limit(int32_t limit);
// the random number generator's state, which the console shows to carts in memory
typedef struct {
    uint32_t hi, lo;
} rt_rng;
rt_rng rt_rng_state(void);
void rt_rng_state_set(rt_rng state);
int32_t rt_std_rnd_number(rt_value a);
rt_value rt_std_rnd(rt_value a);
rt_value rt_std_pack(const rt_value* args, uint16_t nargs);
// sub, chr and ord for a call that wants at most one result, which is the generic entry's first: sub and chr give
// it owned, nil where sub gives nothing; ord's position and count are numbers, 1 when the call leaves them out
rt_value rt_std_sub(rt_value s, rt_value first, rt_value last);
rt_value rt_std_chr(rt_value code);
rt_value rt_std_ord(rt_value s, int32_t at, int32_t count);
// tonum of one value: its number, or nil where tonum gives nothing
rt_value rt_std_tonum(rt_value v);
// tonum of parts[0] .. parts[1] .. ..., read from their bytes without making the string they join into
rt_value rt_tonum_joined(const rt_value* parts, uint8_t n);
rt_value rt_std_setmetatable(rt_value t, rt_value meta);
rt_value rt_std_getmetatable(rt_value t);
// getmetatable of what the compiler proved has no metatable holding __metatable
rt_value rt_raw_getmetatable(rt_value t);
rt_value rt_std_rawget(rt_value t, rt_value key);
rt_value rt_std_rawset(rt_value t, rt_value key, rt_value value);
rt_value rt_std_rawequal(rt_value a, rt_value b);
int32_t rt_std_rawlen(rt_value v);

// The math builtins on values the compiler couldn't prove are numbers: the number case compiles into the cart and
// is never exported, and only other values call into the runtime, which reads them as pico-8 does (rt_num_slow).
// sqrt, sin, cos and atan2 then call the runtime's fix32 functions, which are too big, or have a table, to copy
// into every cart.
static inline int32_t rt_std_flr(rt_value a) {
    return fix32_flr(rt_num_value(a, __ZERO)).bits;
}
static inline int32_t rt_std_ceil(rt_value a) {
    return fix32_ceil(rt_num_value(a, __ZERO)).bits;
}
static inline int32_t rt_std_abs(rt_value a) {
    return fix32_abs(rt_num_value(a, __ZERO)).bits;
}
static inline int32_t rt_std_sgn(rt_value a) {
    return fix32_sign(rt_num_value(a, __ZERO)).bits;
}
static inline int32_t rt_std_sqrt(rt_value a) {
    return fix32_sqrt(rt_num_value(a, __ZERO)).bits;
}
static inline int32_t rt_std_sin(rt_value a) {
    return fix32_sin(rt_num_value(a, __ZERO)).bits;
}
static inline int32_t rt_std_cos(rt_value a) {
    return fix32_cos(rt_num_value(a, __ZERO)).bits;
}
static inline int32_t rt_std_min(rt_value a, rt_value b) {
    int32_t a_bits = rt_num_value(a, __ZERO).bits;
    int32_t b_bits = rt_num_value(b, __ZERO).bits;
    return a_bits < b_bits ? a_bits : b_bits;
}
static inline int32_t rt_std_max(rt_value a, rt_value b) {
    int32_t a_bits = rt_num_value(a, __ZERO).bits;
    int32_t b_bits = rt_num_value(b, __ZERO).bits;
    return a_bits > b_bits ? a_bits : b_bits;
}
static inline int32_t rt_std_mid(rt_value a, rt_value b, rt_value c) {
    int32_t a_bits = rt_num_value(a, __ZERO).bits;
    int32_t b_bits = rt_num_value(b, __ZERO).bits;
    int32_t c_bits = rt_num_value(c, __ZERO).bits;
    int32_t x = a_bits, y = b_bits, z = c_bits;
    return (x > y) ? ((y > z) ? y : (x > z ? z : x)) : ((x > z) ? x : (y > z ? z : y));
}
static inline int32_t rt_std_atan2(rt_value x, rt_value y) {
    return fix32_atan2(rt_num_value(x, __ZERO), rt_num_value(y, __ZERO)).bits;
}
static inline int32_t rt_std_band(rt_value a, rt_value b) {
    return fix32_band(rt_num_value(a, __ZERO), rt_num_value(b, __ZERO)).bits;
}
static inline int32_t rt_std_bor(rt_value a, rt_value b) {
    return fix32_bor(rt_num_value(a, __ZERO), rt_num_value(b, __ZERO)).bits;
}
static inline int32_t rt_std_bxor(rt_value a, rt_value b) {
    return fix32_bxor(rt_num_value(a, __ZERO), rt_num_value(b, __ZERO)).bits;
}
static inline int32_t rt_std_shl(rt_value a, rt_value b) {
    return fix32_shl(rt_num_value(a, __ZERO), rt_num_value(b, __ZERO)).bits;
}
static inline int32_t rt_std_shr(rt_value a, rt_value b) {
    return fix32_shr(rt_num_value(a, __ZERO), rt_num_value(b, __ZERO)).bits;
}
static inline int32_t rt_std_lshr(rt_value a, rt_value b) {
    return fix32_lshr(rt_num_value(a, __ZERO), rt_num_value(b, __ZERO)).bits;
}
static inline int32_t rt_std_rotl(rt_value a, rt_value b) {
    return fix32_rotl(rt_num_value(a, __ZERO), rt_num_value(b, __ZERO)).bits;
}
static inline int32_t rt_std_rotr(rt_value a, rt_value b) {
    return fix32_rotr(rt_num_value(a, __ZERO), rt_num_value(b, __ZERO)).bits;
}
static inline int32_t rt_std_bnot(rt_value a) {
    return fix32_bnot(rt_num_value(a, __ZERO)).bits;
}

// Bumped whenever what carts and the firmware pass between them changes without changing the names below (a
// value's layout, how it's passed): carts built for another number would load and then misbehave.
#define RT_ABI 22

// Every out-of-line symbol compiled carts may reference: the ELF loader resolves carts against this list,
// so a function added above but missing here fails to load instead of linking against garbage.
// The static inline helpers compile into each cart, the small fix32 operations (fix32.h) among them.
#define RT_EXPORTS(X) \
    X(rt_incref_obj) X(rt_decref_obj) X(rt_box_new) X(rt_box_incref) X(rt_box_decref) X(rt_error) X(rt_typename) X(rt_check_kind) X(rt_check_empty) \
    X(rt_register_cart_strs) X(rt_register_closures) X(rt_str_new) X(rt_str_data) X(rt_str_len) \
    X(rt_register_arena) X(rt_arena_next) X(rt_arena_rewound) X(rt_arena_check_free) \
    X(rt_table_new) X(rt_table_new_typed) X(rt_tables_from_data) X(rt_shape_begin) X(rt_array_begin) X(rt_shape_new) X(rt_array_new) X(rt_values_from_nums) X(rt_values_from_strs) X(rt_array_trim) X(rt_get_num) X(rt_set_num) X(rt_checked_elements) X(rt_checked_element) X(rt_check_elements) X(rt_set_element_boxed) X(rt_set_element_number) X(rt_set_element_handle) X(rt_set_element_truth) X(rt_append_boxed) X(rt_append_number) X(rt_append_handle) X(rt_append_truth) X(rt_append_boxed_owned) X(rt_append_handle_owned) X(rt_all_next_borrowed_boxed) X(rt_all_next_borrowed_number) X(rt_all_next_borrowed_handle) X(rt_all_next_borrowed_truth) X(rt_all_next_boxed) X(rt_all_next_number) X(rt_all_next_handle) X(rt_all_next_truth) X(rt_array_values) X(rt_array_remove) X(rt_reserve_appends) X(rt_reserve_elements) X(rt_shape_refs) X(rt_shape_given) X(rt_checked_values) X(rt_checked_place) X(rt_checked_meta) X(rt_inherit) X(rt_put) X(rt_put_owned) X(rt_register_tables) X(rt_pin_table) X(rt_register_env) X(rt_index_fail) X(rt_call_method) X(rt_rawget) X(rt_rawset) X(rt_rawlen) X(rt_next) X(rt_pairs_next) X(rt_pairs_next_borrowed) X(rt_ipairs_next) X(rt_ipairs_next_borrowed) X(rt_setmetatable) X(rt_getmetatable) \
    X(rt_table_setlist) X(rt_table_listed) X(rt_keep_sizes) X(rt_table_sizes) X(rt_closure_new) X(rt_closure_get) X(rt_closure_static) X(rt_call) X(rt_call_fails) X(rt_method_call) \
    X(rt_return) X(rt_index) X(rt_get) X(rt_setindex) X(rt_arith) X(rt_unm_slow) X(rt_len) X(rt_concat) X(rt_builder_set) X(rt_builder_append) X(rt_builder_byte) X(rt_builder_string) X(rt_builder_clear) X(rt_builder_free) X(rt_eq) X(rt_lt) \
    X(rt_le) X(rt_tonumber_arith_slow) X(rt_arith_fail) X(rt_for_number_slow) X(rt_bitop) X(rt_bnot) X(rt_tostring) X(rt_peek_op) \
    X(rt_arg_int_slow) X(rt_arg_opt_int_slow) X(rt_arg_opt_bool) \
    X(rt_npow) X(rt_expand_results) X(rt_expand_values) X(rt_expand_end) X(rt_expand_drop) X(rt_values_keep) X(rt_values_drop) X(rt_frame_enter) X(rt_frame_leave) \
    X(rt_rcall) X(rt_rmethod_call) X(rt_rcall_static) X(rt_yield_point) X(rt_unwind_head) X(rt_check_outside_coroutines) X(rt_tail_value) X(rt_tail_method) X(rt_tail_static) X(rt_tail_call) \
    X(rt_all_check) X(rt_pairs_check) X(rt_ipairs_check) X(rt_next_check) X(rt_inext_check) X(rt_all_next) X(rt_all_next_borrowed) X(rt_all_next_string) X(rt_all_length) X(rt_std_all) \
    X(rt_std_add) X(rt_std_insert) X(rt_std_add_args) X(rt_rnd_limit) X(rt_std_rnd_number) X(rt_std_rnd) \
    X(rt_std_pack) X(rt_std_sub) X(rt_std_chr) X(rt_std_ord) X(rt_std_tonum) X(rt_tonum_joined) X(rt_std_setmetatable) X(rt_std_getmetatable) X(rt_raw_getmetatable) X(rt_std_rawget) X(rt_std_rawset) X(rt_std_rawequal) X(rt_std_rawlen) \
    X(rt_num_slow) X(fix32_atan2) \
    X(fix32_sqrt) X(fix32_sin) X(fix32_cos)

#endif
