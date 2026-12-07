import re
import pytest

from conftest import EVALUATOR, ROOT
from lbw.c import KindChecks
from test_lbw_shape_reads import function_body
from lbw.compile import compile_source

from lbw.lattice import FALSE, FUN, NIL, NONE, NUM, STR, TAB, THREAD, TRUE
from lbw.slots import Bound, Counting, Counts, Held, Kept, Repr, SlotKind, arrange, arrangements, element_kind, join, \
    read_as, runtime_header, slot_kind, written_as

# values that count references as their tags say, as most a slot holds do
EITHER = Counts.COUNTED | Counts.UNCOUNTED
NEVER, MAYBE = Counting.NEVER, Counting.MAYBE


def test_the_runtime_keeps_the_kinds_the_compiler_defines():
    assert (ROOT / "rt" / "slot_kinds.h").read_text() == runtime_header(), "regenerate it: python -m lbw.slots"


def test_a_layout_keeps_its_handles_together_after_its_words():
    order = list(SlotKind)
    assert order[0] == SlotKind.BOXED and order[-1].facts.repr == Repr.BYTE
    handles = [kind for kind in order if kind.facts.repr == Repr.HANDLE]
    first = order.index(handles[0])
    assert order[first:first + len(handles)] == handles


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
    assert slot_kind(Held(kinds, EITHER)).kind == expected


@pytest.mark.parametrize('kinds, expected', [
    (NUM, SlotKind.NUMBER),
    (NUM | NIL, SlotKind.BOXED),
    (FALSE | TRUE, SlotKind.TRUTH),
])
def test_an_array_keeps_numbers_unboxed_only_when_none_can_be_nil(kinds, expected):
    assert element_kind(Held(kinds, Counts.UNCOUNTED)).kind == expected


def test_an_array_nothing_is_stored_into_is_the_bottom_of_the_lattice():
    assert element_kind(Held(NONE, Counts(0))) == Bound.EMPTY


@pytest.mark.parametrize('counts, element, slot', [
    (Counts.COUNTED, Kept(SlotKind.COUNTED_TABLE, MAYBE), Kept(SlotKind.TABLE, MAYBE)),
    (EITHER, Kept(SlotKind.BOXED, MAYBE), Kept(SlotKind.TABLE, MAYBE)),
    (Counts.UNCOUNTED, Kept(SlotKind.TABLE, NEVER), Kept(SlotKind.TABLE, NEVER)),
])
def test_an_array_keeps_tables_as_handles_only_when_every_one_counts_alike(counts, element, slot):
    assert element_kind(Held(TAB | NIL, counts)) == element
    assert slot_kind(Held(TAB | NIL, counts)) == slot


@pytest.mark.parametrize('kinds, expected', [
    (STR | NIL, SlotKind.STRING),
    (FUN, SlotKind.FUNCTION),
    (TAB, SlotKind.TABLE),
])
def test_what_holds_only_pinned_objects_is_kept_as_its_kind_never_counting(kinds, expected):
    for kept in (slot_kind(Held(kinds, Counts.UNCOUNTED)), element_kind(Held(kinds, Counts.UNCOUNTED))):
        assert kept == Kept(expected, NEVER)
        assert not kept.is_reference
    assert slot_kind(Held(kinds, EITHER)).is_reference


# every element of the lattice reads joins, with its bottom and top
LATTICE = [Bound.EMPTY, Bound.MIXED, *(Kept(kind, counting) for kind in SlotKind for counting in Counting
                                       if kind != SlotKind.MAYBE_NUMBER)]


def test_the_join_of_what_array_parts_keep_is_a_lattice_join():
    for a in LATTICE:
        assert join(Bound.EMPTY, a) == join(a, Bound.EMPTY) == a
        assert join(Bound.MIXED, a) == Bound.MIXED
        assert join(a, a) == a
        for b in LATTICE:
            assert join(a, b) == join(b, a)
            for c in LATTICE:
                assert join(join(a, b), c) == join(a, join(b, c))


