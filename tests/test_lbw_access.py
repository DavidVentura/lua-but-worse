from dataclasses import replace

from lbw.access import Absence, Exact, Fixed, Global, Inherit, MERGED_SLOTS, Metatables, Missing, Read, Rows, Tables, \
    Through, Write, merged_keys, read, write
from lbw.ir import IndexMode


def tables(keys, held=(), metatables=None, handlers=None):
    """Tables of these sites' keys; held (site, key) pairs can be outside a layout, metatables maps a site to its
    metatables' sites and handlers a (site, name) to its handler tables' sites, None for a function."""
    metatables = metatables or {}
    handlers = handlers or {}

    def handled(sites, name):
        found = set()
        for site in sites:
            got = handlers.get((site, name), frozenset())
            if got is None:
                return None
            found |= got
        return frozenset(found)

    return Tables(keys, frozenset(keys) | {4, 7}, lambda site, key: (site, key) in held,
                  lambda site: metatables.get(site, frozenset()), handled)


def test_one_layout_reads_its_slot_and_several_read_a_row():
    known = tables({1: (b"x", b"y"), 2: (b"y", b"x"), 3: (b"x", b"z")})
    assert read(frozenset({1, 2}), b"x", known) == Read(b"x", Exact(1), Absence.NIL, frozenset({1, 2}))
    assert read(frozenset({1, 3}), b"x", known) == Read(b"x", Rows((1, 3)), Absence.NIL, frozenset({1, 3}))
    # one table of each layout stands for the others
    assert read(frozenset({1, 2, 3}), b"z", known) == Read(b"z", Rows((1, 3)), Absence.NIL, frozenset({1, 2, 3}))


def test_a_key_no_layout_has_is_nil_only_when_nothing_can_put_it_elsewhere():
    assert read(frozenset({1}), b"w", tables({1: (b"x",)})) == Read(b"w", Missing(), Absence.NIL, frozenset({1}))
    assert read(frozenset({1}), b"w", tables({1: (b"x",)}, held={(1, b"w")})).absent == Absence.LOOKUP
    # a layout having the key keeps it in its slot, so what puts it elsewhere in the others doesn't matter there
    assert read(frozenset({1, 2}), b"x", tables({1: (b"x",), 2: (b"y",)}, held={(1, b"x")})).absent == Absence.NIL


def test_tables_no_constructor_builds_take_the_generic_access():
    # 4 is a constructor of no keys, whose tables of no layout a row gives its first entry
    assert read(frozenset({1, 4}), b"x", tables({1: (b"x",)})) == Read(b"x", Rows((1, 4)), Absence.NIL, frozenset({1, 4}))
    assert read(frozenset({1, 4}), b"w", tables({1: (b"x",)})) == Read(b"w", Missing(), Absence.NIL, frozenset({1, 4}))
    # 9 is a builtin's, such as split's
    assert read(frozenset({1, 9}), b"w", tables({1: (b"x",)})) is None
    assert read(frozenset(), b"x", tables({1: (b"x",)})) is None
    assert write(frozenset({1}), b"w", tables({1: (b"x",)})) is None


def test_an_index_function_leaves_absent_reads_to_the_runtime():
    known = tables({1: (b"x",), 5: (b"__index",)}, metatables={1: frozenset({5})}, handlers={(1, b"__index"): None})
    assert read(frozenset({1}), b"y", known).absent == Absence.LOOKUP


def test_a_class_without_the_key_reads_nil():
    known = tables({1: (b"x",), 5: (b"__index",), 6: (b"m",)}, metatables={1: frozenset({5})},
                   handlers={(1, b"__index"): frozenset({6})})
    assert read(frozenset({1}), b"q", known).absent == Absence.NIL


def test_absent_reads_follow_index_tables():
    known = tables({1: (b"x",), 5: (b"__index",), 6: (b"m", b"x")}, metatables={1: frozenset({5})},
                   handlers={(1, b"__index"): frozenset({6})})
    found = read(frozenset({1}), b"m", known)
    assert found == Read(b"m", Missing(), Inherit(Read(b"__index", Exact(5), Absence.NIL, frozenset({5})),
                                                   Read(b"m", Exact(6), Absence.NIL, frozenset({6}))), frozenset({1}))
    # a nil own slot asks the class too
    assert isinstance(read(frozenset({1}), b"x", known).absent, Inherit)


def test_index_tables_of_no_layout_take_the_runtime_lookup_from_there():
    known = tables({1: (b"x",), 5: (b"__index",)}, metatables={1: frozenset({5})},
                   handlers={(1, b"__index"): frozenset({0})})
    assert read(frozenset({1}), b"g", known).absent == Inherit(Read(b"__index", Exact(5), Absence.NIL, frozenset({5})),
                                                               Read(b"g", Missing(), Absence.LOOKUP, frozenset({0})))


def test_a_metatable_whose_index_can_be_outside_its_layout_leaves_reads_to_the_runtime():
    known = tables({1: (b"x",), 5: (b"a",), 6: (b"m",)}, held={(5, b"__index")}, metatables={1: frozenset({5})},
                   handlers={(1, b"__index"): frozenset({6})})
    assert read(frozenset({1}), b"m", known).absent == Absence.LOOKUP


