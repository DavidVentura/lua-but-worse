// generated from lbw/slots.py by python -m lbw.slots, which tests/test_lbw_slots.py checks; do not edit
#ifndef RT_SLOT_KINDS_H
#define RT_SLOT_KINDS_H
// what a slot or an array part's element holds, in the order a layout keeps its slots
typedef enum {
    RT_SLOT_BOXED,
    RT_SLOT_MAYBE_NUMBER,
    RT_SLOT_NUMBER,
    RT_SLOT_STRING,
    RT_SLOT_TABLE,
    RT_SLOT_COUNTED_TABLE,
    RT_SLOT_FUNCTION,
    RT_SLOT_PINNED_STRING,
    RT_SLOT_PINNED_TABLE,
    RT_SLOT_PINNED_FUNCTION,
    RT_SLOT_TRUTH,
} rt_slot_kind;
#define RT_SLOT_KINDS 11
// how a kind keeps a value: as itself, as a fix32's bits, as its handle plus one (0 for nil), or as a byte
typedef enum { RT_REPR_BOXED, RT_REPR_WORD, RT_REPR_HANDLE, RT_REPR_BYTE } rt_slot_repr;
// whether the values a kind holds count references: never, as each one's tag says, or always
typedef enum { RT_HOLDS_NEVER_COUNTED, RT_HOLDS_TAG_SAYS, RT_HOLDS_ALWAYS_COUNTED } rt_slot_holds;
// the kinds whose values may hold a reference, which a table's release bits and destroy then look at
#define RT_KINDS_RELEASED (1u << RT_SLOT_BOXED \
    | 1u << RT_SLOT_STRING \
    | 1u << RT_SLOT_TABLE \
    | 1u << RT_SLOT_COUNTED_TABLE \
    | 1u << RT_SLOT_FUNCTION)
// the kinds kept as handles
#define RT_KINDS_HANDLE (1u << RT_SLOT_STRING \
    | 1u << RT_SLOT_TABLE \
    | 1u << RT_SLOT_COUNTED_TABLE \
    | 1u << RT_SLOT_FUNCTION \
    | 1u << RT_SLOT_PINNED_STRING \
    | 1u << RT_SLOT_PINNED_TABLE \
    | 1u << RT_SLOT_PINNED_FUNCTION)
static inline __attribute__((always_inline)) rt_slot_repr rt_kind_repr(rt_slot_kind kind) {
    switch (kind) {
        case RT_SLOT_BOXED: return RT_REPR_BOXED;
        case RT_SLOT_MAYBE_NUMBER: return RT_REPR_WORD;
        case RT_SLOT_NUMBER: return RT_REPR_WORD;
        case RT_SLOT_STRING: return RT_REPR_HANDLE;
        case RT_SLOT_TABLE: return RT_REPR_HANDLE;
        case RT_SLOT_COUNTED_TABLE: return RT_REPR_HANDLE;
        case RT_SLOT_FUNCTION: return RT_REPR_HANDLE;
        case RT_SLOT_PINNED_STRING: return RT_REPR_HANDLE;
        case RT_SLOT_PINNED_TABLE: return RT_REPR_HANDLE;
        case RT_SLOT_PINNED_FUNCTION: return RT_REPR_HANDLE;
        case RT_SLOT_TRUTH: return RT_REPR_BYTE;
    }
    rt_error("not a slot kind: %u", (unsigned)kind);
}
static inline __attribute__((always_inline)) rt_slot_holds rt_kind_holds(rt_slot_kind kind) {
    switch (kind) {
        case RT_SLOT_BOXED: return RT_HOLDS_TAG_SAYS;
        case RT_SLOT_MAYBE_NUMBER: return RT_HOLDS_NEVER_COUNTED;
        case RT_SLOT_NUMBER: return RT_HOLDS_NEVER_COUNTED;
        case RT_SLOT_STRING: return RT_HOLDS_TAG_SAYS;
        case RT_SLOT_TABLE: return RT_HOLDS_TAG_SAYS;
        case RT_SLOT_COUNTED_TABLE: return RT_HOLDS_ALWAYS_COUNTED;
        case RT_SLOT_FUNCTION: return RT_HOLDS_TAG_SAYS;
        case RT_SLOT_PINNED_STRING: return RT_HOLDS_NEVER_COUNTED;
        case RT_SLOT_PINNED_TABLE: return RT_HOLDS_NEVER_COUNTED;
        case RT_SLOT_PINNED_FUNCTION: return RT_HOLDS_NEVER_COUNTED;
        case RT_SLOT_TRUTH: return RT_HOLDS_NEVER_COUNTED;
    }
    rt_error("not a slot kind: %u", (unsigned)kind);
}
// the type of a handle kind's values, nil for the kinds that keep no handle
static inline __attribute__((always_inline)) rt_type rt_kind_type(rt_slot_kind kind) {
    switch (kind) {
        case RT_SLOT_BOXED: return RT_TYPE_NIL;
        case RT_SLOT_MAYBE_NUMBER: return RT_TYPE_NIL;
        case RT_SLOT_NUMBER: return RT_TYPE_NIL;
        case RT_SLOT_STRING: return RT_TYPE_STR;
        case RT_SLOT_TABLE: return RT_TYPE_TAB;
        case RT_SLOT_COUNTED_TABLE: return RT_TYPE_TAB;
        case RT_SLOT_FUNCTION: return RT_TYPE_FUN;
        case RT_SLOT_PINNED_STRING: return RT_TYPE_STR;
        case RT_SLOT_PINNED_TABLE: return RT_TYPE_TAB;
        case RT_SLOT_PINNED_FUNCTION: return RT_TYPE_FUN;
        case RT_SLOT_TRUTH: return RT_TYPE_NIL;
    }
    rt_error("not a slot kind: %u", (unsigned)kind);
}
// the bytes a value of the kind takes in an array part
static inline __attribute__((always_inline)) uint8_t rt_kind_size(rt_slot_kind kind) {
    switch (kind) {
        case RT_SLOT_BOXED: return sizeof(rt_value);
        case RT_SLOT_MAYBE_NUMBER: return 4;
        case RT_SLOT_NUMBER: return 4;
        case RT_SLOT_STRING: return 2;
        case RT_SLOT_TABLE: return 2;
        case RT_SLOT_COUNTED_TABLE: return 2;
        case RT_SLOT_FUNCTION: return 2;
        case RT_SLOT_PINNED_STRING: return 2;
        case RT_SLOT_PINNED_TABLE: return 2;
        case RT_SLOT_PINNED_FUNCTION: return 2;
        case RT_SLOT_TRUTH: return 1;
    }
    rt_error("not a slot kind: %u", (unsigned)kind);
}
#endif