def test_array_parts_of_one_kind_join_to_it_counting_if_either_does_and_others_to_what_reads_them_all():
    assert join(Kept(SlotKind.STRING, NEVER), Kept(SlotKind.STRING, MAYBE)) == Kept(SlotKind.STRING, MAYBE)
    assert join(Kept(SlotKind.NUMBER, NEVER), Bound.EMPTY) == Kept(SlotKind.NUMBER, NEVER)
    assert join(Kept(SlotKind.TABLE, NEVER), Kept(SlotKind.COUNTED_TABLE, MAYBE)) == Kept(SlotKind.TABLE, MAYBE)
    assert join(Kept(SlotKind.STRING, NEVER), Kept(SlotKind.FUNCTION, NEVER)) == Bound.MIXED
    assert join(Kept(SlotKind.NUMBER, NEVER), Kept(SlotKind.BOXED, MAYBE)) == Bound.MIXED
    assert join(Kept(SlotKind.TRUTH, NEVER), Kept(SlotKind.NUMBER, NEVER)) == Bound.MIXED


def test_a_write_writes_as_the_one_kind_every_array_part_keeps():
    assert written_as([Kept(SlotKind.STRING, NEVER), Kept(SlotKind.STRING, MAYBE)]) == Kept(SlotKind.STRING, MAYBE)
    assert written_as([Kept(SlotKind.TABLE, NEVER), Kept(SlotKind.COUNTED_TABLE, MAYBE)]) is None
    assert written_as([]) is None


def test_slots_of_one_type_of_handle_are_read_alike_whatever_they_count():
    assert read_as([Kept(SlotKind.STRING, MAYBE), Kept(SlotKind.STRING, NEVER)]) == SlotKind.STRING
    assert read_as([Kept(SlotKind.FUNCTION, NEVER)]) == SlotKind.FUNCTION
    assert read_as([Kept(SlotKind.STRING, NEVER), Kept(SlotKind.FUNCTION, NEVER)]) is None
    assert read_as([Kept.of(SlotKind.NUMBER), Kept.of(SlotKind.MAYBE_NUMBER)]) is None
    assert read_as([]) is None


def test_slots_are_sorted_by_kind_keeping_the_order_of_keys_of_one_kind():
    keys = (b"name", b"x", b"y", b"held", b"alive", b"timer")
    kinds = tuple(map(Kept.of, (SlotKind.STRING, SlotKind.NUMBER, SlotKind.NUMBER, SlotKind.BOXED, SlotKind.TRUTH,
                                SlotKind.MAYBE_NUMBER)))
    layout = arrange(keys, kinds, Kept.of(SlotKind.BOXED))
    assert layout.keys == (b"held", b"timer", b"x", b"y", b"name", b"alive")
    assert [kept.kind for kept in layout.kinds] == [SlotKind.BOXED, SlotKind.MAYBE_NUMBER, SlotKind.NUMBER,
                                                    SlotKind.NUMBER, SlotKind.STRING, SlotKind.TRUTH]
    assert [layout.keys[layout.slots[i]] for i in range(len(keys))] == list(keys)


def test_constructors_with_the_same_keys_share_a_layout_holding_what_either_holds():
    keys = (b"x", b"label")
    def held(kinds: int) -> Held:
        return Held(kinds, Counts.COUNTED if kinds & TAB else EITHER)

    layouts = arrangements({1: keys, 2: keys, 3: (b"x",), 4: (b"y",)},
                           {1: (held(NUM), held(STR)), 2: (held(NUM | NIL), held(STR)), 3: (held(STR),),
                            4: (held(NUM),)}, frozenset(),
                           {1: held(TAB), 2: held(TAB | NIL), 3: held(NUM)}, frozenset())
    assert [kept.kind for kept in layouts[keys].kinds] == [SlotKind.MAYBE_NUMBER, SlotKind.STRING]
    assert layouts[keys].elements == Kept(SlotKind.COUNTED_TABLE, MAYBE)
    assert [kept.kind for kept in layouts[(b"x",)].kinds] == [SlotKind.STRING]
    assert layouts[(b"x",)].elements == Kept(SlotKind.NUMBER, NEVER)
    assert layouts[(b"y",)].elements == Bound.EMPTY