def test_writes_ask_newindex_only_when_a_metatable_can_have_one():
    known = tables({1: (b"x",), 2: (b"x", b"y")}, handlers={(2, b"__newindex"): None})
    assert write(frozenset({1}), b"x", known) == Write(b"x", Exact(1), False)
    assert write(frozenset({1, 2}), b"x", known) == Write(b"x", Rows((1, 2)), True)
    assert read(frozenset({1, 2}), b"x", known, IndexMode.RAW).absent == Absence.NIL


def test_constructors_an_access_reaches_merge_while_each_gains_few_keys():
    keys = {1: frozenset({b"x"}), 2: frozenset({b"x", b"a", b"b", b"c", b"d"}), 3: frozenset({b"x", b"e"}), 4: frozenset()}
    assert merged_keys([frozenset({1, 2})], keys) == {1: frozenset({b"a", b"b", b"c", b"d"})}
    # joining 3 would give 1 a fifth key, so 3 keeps its own and the access reads a row
    assert merged_keys([frozenset({1, 2}), frozenset({2, 3})], keys) == {1: frozenset({b"a", b"b", b"c", b"d"})}
    assert MERGED_SLOTS == 4
    # a constructor of no keys is an array, which joins nothing
    assert merged_keys([frozenset({1, 4})], keys) == {}


def test_index_tables_are_followed_however_deep_and_a_loop_back_leaves_the_rest_to_the_runtime():
    # each class's tables have the next class's tables as metatables, whose __index is the class itself
    classes = range(10, 18)
    keys = {site: (b"__index", b"m") if site == 17 else (b"__index",) for site in classes} | {1: (b"x",)}
    metatables = {1: frozenset({10})} | {site: frozenset({site + 1}) for site in classes if site != 17}
    handlers = {(1, b"__index"): frozenset({10})} | \
        {(site, b"__index"): frozenset({site + 1}) for site in classes if site != 17}
    found = read(frozenset({1}), b"m", tables(keys, metatables=metatables, handlers=handlers))
    depth = 0
    level = found.absent
    while isinstance(level, Inherit):
        depth += 1
        level = level.inherited.absent
    assert depth == 8 and level == Absence.NIL
    looped = tables({1: (b"x",), 5: (b"__index",)}, metatables={1: frozenset({5}), 5: frozenset({5})},
                    handlers={(1, b"__index"): frozenset({5}), (5, b"__index"): frozenset({5})})
    assert read(frozenset({1}), b"m", looped).absent == Inherit(
        Read(b"__index", Exact(5), Absence.NIL, frozenset({5})), Read(b"m", Missing(), Absence.LOOKUP, frozenset({5})))


def test_a_chain_of_metatables_that_always_hold_a_table_reads_it_straight():
    known = tables({1: (b"x",), 5: (b"__index",), 6: (b"m", b"x")}, metatables={1: frozenset({5})},
                   handlers={(1, b"__index"): frozenset({6})})
    fixed = replace(known, fixed=lambda sites: Fixed(frozenset({6}), Metatables.ALWAYS) if sites == {1} else None)
    index = Read(b"__index", Exact(5), Absence.NIL, frozenset({5}))
    assert read(frozenset({1}), b"m", fixed).absent == Through(index, Read(b"m", Exact(6), Absence.NIL, frozenset({6})),
                                                              Metatables.ALWAYS)
    # a nil own slot reads the class's too, which only loads
    assert read(frozenset({1}), b"x", fixed).absent == Through(index, Read(b"x", Exact(6), Absence.NIL, frozenset({6})),
                                                              Metatables.ALWAYS)
    # one the class itself only finds through the runtime's lookup is read past a missing slot alone
    held = replace(fixed, held=lambda site, key: (site, key) == (6, b"q"))
    assert read(frozenset({1}), b"q", held).absent == Through(index, Read(b"q", Missing(), Absence.LOOKUP, frozenset({6})),
                                                             Metatables.ALWAYS)
    # past a slot that may hold the key too, as the read goes on only when the slot is nil
    lookup = replace(fixed, keys={1: (b"x",), 5: (b"__index",), 6: (b"m",)}, held=lambda site, key: (site, key) == (6, b"x"))
    assert read(frozenset({1}), b"x", lookup).absent == Through(index, Read(b"x", Missing(), Absence.LOOKUP, frozenset({6})),
                                                               Metatables.ALWAYS)


def test_a_chain_to_the_global_table_reads_the_global():
    known = tables({1: (b"x",), 5: (b"__index",)}, metatables={1: frozenset({5})},
                   handlers={(1, b"__index"): frozenset({0})})
    fixed = replace(known, fixed=lambda sites: Fixed(frozenset({0}), Metatables.MAYBE), globals=0)
    assert read(frozenset({1}), b"g", fixed).absent == Global(b"g", Metatables.MAYBE)
    assert read(frozenset({1}), b"x", fixed).absent == Global(b"x", Metatables.MAYBE)
    # without slots for the globals, the global table is one of no layout like any other
    assert not isinstance(read(frozenset({1}), b"g", replace(fixed, globals=None)).absent, Global)
