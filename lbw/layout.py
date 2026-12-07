"""Where a table constructor's string keys land in the hash part, worked out at compile time.

This mirrors the runtime (rt/rt.c): a key hashes by its handle, handle c is the one-byte string c, and a cart's
other constant strings are interned next and in order, so constant i is handle CHAR_STRS + i; a table built for n keyed fields gets the smallest
power-of-two capacity from 4 with room to spare, and keys go to the first free slot from their hash. A
constructor whose keys are all constant strings can then be built by placing each key and value straight
into its slot. tests/test_lbw_layout.py checks the result against the runtime's own inserts.
"""

RT_STR_PINNED = 4   # the runtime's tag for the cart's constant strings, which are pinned, and the hash mixes in
CHAR_STRS = 256   # rt.h's RT_CHAR_STRS
# rt_layout counts its keys and indexes its slots with uint8_t
MAX_KEYS = 192
# rt_array_begin counts a constructor's elements with uint16_t
MAX_ELEMENTS = 0xFFFF


def home_slot(handle: int, cap: int) -> int:
    bits = handle ^ (handle >> 16)
    return (((bits ^ (RT_STR_PINNED << 28)) * 2654435761) & 0xFFFFFFFF) >> (33 - cap.bit_length())


def capacity(nhash: int) -> int:
    cap = 4
    while cap * 3 < nhash * 4:
        cap *= 2
    return cap


def layout(handles: list[int]) -> tuple[int, list[int]]:
    """The hash capacity, and each key's slot, for constant keys inserted in this order into a new table."""
    assert len(set(handles)) == len(handles), "a constructor that repeats a key keeps the last value only"
    cap = capacity(len(handles))
    taken = [False] * cap
    slots = []
    for handle in handles:
        i = home_slot(handle, cap)
        while taken[i]:
            i = (i + 1) & (cap - 1)
        taken[i] = True
        slots.append(i)
    return cap, slots