def test_constructors_naming_the_same_keys_in_another_order_share_one_arrangement():
    first, second = (b"x", b"name", b"y"), (b"name", b"y", b"x")
    num, maybe, string = Held(NUM, Counts.UNCOUNTED), Held(NUM | NIL, Counts.UNCOUNTED), Held(STR, EITHER)
    layouts = arrangements({1: first, 2: second}, {1: (num, string, num), 2: (string, maybe, num)}, frozenset(),
                           {}, frozenset())
    assert layouts[first].keys == layouts[second].keys == (b"y", b"x", b"name")
    assert layouts[first].kinds == layouts[second].kinds == tuple(map(Kept.of, (
        SlotKind.MAYBE_NUMBER, SlotKind.NUMBER, SlotKind.STRING)))
    for keys in (first, second):
        assert [layouts[keys].keys[layouts[keys].slots[i]] for i in range(len(keys))] == list(keys)


def test_a_table_counts_its_boxed_slots_and_then_its_handles_as_its_references():
    layout = arrange((b"f", b"n", b"held", b"t", b"alive"),
                     tuple(map(Kept.of, (SlotKind.FUNCTION, SlotKind.NUMBER, SlotKind.BOXED, SlotKind.TABLE,
                                         SlotKind.TRUTH))), Kept.of(SlotKind.BOXED))
    assert [layout.reference(layout.slots[i]) for i in (2, 3, 0)] == [0, 1, 2]


def test_a_kind_keeps_its_slots_that_never_count_after_its_others_and_numbers_only_those_as_references():
    keys = (b"pinned_name", b"name", b"pinned_class", b"class", b"held", b"fn")
    kinds = (Kept(SlotKind.STRING, NEVER), Kept(SlotKind.STRING, MAYBE), Kept(SlotKind.TABLE, NEVER),
             Kept(SlotKind.TABLE, MAYBE), Kept.of(SlotKind.BOXED), Kept(SlotKind.FUNCTION, NEVER))
    layout = arrange(keys, kinds, Kept.of(SlotKind.BOXED))
    assert layout.keys == (b"held", b"name", b"pinned_name", b"class", b"pinned_class", b"fn")
    assert layout.references() == 3
    assert [layout.reference(layout.slots[keys.index(key)]) for key in (b"held", b"name", b"class")] == [0, 1, 2]
    assert [layout.uncounted(kind) for kind in (SlotKind.BOXED, SlotKind.STRING, SlotKind.TABLE, SlotKind.FUNCTION)] \
        == [0, 1, 1, 1]
    # the handles of a kind are together, so each kind's offsets follow from the counts alone
    offsets = [layout.place(slot).offset for slot in range(1, len(keys))]
    assert offsets == [f"1 * sizeof(rt_value) + {2 * i}" for i in range(5)]


def test_a_table_only_compiled_code_reaches_keeps_each_kind_unboxed(tmp_path, run_cart):
    source = '''
    function greet() return "hi" end
    function make(i)
        return {n=i, name="p"..i, child={i}, fn=greet, alive=i>1}
    end
    function main()
        local ps={}
        for i=1,3 do add(ps,make(i)) end
        for p in all(ps) do
            p.timer=p.n*2
            if p.n==2 then p.timer=nil p.alive=nil p.name=nil end
            p.child={p.n+10}
        end
        for p in all(ps) do
            printh(p.n.." "..tostr(p.timer).." "..tostr(p.name).." "..p.child[1].." "..p.fn().." "..tostr(p.alive))
        end
        return 0
    end
    '''
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    # greet has no upvalues, so its one closure is pinned and fn's handle needn't be tested
    for access in ("rt_number_at(", "rt_maybe_number_at(", "rt_put_maybe_number(", "rt_put_maybe_bits(",
                   "rt_string_at(", "rt_pinned_function_at(", "rt_put(", "rt_truth_at(",
                   "rt_put_truth("):
        assert access in generated, access
    # the constructor's values are all proven of their slots' kinds, so none goes through a checked conversion
    assert re.search(r"= \(uint16_t\)\(", generated) and "rt_shape_handle(" not in generated
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['1 2 p1 11 hi false', '2 [nil] [nil] 12 hi [nil]', '3 6 p3 13 hi true']


