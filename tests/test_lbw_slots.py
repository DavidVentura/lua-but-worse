import pytest

from lbw.lattice import FALSE, FUN, NIL, NONE, NUM, STR, TAB, THREAD, TRUE
from lbw.slots import SlotKind, arrange, arrangements, slot_kind


@pytest.mark.parametrize('kinds, expected', [
    (NUM, SlotKind.NUMBER),
    (NUM | NIL, SlotKind.MAYBE_NUMBER),
    (STR, SlotKind.STRING),
    (STR | NIL, SlotKind.STRING),
    (TAB | NIL, SlotKind.TABLE),
    (FUN, SlotKind.FUNCTION),
    (TRUE, SlotKind.TRUTH),
    (NIL | FALSE | TRUE, SlotKind.TRUTH),
    (NIL, SlotKind.TRUTH),
    (NUM | STR, SlotKind.BOXED),
    (STR | TAB | NIL, SlotKind.BOXED),
    (NUM | FALSE, SlotKind.BOXED),
    (THREAD, SlotKind.BOXED),
    (NONE, SlotKind.BOXED),
])
def test_a_slot_kind_follows_from_what_its_key_can_hold(kinds, expected):
    assert slot_kind(kinds) == expected


def test_slots_are_sorted_by_kind_keeping_the_order_of_keys_of_one_kind():
    keys = (b"name", b"x", b"y", b"held", b"alive", b"timer")
    kinds = (SlotKind.STRING, SlotKind.NUMBER, SlotKind.NUMBER, SlotKind.BOXED, SlotKind.TRUTH,
             SlotKind.MAYBE_NUMBER)
    layout = arrange(keys, kinds)
    assert layout.keys == (b"held", b"timer", b"x", b"y", b"name", b"alive")
    assert layout.kinds == (SlotKind.BOXED, SlotKind.MAYBE_NUMBER, SlotKind.NUMBER, SlotKind.NUMBER,
                            SlotKind.STRING, SlotKind.TRUTH)
    assert [layout.keys[layout.slots[i]] for i in range(len(keys))] == list(keys)


def test_constructors_with_the_same_keys_share_a_layout_holding_what_either_holds():
    keys = (b"x", b"label")
    layouts = arrangements({1: keys, 2: keys, 3: (b"x",)}, {1: (NUM, STR), 2: (NUM | NIL, STR), 3: (STR,)})
    assert layouts[keys].kinds == (SlotKind.MAYBE_NUMBER, SlotKind.STRING)
    assert layouts[(b"x",)].kinds == (SlotKind.STRING,)
