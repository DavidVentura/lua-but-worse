import pytest

from conftest import EVALUATOR
from lbw.compile import compile_source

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
    layouts = arrangements({1: keys, 2: keys, 3: (b"x",)}, {1: (NUM, STR), 2: (NUM | NIL, STR), 3: (STR,)}, frozenset())
    assert layouts[keys].kinds == (SlotKind.MAYBE_NUMBER, SlotKind.STRING)
    assert layouts[(b"x",)].kinds == (SlotKind.STRING,)


def test_a_table_counts_its_boxed_slots_and_then_its_handles_as_its_references():
    layout = arrange((b"f", b"n", b"held", b"t", b"alive"),
                     (SlotKind.FUNCTION, SlotKind.NUMBER, SlotKind.BOXED, SlotKind.TABLE, SlotKind.TRUTH))
    assert [layout.reference(layout.slots[i]) for i in (2, 3, 0)] == [0, 1, 2]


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
    for access in ("rt_get_number(", "rt_get_maybe_number(", "rt_set_maybe_number(", "rt_get_handle(",
                   "rt_set_handle(", "rt_get_truth(", "rt_set_truth(", "rt_shape_handle("):
        assert access in generated, access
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
    assert "rt_get_number(" in generated
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['1'] + printed