@pytest.mark.parametrize('reach, printed', [
    ('for k,v in pairs(p) do printh(k.." "..tostr(v)) end', ['x 1', 'size [function]']),
    ('local k=chr(120+flr(rnd(1))) printh(rawget(p,k)) rawset(p,k,3) printh(p.x)', ['1', '3']),
    ('local k=chr(120+flr(rnd(1))) printh(p[k]) p[k]=p[k]+1 printh(p.x)', ['1', '2']),
    ('setmetatable(p,{__index=function() return 5 end}) printh(p.y)', ['5']),
    ('printh(p:size())', ['1']),
])
def test_the_runtime_reaching_into_a_table_by_key_finds_its_unboxed_fields(reach, printed, tmp_path, run_cart):
    # built elsewhere from a value rnd keeps unknown, so every read goes to the table
    source = '''
    function make(x) return {x=x,size=function(self) return self.x end} end
    function main()
        local p=make(flr(rnd(1))+1)
        printh(p.x)
        ''' + reach + '''
        return 0
    end
    '''
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    assert "rt_number_at(" in generated
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['1'] + printed


def test_arrays_keep_their_elements_unboxed_through_every_generic_path(tmp_path, run_cart):
    source = '''
    function main()
        -- a global's elements outlive main, so they are the heap's tables, which a handle can hold
        local nums, names, flags = {}, {}, {}
        objs = {}
        for i=1,6 do
            add(nums, i*2) add(names, "n"..i) add(objs, {i}) add(flags, i%2==0)
        end
        del(nums, 4) deli(names, 1) add(objs, {9}, 2) deli(flags)
        names[#names] = nil
        nums[9] = 99 nums[8] = 98 nums[7] = 97 nums[6] = 96
        local s = ""
        for v in all(nums) do s = s..v.." " end
        printh(s..#nums.." "..count(nums, 12))
        foreach(names, function(v) printh(v) end)
        for i, o in ipairs(objs) do s = i == 1 and "" or s s = s..o[1] end
        printh(s)
        local n = 0
        for k, v in pairs(flags) do n += k + (v and 10 or 0) end
        printh(n.." "..#flags)
        printh(tostr(select(2, unpack(flags))).." "..unpack(nums, 2, 2))
        return 0
    end
    '''
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    for kind in ("NUMBER, RT_COUNTING_NEVER", "STRING, RT_COUNTING_MAYBE", "COUNTED_TABLE, RT_COUNTING_MAYBE",
                 "TRUTH, RT_COUNTING_NEVER"):
        assert f"rt_table_new_typed(0, 0, RT_SLOT_{kind})" in generated, kind
    assert "RT_ELEMENT(rt_heap_table_of(&TV, " in generated
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['2 6 8 10 12 96 97 98 99 9 1', 'n2', 'n3', 'n4', 'n5', '1923456', '35 5',
                                       'true 6']


def test_an_element_read_is_typed_when_every_table_it_can_read_keeps_one_kind(tmp_path, run_cart):
    source = '''
    function main()
        local words, nums, either = {"a", "b"}, {1, 2}, {}
        words[3] = "c"
        local flags, mixed = {true, false}, {1, "m"}
        either = rnd(1) < 2 and nums or words
        local n = flr(rnd(1)) + 1
        printh(words[n + 2].." "..nums[n + 1].." "..tostr(flags[n + 1]).." "..tostr(either[n]).." "..tostr(nums[n + 5])
               .." "..mixed[n + 1].." "..tostr(mixed[n + 2]))
        return 0
    end
    '''
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    for read in ("rt_boxed_element_or_get(", "rt_handle_element_or_get(", "rt_number_element_or_get(",
                 "rt_truth_element_or_get(", "rt_get_num("):
        assert read in generated, read
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['c 2 false 1 [nil] m [nil]']


# the constant strings are pinned and the made ones counted: both arrays keep string handles, which one read tests
# the tag of
def test_a_read_of_arrays_of_pinned_and_of_counted_strings_reads_string_handles(tmp_path, run_cart):
    source = """
    function main()
        local pinned, made = {"a", "b"}, {}
        for i=1,2 do add(made, "m"..i) end
        local n = flr(rnd(1)) + 1
        for words in all({pinned, made}) do
            printh(words[n]..words[n + 1]..tostr(words[n + 2]))
        end
        return 0
    end
    """
    for checks in KindChecks:
        generated = compile_source(EVALUATOR, source, test_hooks=True, kind_checks=checks)
        main = function_body(generated, "main")
        assert "rt_get_num(" not in main and main.count("rt_handle_element_or_get(") == 3, main
        assert "RT_SLOT_STRING, RT_COUNTING_NEVER" in generated and "RT_SLOT_STRING, RT_COUNTING_MAYBE" in generated
        (tmp_path / checks.name).mkdir()
        run = run_cart(source, tmp_path / checks.name, kind_checks=checks)
        assert run.returncode == 0, run.stdout + run.stderr
        assert run.stdout.splitlines() == ["ab[nil]", "m1m2[nil]"]


# nothing ever stores an element into the keyed tables, so a read of one misses whatever it reads them as, and the
# read of either kind is a read of numbers; one proven within an array never reaches a table without elements
def test_a_read_of_tables_without_elements_and_of_numbers_reads_numbers(tmp_path, run_cart):
    source = """
    function main()
        local point, nums = {x=1}, {10, 20, 30}
        local n = flr(rnd(1)) + 1
        for t in all({point, nums}) do
            local s = tostr(t[n])
            for i=1,#t do s = s.." "..t[i] end
            printh(s)
        end
        return 0
    end
    """
    for checks in KindChecks:
        generated = compile_source(EVALUATOR, source, test_hooks=True, kind_checks=checks)
        main = function_body(generated, "main")
        assert "rt_get_num(" not in main, main
        typed = "rt_checked_element" if checks == KindChecks.CHECKED else "rt_number_element_or_get("
        assert typed in main, main
        (tmp_path / checks.name).mkdir()
        run = run_cart(source, tmp_path / checks.name, kind_checks=checks)
        assert run.returncode == 0, run.stdout + run.stderr
        assert run.stdout.splitlines() == ["[nil]", "10 10 20 30"]


def test_writes_and_all_loops_on_arrays_of_a_known_kind_take_their_kind_s_path(tmp_path, run_cart):
    source = '''
    function main()
        local nums, names, mixed, flags = {1, 2, 3}, {"a", "b", "c"}, {1, "x", 3}, {true, false, true}
        local n = flr(rnd(1)) + 1
        nums[n + 1] = 20 nums[4] = 40 nums[n + 5] = 60
        names[n] = "z" names[n + 1] = nil
        mixed[n] = nil
        flags[n + 2] = false
        local s = ""
        for v in all(nums) do s = s..v.." " end
        s = s.."|"
        for v in all(names) do s = s..v end
        s = s.."|"
        for v in all(mixed) do s = s..v end
        s = s.."|"
        for v in all(flags) do s = s..tostr(v) end
        printh(s.." "..#nums.." "..tostr(nums[6]))
        return 0
    end
    '''
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    for access in ("rt_set_element_number(", "rt_set_element_handle(", "rt_set_element_boxed(", "rt_set_element_truth(",
                   "rt_all_next_number(", "rt_all_next_borrowed_handle(", "rt_all_next_borrowed_boxed(", "rt_all_next_truth("):
        assert access in generated, access
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    # pico-8's # finds 6 past the hole at 5, as Lua's sizes put the border
    assert run.stdout.splitlines() == ['1 20 3 40 60 |zc|x3|truefalsefalse 6 60']


def test_a_value_that_can_be_nil_goes_into_its_unboxed_slot_through_the_checked_conversion(tmp_path, run_cart):
    source = '''
    function make(i)
        return {name=i>1 and "p"..i or nil, timer=i>2 and i*2 or nil, alive=i>1 or nil, n=i}
    end
    function main()
        for i=1,3 do
            local p=make(i)
            printh(tostr(p.name).." "..tostr(p.timer).." "..tostr(p.alive).." "..p.n)
        end
        return 0
    end
    '''
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    for conversion in ("rt_shape_handle(", "rt_shape_maybe_number(", "rt_shape_truth("):
        assert conversion in generated, conversion
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['[nil] [nil] [nil] 1', 'p2 [nil] true 2', 'p3 6 true 3']


def test_unboxed_fields_a_constructor_leaves_nil_read_nil_in_reused_memory(tmp_path, run_cart):
    # the first tables fill every field and die, so the later ones are built where they were
    source = '''
    function make(i)
        local t={a=i}
        if i>2 then t.s="x" t.f=true t.m=i end
        return t
    end
    function main()
        for i=6,1,-1 do
            local t=make(i)
            printh(tostr(t.s==nil).." "..tostr(t.f==nil).." "..tostr(t.m==nil))
        end
        return 0
    end
    '''
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    assert all(kind in generated for kind in ("uint16_t", "uint8_t", "RT_PRESENCE("))
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['false false false'] * 4 + ['true true true'] * 2
