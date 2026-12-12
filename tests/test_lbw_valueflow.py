"""The whole-cart value flow (lbw/valueflow.py): what each variable, parameter and field can hold."""
import dataclasses
import gc
import sys
import weakref

import pytest

from lbw import ir, unrolling, valueflow
from lbw.nodes import Context, FunctionsHandled, Lookup, Param
from lbw.cartfold import Folding
from lbw.codegen import CartGen
from lbw.compile import builtins_from
from lbw.lattice import FUN, NIL, NUM, STR, TAB
from lbw.parser import parse
from lbw.resolve import resolve
from lbw.valueflow import Num, Primitive, Str, Table
from test_lbw_cases import ROOT
from conftest import EVALUATOR, NO_FOLDING


# the console's API, for the builtins carts call on it, as pico-8 has them (load, reload)
CONSOLE = (ROOT.parent / "src" / "console_api.h", "CONSOLE_API", "p8_", "CONSOLE_DIRECT_API")

# the number 1, which the flow holds as that constant
ONE = Num(1 << 16)


def numeric(values) -> bool:
    """Whether values hold a number, a constant one or any."""
    return Primitive.NUMBER in values or any(isinstance(value, Num) for value in values)


def solving(tree, res, apis: tuple = ()):
    """The arguments the cart's compile solves its value flow with: the functions as lowered, before what the flow
    finds rewrites them."""
    arguments = []
    solve = valueflow.solve

    def kept(*args):
        arguments.append(args)
        return solve(*args)
    valueflow.solve = kept
    try:
        # these look at what calls pass and give, which calls of the cart's functions on constants would no longer do
        CartGen(tree, res, builtins_from(EVALUATOR, list(apis)), [], "cart.lua", True, folding=Folding.BUILTINS)
    finally:
        valueflow.solve = solve
    (found,) = arguments
    return found


def solved(src: str, apis: tuple = ()):
    tree = parse(src)
    res = resolve(tree)
    flow = valueflow.solve(*solving(tree, res, apis))
    return flow, valueflow._infos(res)


def solved_with_solver(monkeypatch, src: str):
    solvers = []
    init = valueflow._Solver.__init__

    def capture(self, *arguments):
        solvers.append(self)
        init(self, *arguments)
    monkeypatch.setattr(valueflow._Solver, "__init__", capture)
    monkeypatch.setattr(valueflow._Solver, "release", lambda self: None)
    flow, infos = solved(src)
    return flow, infos, solvers[-1]


def held(solver, node) -> frozenset:
    return solver.held(node) if node is not None else frozenset()


def function(infos, name):
    return next(info for info in infos.values() if info.node is not None and info.node.name == name)


def variable(infos, function_name, name):
    info = function(infos, function_name) if function_name else next(i for i in infos.values() if i.node is None)
    return next(var for var in info.params + info.locals if var.name == name)


def sites(values):
    return {value.site for value in values if isinstance(value, Table)}


def test_methods_called_through_a_field_get_the_tables_their_callers_pass():
    flow, infos = solved('''
    player={update=function(this) this.x+=this.spd end}
    function make(t) local o={} o.type=t o.x=0 o.spd=2 return o end
    function main()
      local o=make(player)
      o.type.update(o)
      return 0
    end
    ''')
    made = sites(flow.variable(variable(infos, "make", "o")))
    update = next(info for info in infos.values() if info.node is not None and info.node.name is None)
    assert sites(flow.parameter(update, 0)) == made and len(made) == 1
    assert update.index in flow.through_values


def test_a_table_filled_after_an_empty_constructor_keeps_what_each_field_got():
    flow, infos = solved('''
    function read(o)
      local x, name = o.x, o.name
      return 0
    end
    function main()
      local o={}
      o.x=1
      o.name="a"
      read(o)
      return 0
    end
    ''')
    assert flow.variable(variable(infos, "read", "x")) == {ONE}
    assert flow.variable(variable(infos, "read", "name")) == {Str(b"a")}


def test_a_field_set_only_after_the_table_escapes_reads_nil():
    flow, infos = solved('''
    function read(o)
      local x, y = o.x, o.y
      return 0
    end
    function main()
      local o={}
      o.x=1
      read(o)
      o.y=2
      return 0
    end
    ''')
    assert flow.variable(variable(infos, "read", "x")) == {ONE}
    assert flow.variable(variable(infos, "read", "y")) == {Num(2 << 16), Primitive.NIL}


def test_a_field_a_function_stores_in_the_table_it_is_passed_reads_without_nil():
    flow, infos = solved('''
    objects={}
    function init(o) o.x=1 o.y=2 end
    function main()
      local o={}
      init(o)
      add(objects,o)
      for each in all(objects) do
        local x,y=each.x,each.y
      end
      return 0
    end
    ''')
    assert flow.variable(variable(infos, "main", "x")) == {ONE}
    assert flow.variable(variable(infos, "main", "y")) == {Num(2 << 16)}


def test_a_field_read_before_its_store_reads_nil_where_the_read_is():
    flow, infos = solved('''
    objects={}
    function init(o) seen=o.y o.x=1 o.y=2 end
    function main()
      local o={}
      local early=o.x
      o.x=1
      local late=o.x
      init(o)
      add(objects,o)
      return 0
    end
    ''')
    assert flow.variable(variable(infos, "main", "early")) == {ONE, Primitive.NIL}
    # the read after the store takes what the store wrote
    assert flow.variable(variable(infos, "main", "late")) == {ONE}
    assert flow.global_("seen") == {Num(2 << 16), Primitive.NIL}


def test_a_field_read_after_its_store_while_nothing_else_sees_the_table_reads_without_nil():
    flow, infos = solved('''
    objects={}
    function main()
      local o={}
      o.x=1
      local x=o.x
      o.y=2
      add(objects,o)
      for each in all(objects) do
        local y=each.y
      end
      return 0
    end
    ''')
    assert flow.variable(variable(infos, "main", "x")) == {ONE}
    assert flow.variable(variable(infos, "main", "y")) == {Num(2 << 16)}


def test_a_field_a_table_called_through_its_call_never_stores_reads_nil():
    flow, infos = solved('''
    proto={}
    class=setmetatable({}, {__call=function(self, ob)
      return setmetatable(ob, {__index=proto})
    end})
    function main()
      local e=class({x=1})
      local missing=e.missing
      return 0
    end
    ''')
    assert flow.variable(variable(infos, "main", "missing")) == {Primitive.NIL}


def test_a_field_a_function_stores_reads_without_nil_where_the_call_can_also_reach_what_raises():
    flow, infos = solved('''
    objects={}
    function init(o) o.y=2 end
    if rnd(1) < 0.5 then setup=init elseif rnd(1) < 0.5 then setup=3 end
    function main()
      local o={x=1}
      setup(o)
      add(objects,o)
      for each in all(objects) do
        local y=each.y
      end
      return 0
    end
    ''')
    assert flow.variable(variable(infos, "main", "y")) == {Num(2 << 16)}


def test_a_field_set_on_some_paths_reads_nil():
    flow, infos = solved('''
    function read(o)
      local x, y = o.x, o.y
      return 0
    end
    function main()
      local o={}
      o.x=1
      if rnd(1)>0.5 then o.y=2 end
      read(o)
      return 0
    end
    ''')
    assert flow.variable(variable(infos, "read", "x")) == {ONE}
    assert flow.variable(variable(infos, "read", "y")) == {Num(2 << 16), Primitive.NIL}


def test_a_field_read_before_it_is_set_reads_nil():
    flow, infos = solved('''
    function main()
      local o={}
      local y=o.x
      o.x=1
      return 0
    end
    ''')
    assert flow.variable(variable(infos, "main", "y")) == {ONE, Primitive.NIL}


def test_a_table_held_by_a_local_on_some_paths_escapes_where_they_meet():
    flow, infos = solved('''
    function read(o) return o.y end
    function main()
      local o={}
      local last={y=2}
      if rnd(1)>0.5 then last=o end
      local y=last.y
      o.y=1
      read(o)
      return 0
    end
    ''')
    assert flow.variable(variable(infos, "main", "y")) == {Primitive.NUMBER, Primitive.NIL}


def test_a_table_built_again_in_a_loop_lets_the_last_one_escape_as_it_was():
    flow, infos = solved('''
    objects={}
    function main()
      local last={z=0}
      while true do
        local o={}
        local z=last.z
        last=o
        if rnd(1)>0.5 then o.z=1 add(objects,o) return 0 end
      end
    end
    ''')
    assert flow.variable(variable(infos, "main", "z")) == {Primitive.NUMBER, Primitive.NIL}


def test_a_constructor_field_reads_without_nil():
    flow, infos = solved('''
    function main()
      local v={x=1,y=2}
      local x=v.x
      return 0
    end
    ''')
    assert flow.variable(variable(infos, "main", "x")) == {ONE}


def test_a_constructor_field_after_an_and_or_reads_without_nil():
    flow, infos = solved('''
    function make(c) return {pal=c and 1, rot=c or 2, x=3} end
    function main()
      local v=make(rnd(1)>0.5)
      local pal,rot,x=v.pal,v.rot,v.x
      return 0
    end
    ''')
    assert flow.variable(variable(infos, "main", "pal")) == {ONE, Primitive.FALSE}
    assert flow.variable(variable(infos, "main", "rot")) == {Num(2 << 16), Primitive.TRUE}
    assert flow.variable(variable(infos, "main", "x")) == {Num(3 << 16)}


def test_methods_found_through_index_chains():
    flow, infos = solved('''
    base={}
    base.__index=base
    function base.hello(self) return "hi" end
    derived=setmetatable({}, base)
    derived.__index=derived
    function main()
      local o=setmetatable({}, derived)
      local greeting=o:hello()
      return 0
    end
    ''')
    assert flow.variable(variable(infos, "main", "greeting")) == {Str(b"hi")}
    hello = function(infos, "base.hello")
    assert valueflow.kinds(flow.parameter(hello, 0)) == TAB


def test_foreach_callbacks_get_the_elements():
    flow, infos = solved('''
    function main()
      local list={}
      add(list, {n=1})
      foreach(list, function(item) local n=item.n end)
      return 0
    end
    ''')
    callback = next(info for info in infos.values() if info.node is not None and info.node.name is None)
    assert valueflow.kinds(flow.parameter(callback, 0)) == TAB


def named(infos, name) -> valueflow.Fn:
    return valueflow.Fn(function(infos, name).index)


def test_a_loop_over_a_split_list_of_names_gives_each_name_its_own_element():
    flow, infos = solved('''
    function en(n,d) for n,o in ipairs(split(n)) do _ENV[o]=d[n] end end
    function fa() return 1 end
    function fb() return "x" end
    en("aa,bb",{fa,fb})
    ''')
    assert flow.global_("aa") == {named(infos, "fa"), Primitive.NIL}
    assert flow.global_("bb") == {named(infos, "fb"), Primitive.NIL}


def test_a_loop_calling_the_functions_a_text_names_passes_each_its_own_arguments():
    flow, infos = solved('''
    function fa(x) end
    function fb(x) end
    function call(n) for e,n in inext,split(n,")") do local n,e=unpack(split(n,"(",false)) _ENV[n](e) end end
    call("fa(1)fb(2")
    ''')
    assert flow.parameter(function(infos, "fa"), 0) == {Str(b"1")}
    assert flow.parameter(function(infos, "fb"), 0) == {Str(b"2")}


def test_a_numeric_loop_to_a_lists_length_reads_each_position_apart():
    flow, infos = solved('''
    function en(s,d) local t=split(s) for i=1,#t do _ENV[t[i]]=d[i] end end
    function fa() return 1 end
    function fb() return "x" end
    en("aa,bb",{fa,fb})
    ''')
    assert flow.global_("aa") == {named(infos, "fa"), Primitive.NIL}
    assert flow.global_("bb") == {named(infos, "fb"), Primitive.NIL}


def test_a_loop_left_by_a_break_runs_no_later_run():
    flow, _infos = solved('''
    function en(s) for i,k in ipairs(split(s)) do if k=="bb" then break end _ENV[k]=i end end
    en("aa,bb,cc")
    ''')
    assert flow.global_("aa") == {ONE}
    assert flow.global_("cc") == frozenset()


def test_a_loop_writing_the_list_it_walks_reads_what_it_wrote():
    flow, infos = solved('''
    function en(s) local t=split(s) for i,k in ipairs(t) do t[i+1]="zz" end end
    en("aa,bb,cc")
    ''')
    assert Str(b"zz") in flow.variable(variable(infos, "en", "k"))


def test_a_loop_of_as_many_runs_as_an_access_keeps_names_apart_is_solved_a_run_at_a_time():
    names = ",".join(f"n{i}" for i in range(valueflow.MEGAMORPHIC))
    flow, infos = solved(f'''
    function en(s) for i,k in ipairs(split(s)) do _ENV[k]=i end end
    en("{names}")
    function _update() local first = n0 end
    ''')
    assert flow.variable(variable(infos, "_update", "first")) == {ONE, Primitive.NIL}


def test_a_loop_of_more_runs_than_an_access_keeps_names_apart_solves_the_rest_past_those_as_one():
    names = ",".join(f"n{i}" for i in range(valueflow.MEGAMORPHIC + 2))
    flow, infos = solved(f'''
    function en(s) for i,k in ipairs(split(s)) do _ENV[k]=i end end
    en("{names}")
    function _update() local first, last = n0, n{valueflow.MEGAMORPHIC + 1} end
    ''')
    assert flow.variable(variable(infos, "_update", "first")) == {ONE, Primitive.NIL}
    assert Primitive.NUMBER in flow.variable(variable(infos, "_update", "last"))


def test_a_loop_naming_keys_of_a_table_no_other_code_can_see_is_solved_as_one():
    flow, infos = solved('''
    function made(s) local t={} for i,k in ipairs(split(s)) do t[k]=i end local y=t.aa return t end
    made("aa,bb")
    ''')
    assert ONE not in flow.variable(variable(infos, "made", "y"))


def test_a_loop_naming_keys_of_a_table_that_escaped_is_solved_a_run_at_a_time():
    flow, infos = solved('''
    function made(s) local t={} _ENV[tostr(rnd())]=t for i,k in ipairs(split(s)) do t[k]=i end local y=t.aa end
    made("aa,bb")
    ''')
    assert flow.variable(variable(infos, "made", "y")) == {ONE, Primitive.NIL}


def test_a_loop_over_a_list_of_unknown_length_is_solved_as_one():
    flow, infos = solved('''
    function en(t) for i,k in ipairs(t) do _ENV[k]=i end end
    local t = {} t[rnd(3)] = "aa" en(t)
    ''')
    assert flow.global_("aa") == {Primitive.NUMBER}


def unrolled_loops(src: str) -> dict[str, int]:
    """By function name, how many of its loops the solve follows a run at a time (unrolling.loop_shapes)."""
    tree = parse(src)
    res = resolve(tree)
    functions = solving(tree, res)[1]
    infos = valueflow._infos(res)
    found = {infos[index].node.name: len(unrolling.loop_shapes(lowered)) for index, lowered in functions.items()
             if infos[index].node is not None}
    return {name: count for name, count in found.items() if count}


def test_only_loops_naming_something_by_their_element_can_be_solved_a_run_at_a_time():
    assert unrolled_loops('''
    function names(n,d) for n,o in ipairs(split(n)) do _ENV[o]=d[n] end end
    function calls(s) for n in all(split(s)) do _ENV[n]() end end
    function elements(l) for f in all(l) do f() end end
    function reads(s) local t={} for k in all(split(s)) do add(t,_ENV[k]) end return t end
    function made(s) local t={} for i,k in ipairs(split(s)) do t[k]=i end return t end
    function nested(s) for row in all(split(s,"|",false)) do for k in all(split(row)) do _ENV[k]=row end end end
    function positions(s) local t={} for i,k in ipairs(split(s)) do t[i]=k end return t end
    function fields(l) for o in all(l) do o.x+=1 end end
    function methods(l) for o in all(l) do o.update(o) end end
    function closures(l) for o in all(l) do local f=function() return o end f() end end
    function kept(s) local t={} for k in all(split(s)) do t[k]=true end return t.aa end
    function keys(t,o) for k,v in pairs(t) do o[k]=v end end
    ''') == {"names": 1, "calls": 1, "reads": 1, "made": 1, "nested": 1}


def test_each_result_of_a_call_is_told_apart():
    flow, infos = solved('''
    function two() return 1, "a" end
    function main()
      local a, b, c = two()
      return 0
    end
    ''')
    assert flow.variable(variable(infos, "main", "a")) == {ONE}
    assert flow.variable(variable(infos, "main", "b")) == {Str(b"a")}
    assert flow.variable(variable(infos, "main", "c")) == {Primitive.NIL}


def test_varargs_reach_the_values_they_are_spread_into():
    flow, infos = solved('''
    function pass(...) return ... end
    function main()
      local a, b = pass(1, "s")
      return 0
    end
    ''')
    assert flow.variable(variable(infos, "main", "a")) == {ONE}
    assert flow.variable(variable(infos, "main", "b")) == {Str(b"s")}


def test_values_pass_between_a_coroutine_and_its_resumer():
    flow, infos = solved('''
    function main()
      local co=cocreate(function(start) local back=yield(start) end)
      local ok, got = coresume(co, 1)
      coresume(co, "again")
      return 0
    end
    ''')
    assert numeric(flow.variable(variable(infos, "main", "got")))
    body = next(info for info in infos.values() if info.node is not None and info.node.name is None)
    assert flow.parameter(body, 0) >= {ONE}
    assert Str(b"again") in flow.variable(next(var for var in body.locals if var.name == "back"))


def test_engine_entry_points_are_called_through_values():
    flow, infos = solved('''
    function _update() end
    function helper() end
    function main() helper() return 0 end
    ''')
    assert function(infos, "_update").index in flow.through_values
    assert function(infos, "helper").index not in flow.through_values


def test_arithmetic_on_tables_calls_their_metamethod():
    flow, infos = solved('''
    vec={}
    vec.__add=function(a, b) return setmetatable({x=a.x+b.x}, vec) end
    function main()
      local a=setmetatable({x=1}, vec)
      local sum=a+a
      return 0
    end
    ''')
    assert valueflow.kinds(flow.variable(variable(infos, "main", "sum"))) == TAB
    add = next(info for info in infos.values() if info.node is not None and info.node.name is None)
    assert valueflow.kinds(flow.parameter(add, 0)) == TAB


def test_builtins_handed_around_are_called_like_builtins():
    flow, infos = solved('''
    function main()
      local f=flr
      local n=f(1.5)
      return 0
    end
    ''')
    assert flow.variable(variable(infos, "main", "n")) == {Primitive.NUMBER}
    assert valueflow.kinds(flow.variable(variable(infos, "main", "f"))) == FUN


def test_split_of_a_constant_string_knows_its_pieces():
    # through globals, which no call on constants folds away before the analysis
    flow, infos = solved('''
    numbers, mixed, kept, chars = "1,2,0x3", "1;a", "1,2", "ab"
    function main()
      local numbers, mixed, kept, chars = split(numbers), split(mixed, ";"), split(kept, ",", false), split(chars, "")
      local n, m, s, k, c = numbers[1], mixed[1], mixed[2], kept[1], chars[1]
      return 0
    end
    ''')
    def kinds(name):
        return valueflow.kinds(flow.variable(variable(infos, "main", name))) & ~NIL
    assert kinds("n") == NUM
    assert kinds("m") == NUM
    assert kinds("s") == STR
    assert kinds("k") == STR
    assert kinds("c") == STR


def test_split_of_several_constant_strings_keeps_each_piece_at_its_position():
    flow, infos = solved('''
    function make(keys, ...)
      local t, values = {}, {...}
      for i, k in ipairs(split(keys)) do t[k] = values[i] end
      return t
    end
    function main()
      local p = make(rnd() < 0.5 and "x,y,2" or "c,x", 1, 2, 3)
      local a = split(rnd() < 0.5 and "x,y,2" or "c,x")
      local first, second, third, any, drw = a[1], a[2], a[3], a[flr(rnd(3))], p.drw
      return 0
    end
    ''')
    def held(name):
        return flow.variable(variable(infos, "main", name))
    assert held("first") == {Str(b"x"), Str(b"c")}
    assert held("second") == {Str(b"y"), Str(b"x")}
    assert held("third") == {Num(2 << 16), Primitive.NIL}
    assert held("any") == {Str(b"x"), Str(b"y"), Str(b"c"), Num(2 << 16), Primitive.NIL}
    # the keys a table is built under are the pieces, so a name no text has is never written
    assert held("drw") == {Primitive.NIL}
    # the pieces are texts the call makes as it runs, which are counted
    assert {b"x", b"y", b"c"} <= flow.made_texts


def test_a_read_at_a_position_finds_what_writes_at_it_put_there():
    flow, infos = solved('''
    t, moved, set, appended, inserted = {"name", 1, 2}, {"name", 1}, {}, {"name", true}, {"name", true}
    function main()
      t[2] = t[2] + 1
      for i=3,4 do t[i] = true end
      t[flr(rnd(9))] = nil
      for i=0,2 do set[i] = false end
      set[1] = 0
      del(moved, "name")
      add(appended, 1)
      add(inserted, 1, 1)
      local a, b, c, d, e, f, m, p, q = t[1], t[2], t[3], t[5], set[0], set[1], moved[2], appended[2], inserted[2]
      return 0
    end
    ''')
    def held(name):
        return flow.variable(variable(infos, "main", name))
    assert held("a") == {Str(b"name"), Primitive.NIL}
    assert held("b") == {Primitive.NUMBER, Primitive.NIL}
    assert held("c") == {Num(2 << 16), Primitive.TRUE, Primitive.NIL}
    assert held("d") == {Primitive.NIL}
    assert held("e") == {Primitive.FALSE, Primitive.NIL}
    assert held("f") == {Primitive.FALSE, Num(0), Primitive.NIL}
    # del moves the elements after the one it takes down a position
    assert held("m") == {Str(b"name"), Num(1 << 16), Primitive.NIL}
    # add puts what it adds at a position not known, and moves the elements only when given one
    assert held("p") == {Primitive.TRUE, Num(1 << 16), Primitive.NIL}
    assert held("q") == {Str(b"name"), Primitive.TRUE, Num(1 << 16), Primitive.NIL}


def test_split_of_more_pieces_than_are_folded_one_by_one_keeps_its_strings():
    # past FOLDED_PIECES its numbers are any number, while its strings stay as few as the text has
    text = ",".join(["a", "1", "b", "2"] * 20)
    flow, infos = solved(f'''
    function main()
      local t = split("{text}")
      local piece = t[flr(rnd(80))]
      return 0
    end
    ''')
    assert flow.variable(variable(infos, "main", "piece")) == {Str(b"a"), Str(b"b"), Primitive.NUMBER, Primitive.NIL}


def test_a_call_folding_to_more_results_than_are_folded_one_by_one_keeps_its_strings():
    text = ",".join(["a", "1", "b", "2"] * 20)
    flow, infos = solved(f'''
    function main()
      local first, second, third = unpack(split("{text}"))
      return 0
    end
    ''')
    def held(name):
        return flow.variable(variable(infos, "main", name))
    assert held("first") == {Str(b"a")}
    assert held("second") == {Primitive.NUMBER}
    assert held("third") == {Str(b"b")}


def test_split_of_an_unknown_string_can_give_either():
    flow, infos = solved('''
    function main()
      local n = split(tostr(rnd()))[1]
      return 0
    end
    ''')
    assert valueflow.kinds(flow.variable(variable(infos, "main", "n"))) & ~NIL == NUM | STR


def test_split_gives_a_table_only_of_text_or_a_number():
    flow, infos = solved('''
    messages = {greet="hi,there"}
    function pieces(s) return split(s) end
    function nothing() return split(nil) end
    function either(s) return split(messages[s]) end
    function main()
      local name = rnd() < 0.5 and "greet" or "gone"
      local text, number, missing, maybe = split("a,b"), split(12), split(nil), split(messages[name])
      pieces("a,b") nothing() either(name)
      return 0
    end
    ''')
    def kinds(name):
        return valueflow.kinds(flow.variable(variable(infos, "main", name)))
    assert kinds("text") == TAB
    assert kinds("number") == TAB
    assert kinds("missing") == NIL
    assert kinds("maybe") == TAB | NIL
    # pico-8's split gives no result at all of anything but text or a number
    def returned(name):
        return flow.return_count(function(infos, name).index, valueflow.Body.GENERIC)
    assert returned("pieces") == valueflow.ResultCount(1)
    assert returned("nothing") == valueflow.ResultCount(0)
    assert returned("either") == valueflow.VARYING


def test_a_string_position_reads_nil_unless_its_key_is_bounded_within_the_string():
    flow, infos = solved('''
    word = "pico"
    function main()
      local s = tostr(rnd())
      local first, past, anywhere = word[1], word[5], s[flr(rnd(9))]
      local spelled, named = word["2"], word["len"]
      for i = 1, #s do local c = s[i] end
      return 0
    end
    ''')
    def kinds(name):
        return valueflow.kinds(flow.variable(variable(infos, "main", name)))
    assert kinds("first") == STR
    assert kinds("past") == STR | NIL
    assert kinds("anywhere") == STR | NIL
    assert kinds("c") == STR
    assert kinds("spelled") == STR | NIL
    assert kinds("named") == NIL


def test_top_level_code_reads_a_builtin_before_the_cart_overrides_it():
    flow, _ = solved('''
    saved = abs
    function abs(v) return saved(v) end
    function main() printh(abs(1)) return 0 end
    ''')
    assert valueflow.Native("abs") in flow.global_("saved")


def test_the_carts_load_and_reload_can_name_are_gathered():
    flow, _ = solved('''
    parts = {menu = "#game_menu", level = "level.p8"}
    function main()
        if btn(0) then load(parts.level) end
        reload(0, 0, 0x1000, "#game_data")
        reload(0, 0, 0x1000)
        load(parts.menu, "back", 3)
        return 0
    end
    ''', (CONSOLE,))
    assert flow.cart_names == valueflow.CartNames(frozenset({b"#game_menu", b"level.p8", b"#game_data"}), False)


def test_a_cart_name_made_at_run_time_is_unknown():
    flow, _ = solved('''
    function main() load("#level_"..flr(rnd(3))) return 0 end
    ''', (CONSOLE,))
    assert flow.cart_names.unknown


def test_unreachable_functions_and_false_branches_do_not_write_globals():
    flow, _ = solved('''
    value=1
    function unused() value="unused" end
    function main()
      if false then value="dead" end
      return value
    end
    ''')
    assert flow.global_("value") == {ONE}


def test_calls_use_the_current_local_target():
    flow, infos = solved('''
    function a() return 1 end
    function b() return "x" end
    function main()
      local f=a
      local first=f()
      f=b
      local second=f()
    end
    ''')
    assert flow.variable(variable(infos, "main", "first")) == {ONE}
    assert flow.variable(variable(infos, "main", "second")) == {Str(b"x")}


def test_returns_are_matched_to_distinct_call_sites():
    flow, infos = solved('''
    function id(x) return x end
    function main()
      local number=id(1)
      local string=id("x")
    end
    ''')
    assert flow.variable(variable(infos, "main", "number")) == {ONE}
    assert flow.variable(variable(infos, "main", "string")) == {Str(b"x")}


def test_reassigned_local_tables_keep_their_sites():
    flow, infos = solved('''
    function main()
      local t={x=1}
      local number=t.x
      t={x="x"}
      local string=t.x
    end
    ''')
    assert flow.variable(variable(infos, "main", "number")) == {ONE}
    assert flow.variable(variable(infos, "main", "string")) == {Str(b"x")}


def test_nonreturning_recursion_does_not_activate_the_continuation():
    flow, _ = solved('''
    function forever() forever() end
    function main()
      forever()
      reached=1
    end
    ''')
    assert flow.global_("reached") == frozenset()


def test_empty_return_activates_the_continuation():
    flow, _ = solved('''
    function done() return end
    function main()
      done()
      reached=1
    end
    ''')
    assert flow.global_("reached") == {ONE}


def test_type_guard_restricts_values_used_by_builtin():
    flow, infos = solved('''
    function choose(x)
      if type(x)=="number" then
        local result=rnd(x)
      end
    end
    function main()
      choose(1)
      choose({"x"})
    end
    ''')
    assert flow.variable(variable(infos, "choose", "result")) == {Primitive.NUMBER}


def test_context_projections_keep_call_results_separate():
    flow, infos = solved('''
    function id(x) return x end
    function main() local a=id(1) local b=id("x") end
    ''')
    info = function(infos, "id")
    contexts = [context for context in flow.contexts if context.function == info.index]
    assert len(contexts) == 2
    assert {flow.context_result(context, 0) for context in contexts} == {
        frozenset({ONE}), frozenset({Str(b"x")})}
    assert all(context.entry == valueflow.EntryMode.DIRECT for context in contexts)


def test_a_concatenation_of_constants_stops_at_a_later_operand_holding_nothing():
    flow, _ = solved('''
    function main()
      for i, v in ipairs({}) do
        local s = "a"..missing.."b"..v
        reached=1
      end
    end
    ''')
    assert flow.global_("reached") == frozenset()


def test_a_concatenation_of_an_operand_holding_no_text_yet_waits_for_the_texts_code_reached_later_gives_it():
    # the write of t.q is reached only once the loop before it is decided, after the concatenation first comes to
    # rest with t.q nil
    flow, infos = solved('''
    t = {}
    function f() local s = "a"..t.q return s end
    f()
    for i in inext,{1} do end
    t.q = "b"
    f()
    ''')
    assert flow.variable(variable(infos, "f", "s")) == {Str(b"ab")}


def test_a_concatenation_with_the_empty_text_has_not_made_the_text_it_concatenates_later():
    # "a".."" is decided first, before the write of "b" the loop holds back: the "a" it gives is the operand's own
    flow, infos = solved('''
    t = {q = ""}
    function f() local s = "a"..t.q return s end
    f()
    for i in inext,{1} do end
    t.q = "b"
    f()
    ''')
    assert flow.variable(variable(infos, "f", "s")) == {Str(b"a"), Str(b"ab")}


def test_a_call_reaching_many_values_that_run_nothing_is_not_merged():
    names = ",".join(f"s{i}" for i in range(valueflow.MEGAMORPHIC + 6))
    flow, infos = solved(f'''
    t = split("{names}")
    function f(x) return x end
    function g(x) return x end
    function main()
      local c = t[flr(rnd(70))]
      if rnd() < 0.5 then c = f end
      if rnd() < 0.5 then c = g end
      local r = c(1)
      return 0
    end
    ''')
    # merged, f would take anything as its parameter
    assert flow.variable(variable(infos, "f", "x")) == {ONE}


def test_a_concatenation_of_operands_holding_several_constants_gives_each_text():
    flow, infos = solved('''
    function update_a() return 1 end
    function update_b() return "b" end
    function update_c() return {} end
    function main()
      local mode = rnd() < 0.5 and "a" or "b"
      local name = "update_"..mode
      local got = _ENV[name]()
      local s = ""
      for i = 1, 100 do s = s.."x" end
      return 0
    end
    ''')
    def held(name):
        return flow.variable(variable(infos, "main", name))
    assert held("name") == {Str(b"update_a"), Str(b"update_b")}
    # the call reaches only the functions the texts name
    assert held("got") == {ONE, Str(b"b")}
    assert {b"update_a", b"update_b"} <= flow.made_texts
    # a text made longer each time round is any string once there are more than are told apart
    assert Primitive.STRING in held("s")


def test_nonreturning_metamethod_does_not_activate_continuation():
    flow, _ = solved('''
    function forever() forever() end
    function main()
      local t=setmetatable({}, {__add=forever})
      local x=t+t
      reached=1
    end
    ''')
    assert flow.global_("reached") == frozenset()


def test_coroutine_yields_and_resumes_are_scoped_to_the_coroutine(monkeypatch):
    flow, infos, solver = solved_with_solver(monkeypatch, '''
    function pause(value) return yield(value) end
    function main()
      local one=cocreate(function() pause(1) end)
      local two=cocreate(function() pause("x") end)
      coresume(one)
      coresume(two)
      coresume(one, 2)
      coresume(two, "y")
    end
    ''')
    one, = (value for value in flow.variable(variable(infos, "main", "one")) if isinstance(value, valueflow.Coroutine))
    two, = (value for value in flow.variable(variable(infos, "main", "two")) if isinstance(value, valueflow.Coroutine))
    assert held(solver, solver.nodes.position.get((("yielded", one.site), 0))) == {ONE}
    assert held(solver, solver.nodes.position.get((("yielded", two.site), 0))) == {Str(b"x")}
    assert Str(b"y") not in held(solver, solver.nodes.position.get((("resumed", one.site), 0)))
    assert Primitive.NUMBER not in held(solver, solver.nodes.position.get((("resumed", two.site), 0)))


def test_coroutine_context_reaches_metamethod_callbacks(monkeypatch):
    flow, infos, solver = solved_with_solver(monkeypatch, '''
    function main()
      local obj=setmetatable({}, {__index=function() yield("from callback") return 1 end})
      local co=cocreate(function() local x=obj.missing end)
      coresume(co)
    end
    ''')
    co, = (value for value in flow.variable(variable(infos, "main", "co")) if isinstance(value, valueflow.Coroutine))
    assert Str(b"from callback") in held(solver, solver.nodes.position.get((("yielded", co.site), 0)))


def test_nonreturning_operator_with_scalar_operand_does_not_continue():
    flow, _ = solved('''
    function forever() forever() end
    function main()
      local t=setmetatable({}, {__add=forever})
      local x=t+1
      reached=1
    end
    ''')
    assert flow.global_("reached") == frozenset()


def test_nonreturning_order_metamethod_does_not_continue():
    flow, _ = solved('''
    function forever() forever() end
    function main()
      local t=setmetatable({}, {__lt=forever})
      local x=t<t
      reached=1
    end
    ''')
    assert flow.global_("reached") == frozenset()


def test_context_return_counts_track_reachable_returns_and_varargs():
    flow, infos = solved('''
    function none() return end
    function identity(...) return ... end
    function forever() forever() end
    function main()
      none()
      identity(1,2)
      identity(1,2,3)
      forever()
    end
    ''')
    none = function(infos, "none")
    identity = function(infos, "identity")
    forever = function(infos, "forever")
    assert {flow.context_count(c) for c in flow.contexts if c.function == none.index} == {valueflow.ResultCount(0)}
    assert {flow.context_count(c) for c in flow.contexts if c.function == identity.index} == {
        valueflow.ResultCount(2), valueflow.ResultCount(3)}
    assert {flow.context_count(c) for c in flow.contexts if c.function == forever.index} == {None}


def test_constant_comparisons_and_not_disable_dead_edges():
    flow, _ = solved('''
    function main()
      if 1==2 then dead=1 end
      if not true then dead=2 end
      if "a">"z" then dead=3 end
      if false==0 then dead=4 end
      live=1
    end
    ''')
    assert flow.global_("dead") == frozenset()
    assert flow.global_("live") == {ONE}


def test_invalid_table_write_does_not_continue():
    flow, _ = solved('''
    function main()
      local t={}
      t[nil]=1
      reached=1
    end
    ''')
    assert flow.global_("reached") == frozenset()


# an error ending the coroutine comes back from coresume, as pico-8's does, but what follows a yield only runs once
# the coroutine can suspend there
def test_coresume_continues_after_an_error_ends_its_coroutine_and_a_yield_waits_for_it_to_suspend():
    flow, _ = solved('''
    function fails() local t={} t[nil]=1 end
    function waits() fails() yield() resumed=1 end
    function main()
      local co=cocreate(waits)
      coresume(co)
      coresume(co)
      reached=1
    end
    ''')
    assert flow.global_("reached") == {ONE}
    assert flow.global_("resumed") == frozenset()


def test_false_assert_does_not_continue():
    flow, _ = solved('''
    function main()
      assert(false)
      reached=1
    end
    ''')
    assert flow.global_("reached") == frozenset()


def test_phi_uses_the_refined_incoming_edge():
    flow, infos = solved('''
    function choose(value) local result=value or "fallback" return result end
    function main()
      choose(false)
      choose("yes")
    end
    ''')
    assert flow.variable(variable(infos, "choose", "result")) == {Str(b"fallback"), Str(b"yes")}


def test_nonreturning_startup_does_not_activate_engine_entries():
    flow, _ = solved('''
    function forever() forever() end
    function _init() forever() end
    function _update() reached=1 end
    ''')
    assert flow.global_("reached") == frozenset()


def test_nonreturning_main_chunk_does_not_activate_engine_entries():
    flow, _ = solved('''
    function forever() forever() end
    function _update() reached=1 end
    forever()
    ''')
    assert flow.global_("reached") == frozenset()


def test_zero_results_and_one_nil_have_distinct_context_counts():
    flow, infos = solved('''
    function choice(x) if x then return end return nil end
    function main() choice(true) choice(false) end
    ''')
    info = function(infos, "choice")
    counts = {flow.context_count(context) for context in flow.contexts if context.function == info.index}
    assert counts == {valueflow.ResultCount(0), valueflow.ResultCount(1)}
    assert flow.return_count(info.index, valueflow.Body.GENERIC) == valueflow.VARYING


def test_invalid_metatable_assignment_does_not_continue():
    flow, _ = solved('''
    function main()
      setmetatable(1,{})
      reached=1
    end
    ''')
    assert flow.global_("reached") == frozenset()


def test_setmetatable_called_through_a_value_installs_only_a_table_or_nil_on_a_table():
    # pico-8 raises for a first argument that isn't a table and a second that is neither nil nor a table
    flow, _ = solved('''
    set = _ENV["setmeta".."table"]
    t, mt = {}, {}
    function a() bad = set(t, 5) end
    function b() wrong = set("x", mt) end
    function c() set(t, print) reached = 1 end
    function main()
      set(t, mt)
      a() b() c()
    end
    ''')
    (site,) = sites(flow.global_("t"))
    assert flow.metatable(site) == {Table(s) for s in sites(flow.global_("mt"))}
    assert flow.global_("bad") == flow.global_("wrong") == flow.global_("reached") == frozenset()


@pytest.mark.parametrize("found", ['_ENV["setmeta".."table"]', "_ENV.setmetatable"])
def test_a_metamethod_installed_through_setmetatable_held_as_a_value_reads_globals_before_they_are_assigned(found):
    # del compares by __eq, which here runs while the main chunk still hasn't assigned speed
    flow, _ = solved(f'''
    set = {found}
    function eq(a, b) seen = speed return true end
    mt = {{__eq = eq}}
    a, b = set({{}}, mt), set({{}}, mt)
    del({{a}}, b)
    speed = 5
    function main() end
    ''')
    assert Primitive.NIL in flow.global_("seen")


def test_unpack_gives_nil_only_at_positions_a_table_can_lack():
    flow, _ = solved('''
    function f(s)
      first, second, third = unpack(split(s, "|"))
    end
    function main()
      f("x|y|out") f("p|q|r") f(rnd(2) < 1 and "a|b|c" or "d|e|f")
      g1, g2, g3 = unpack({1, 2})
      h1, h2 = unpack({1, 2}, 2)
    end
    ''')
    for name in ("first", "second", "third", "g1", "g2"):
        assert Primitive.NIL not in flow.global_(name), name
    assert Primitive.NIL in flow.global_("g3")
    assert Primitive.NIL in flow.global_("h1")


def test_direct_entry_parameters_exclude_indirect_callers():
    flow, infos = solved('''
    function id(x) return x end
    keep=id
    function main()
      id(1)
      keep("x")
    end
    ''')
    fid = function(infos, "id").index
    direct = flow.body_contexts(fid, valueflow.Body.DIRECT)
    generic = flow.body_contexts(fid, valueflow.Body.GENERIC)
    assert frozenset(value for context in direct for value in flow.context_parameter(context, 0)) == {ONE}
    assert frozenset(value for context in generic for value in flow.context_parameter(context, 0)) == {
        ONE, Str(b"x")}


def test_context_bundle_exposes_each_variadic_position_and_padding():
    flow, infos = solved('''
    function identity(...) return ... end
    function main() identity(1,"x") end
    ''')
    fid = function(infos, "identity").index
    context, = flow.body_contexts(fid, valueflow.Body.DIRECT)
    bundle, = (value for owner, value in flow.bundles if owner == context)
    assert flow.context_bundle(context, bundle, 0) == {ONE}
    assert flow.context_bundle(context, bundle, 1) == {Str(b"x")}
    assert flow.context_bundle(context, bundle, 2) == valueflow.NIL_VALUE


def test_ipairs_body_filters_native_nil_but_keeps_custom_iterator_nil():
    flow, infos = solved('''
    function main()
      for i,v in ipairs({"x"}) do local native=v break end
      local t=setmetatable({"x"}, {__ipairs=function()
        return function() return 1,nil end
      end})
      for i,v in ipairs(t) do local custom=v break end
    end
    ''')
    assert flow.variable(variable(infos, "main", "native")) == {Str(b"x")}
    assert Primitive.NIL in flow.variable(variable(infos, "main", "custom"))


def test_pairs_body_filters_native_nil_but_keeps_custom_iterator_nil():
    flow, infos = solved('''
    function main()
      for k,v in pairs({x="x"}) do local native=v break end
      local t=setmetatable({x="x"}, {__pairs=function()
        return function() return 1,nil end
      end})
      for k,v in pairs(t) do local custom=v break end
    end
    ''')
    assert flow.variable(variable(infos, "main", "native")) == {Str(b"x")}
    assert Primitive.NIL in flow.variable(variable(infos, "main", "custom"))


def test_pairs_and_ipairs_of_nil_give_a_function_of_their_own_that_gives_nothing():
    flow, infos = solved('''
    function main(t)
      local f,s,c=pairs(nil)
      local g,u,d=ipairs(nil)
      local nothing=f({1})
      for k,v in f,s,c do local never=v end
      local h,r,e=pairs({1})
      local refused=pairs(3)
    end
    ''')
    pairs_empty = valueflow.EmptyIterator(ir.IteratorKind.PAIRS)
    assert flow.variable(variable(infos, "main", "f")) == {pairs_empty}
    assert flow.variable(variable(infos, "main", "g")) == {valueflow.EmptyIterator(ir.IteratorKind.IPAIRS)}
    for name in ("s", "c", "u", "d", "nothing"):
        assert flow.variable(variable(infos, "main", name)) == {Primitive.NIL}
    assert not flow.variable(variable(infos, "main", "never"))
    assert flow.variable(variable(infos, "main", "h")) == {valueflow.Native("next")}
    # pico-8's pairs refuses what is neither a table nor nil
    assert not flow.variable(variable(infos, "main", "refused"))


def test_global_guard_survives_pure_operations_and_respects_later_writes():
    flow, infos = solved('''
    function change() shared="changed" end
    function probe()
      if type(shared)=="number" then
        local before=shared
        change()
        local after=shared
      end
    end
    function main()
      shared=1
      probe()
    end
    ''')
    assert flow.variable(variable(infos, "probe", "before")) == {ONE}
    assert Str(b"changed") in flow.variable(variable(infos, "probe", "after"))


def test_a_field_set_after_a_closure_captured_the_table_keeps_nil(tmp_path, run_cart):
    source = '''
    function main()
        local v={}
        local f=function() return v.x end
        printh(f())
        v.x=1
        printh(f())
        kept=v
        return 0
    end
    '''
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['[nil]', '1']


def test_calls_that_reach_many_functions_follow_each_function_once():
    count = valueflow.MEGAMORPHIC + 6
    functions = "\n".join(f"fs[{i}]=function(a) return a end" for i in range(1, count + 1))
    flow, infos = solved(f'''
    fs={{}}
    {functions}
    function main()
      for i=1,#fs do fs[i](1) end
      for f in all(fs) do f("x") end
      return 0
    end
    ''')
    reached = [info for info in infos.values() if info.node is not None and info.node.name is None]
    assert len(reached) == count
    for info in reached:
        assert len(flow.function_contexts[info.index]) == 1
        # reached through the merged call, a function takes anything: every number, string, nil and boolean, and the
        # escaped values, among them the "x" it was passed
        assert flow.parameter(info, 0) == {Primitive.NIL, Primitive.FALSE, Primitive.TRUE, Primitive.NUMBER,
                                           Primitive.STRING, Str(b"x")}


def test_what_the_merged_call_passes_escapes_and_its_functions_take_every_escaped_value():
    count = valueflow.MEGAMORPHIC + 6
    functions = "\n".join(f"fs[{i}]=function(a) return a end" for i in range(1, count + 1))
    flow, infos = solved(f'''
    fs={{}}
    {functions}
    function main()
      _ENV["e"..flr(rnd(2))]=main
      local passed={{}}
      for i=1,#fs do fs[i](passed) end
      local read=_ENV["r"..flr(rnd(2))]
      return 0
    end
    ''')
    passed = flow.variable(variable(infos, "main", "passed"))
    main = next(value for value in flow.global_("main") if isinstance(value, valueflow.Fn))
    # a read of a global by a name the solve can't know can give the table the merged call was passed
    assert passed < flow.variable(variable(infos, "main", "read"))
    for info in infos.values():
        if info.node is not None and info.node.name is None:
            assert passed | {main} < flow.parameter(info, 0)


def test_calls_of_few_functions_still_take_only_what_they_are_passed():
    count = valueflow.MEGAMORPHIC - 1
    functions = "\n".join(f"fs[{i}]=function(a) return a end" for i in range(1, count + 1))
    flow, infos = solved(f'''
    fs={{}}
    {functions}
    function main()
      for i=1,#fs do fs[i](1) end
      return 0
    end
    ''')
    for info in infos.values():
        if info.node is not None and info.node.name is None:
            assert flow.parameter(info, 0) == {ONE}


def test_a_method_holding_more_texts_than_megamorphic_beside_its_function_is_not_merged():
    count = valueflow.MEGAMORPHIC + 6
    texts = "\n".join(f'if rnd(1)<0.5 then o.m="s{i}" end' for i in range(1, count + 1))
    flow, infos = solved(f'''
    o={{m=function(self,a) return a end}}
    function main()
      {texts}
      o:m(1)
      return 0
    end
    ''')
    method = next(info for info in infos.values() if info.node is not None and info.node.name is None)
    assert flow.parameter(method, 1) == {ONE}


def test_a_merged_call_of_a_table_calls_its_handler_without_nesting():
    count = valueflow.MEGAMORPHIC + 6
    functions = "\n".join(f"fs[{i}]=function(a) return a end" for i in range(1, count))
    flow, infos = solved(f'''
    fs={{}}
    {functions}
    callable=setmetatable({{}},{{__call=function(self,a) return fs[a](a) end}})
    add(fs,callable)
    function main()
      for i=1,#fs do fs[i](i) end
      return 0
    end
    ''')
    handler = next(info for info in infos.values() if info.node is not None and info.node.name is None
                   and [var.name for var in info.params] == ["self", "a"])
    assert len(flow.function_contexts[handler.index]) == 1


def test_an_index_function_is_one_call_of_each_access_whatever_tables_it_reads():
    flow, infos = solved('''
    mt={__index=function(t,k) return 0 end}
    function make() return setmetatable({},mt) end
    function other() return setmetatable({y=1},mt) end
    function main()
      local o=rnd(1)<0.5 and make() or other()
      return o.x
    end
    ''')
    index = next(info for info in infos.values() if info.node is not None and info.node.name is None)
    assert len(flow.function_contexts[index.index]) == 1
    assert len(sites(flow.parameter(index, 0))) == 2
    assert flow.parameter(index, 1) == {Str(b"x")}


def test_a_builtin_comparing_with_itself_as_eq_settles():
    flow, infos = solved('''
    mt={__eq=foreach}
    a=setmetatable({},mt)
    a[1]=a
    t={a}
    function main()
      foreach(t,print)
      for v in all(t) do print(v) end
      return 0
    end
    ''')
    assert flow.invoked


def test_an_iterator_comparing_with_itself_as_eq_settles():
    flow, _ = solved('''
    mt={}
    a=setmetatable({},mt) b=setmetatable({},mt)
    t={a,b}
    mt.__eq=all(t)
    function main()
      del(t,a)
      return count(t,b)
    end
    ''')
    assert flow.invoked


def test_builtins_coroutines_start_in_one_frame_with_different_arguments_are_one_call_of_it():
    flow, infos = solved('''
    a={} b={}
    function main()
      coresume(cocreate(rawset),a,1,"x")
      coresume(cocreate(rawset),b,1,2)
      local x,y=a[1],b[1]
      return x,y
    end
    ''')
    assert {Str(b"x"), Num(2 << 16)} <= flow.variable(variable(infos, "main", "x"))
    assert {Str(b"x"), Num(2 << 16)} <= flow.variable(variable(infos, "main", "y"))


def test_a_cocreate_running_in_many_contexts_starts_few_bodies():
    count = valueflow.COROUTINE_CONTEXTS + 8
    calls = "\n".join(f"      run(function(x) return x+{i} end)" for i in range(count))
    flow, infos = solved(f'''
    function run(f)
      f(0)
      local c=cocreate(function(a) yield(f(a)) end)
      coresume(c,1)
    end
    function main()
{calls}
      return 0
    end
    ''')
    body = next(info for info in infos.values() if info.node is not None and info.node.name is None
                and [var.name for var in info.params] == ["a"])
    assert len(flow.function_contexts[body.index]) == valueflow.COROUTINE_CONTEXTS + 1


def test_operators_whose_tables_answer_with_many_metamethods_call_each_once():
    count = valueflow.METAMETHODS_MEGAMORPHIC + 4
    classes = "\n".join(f"add(vs,setmetatable({{}},{{__add=function(a,b) return {i} end}}))"
                        for i in range(1, count + 1))
    flow, infos = solved(f'''
    vs={{}}
    {classes}
    function main()
      local v=rnd(vs)
      return v+1, v+2, v+3
    end
    ''')
    handlers = [info for info in infos.values() if info.node is not None and info.node.name is None]
    assert len(handlers) == count
    for info in handlers:
        assert len(flow.function_contexts[info.index]) == 1


def test_a_read_along_a_chain_of_more_index_tables_than_megamorphic_finds_the_last(monkeypatch):
    count = valueflow.MEGAMORPHIC + 6
    chain = "\n".join(f"t{i}=setmetatable({{}},{{__index=t{i - 1}}})" for i in range(2, count + 1))
    flow, infos, solver = solved_with_solver(monkeypatch, f'''
    t1={{deep="found"}}
    {chain}
    function main()
      local v=t{count}.deep
      return v
    end
    ''')
    assert held(solver, solver.nodes.merged_chain.get(b"__index"))
    assert Str(b"found") in flow.variable(variable(infos, "main", "v"))


def test_collapsing_cycles_leaves_every_set_as_it_was(monkeypatch):
    tree = parse('''
    a={} b={}
    function f(x, y) while rnd(1)>0.5 do x, y = y, x end return x end
    function g(x, n) local y=x or {} while rnd(1)>0.5 do y=f(y, x) end y.v=x return y end
    function main()
      local p=f(a, b)
      local q=g(b, 2)
      p.w=q q.w=p
      return 0
    end
    ''')
    arguments = solving(tree, resolve(tree))
    solvers = []
    init = valueflow._Solver.__init__

    def capture(self, *given):
        solvers.append(self)
        init(self, *given)
    monkeypatch.setattr(valueflow._Solver, "__init__", capture)
    monkeypatch.setattr(valueflow._Solver, "release", lambda self: None)

    def solved_once():
        return valueflow.solve(*arguments)
    merged = []
    merge = valueflow._Solver.merge
    monkeypatch.setattr(valueflow._Solver, "merge", lambda self, component: (merged.append(component),
                                                                              merge(self, component)))
    monkeypatch.setattr(valueflow, "CYCLE_SEARCH_WORK", 1)
    collapsed = solved_once()
    assert merged
    monkeypatch.setattr(valueflow, "CYCLE_SEARCH_WORK", 1 << 62)
    merged.clear()
    apart = solved_once()
    assert not merged
    assert published(collapsed) == published(apart)
    assert held_sets(solvers[0]) == held_sets(solvers[1])


def published(flow) -> dict[str, object]:
    found: dict[str, object] = {}
    for each in dataclasses.fields(flow.sets):
        held = getattr(flow.sets, each.name)
        found[each.name] = {key: flow._decode(bits) if isinstance(bits, int) else bits for key, bits in held.items()} \
            if isinstance(held, dict) else held
    return found


def held_sets(solver) -> dict[tuple, frozenset]:
    retired = {node for context in solver.retired for node in solver.context_nodes[context]}
    return {(type(key), *key): solver.held(node) for node, key in enumerate(solver.keys)
            if node not in retired and solver.bits_held(node)}


def test_an_edge_without_nil_passes_values_on_without_decoding_them(monkeypatch):
    # the reads of a cart whose every table can hold every value pass very many values on through these edges, at
    # every step, and decoding them to take nil out and encoding the rest again cost as much as all of them
    solver = valueflow._Solver(None, {}, {}, lambda name: False, {}, {}, set(), NO_FOLDING)
    source, target = solver.nodes.variable[0], solver.nodes.variable[1]
    solver.edge_without(source, target, valueflow.NIL_VALUE)
    texts = {Str(b"w%d" % i) for i in range(100)}
    decoded = []
    decode = solver.decode
    monkeypatch.setattr(solver, "decode", lambda bits: decoded.append(bits) or decode(bits))
    solver.add(source, {Primitive.NIL} | texts)
    solver.run()
    assert not decoded
    assert solver.held(target) == texts


def test_tables_on_many_chains_are_followed_once_for_all_of_them(monkeypatch):
    # what a read finds at each table along an __index chain is the same for every read whose chain it is on: when
    # every table's __index can be every other, each table is on as many chains as there are tables
    solvers = []
    init = valueflow._Solver.__init__

    def capture(self, *arguments):
        solvers.append(self)
        init(self, *arguments)
    monkeypatch.setattr(valueflow._Solver, "__init__", capture)
    # the test looks at the solver once solved, which empties it
    monkeypatch.setattr(valueflow._Solver, "release", lambda self: None)
    levels, objects = 6, 40
    chain = ["local c0 = {} c0.__index = c0"] + [
        f"local c{i} = setmetatable({{}}, c{i - 1}) c{i}.__index = c{i}" for i in range(1, levels)]
    reads = [f"local o{i} = setmetatable({{}}, c{levels - 1}) printh(o{i}.x)" for i in range(objects)]
    solved("function main()\n" + "\n".join(chain + reads) + "\nend")
    followed = [key for key in solvers[-1].done if isinstance(key, tuple) and key[0] == "missed"]
    assert len(followed) <= objects + levels


def test_reads_through_the_global_table_are_told_from_the_bits_of_what_their_tables_are(monkeypatch):
    # an access in a cart whose every value can be every table reads most of the cart's tables, and the start order
    # asks of each access whether one of them is the global table or reaches it along a chain of __index tables
    solvers = []
    init = valueflow._Solver.__init__

    def capture(self, *arguments):
        solvers.append(self)
        init(self, *arguments)
    monkeypatch.setattr(valueflow._Solver, "__init__", capture)
    # the test looks at the solver once solved, which empties it
    monkeypatch.setattr(valueflow._Solver, "release", lambda self: None)
    tables = "\n".join(f"add(every, {{x = {i}}})" for i in range(50))
    solved(f"""
    every = {{}}
    speed = 1
    function main()
        {tables}
        for t in all(every) do printh(t.x) end
        local env = setmetatable({{}}, {{__index = _ENV}})
        printh(env.speed)
    end
    """)
    solver = solvers[-1]
    reads = solver.table_global_reads(valueflow._GlobalsReach(solver))
    decoded = []
    decode = solver.decode
    monkeypatch.setattr(solver, "decode", lambda bits: decoded.append(bits) or decode(bits))
    found = [reads(fid, op) for fid, function in solver.functions.items() for block in function.blocks
             for op in block.operations if isinstance(op, ir.LoadIndex)]
    assert frozenset({"speed"}) in found
    # what the chains of the tables are made of is decoded once for each table, not each access's tables
    assert sum(bits.bit_count() for bits in decoded) < 50


def test_the_tables_whose_chain_reaches_the_global_table_are_found_going_over_each_link_once(monkeypatch):
    # every object sharing a class shares its chain of __index tables, which following each object's chain on its own
    # goes over again for each of them
    solvers = []
    init = valueflow._Solver.__init__

    def capture(self, *arguments):
        solvers.append(self)
        init(self, *arguments)
    monkeypatch.setattr(valueflow._Solver, "__init__", capture)
    # the test looks at the solver once solved, which empties it
    monkeypatch.setattr(valueflow._Solver, "release", lambda self: None)
    levels, objects = 8, 60
    chain = ["local c0 = setmetatable({}, {__index = _ENV}) c0.__index = c0"] + [
        f"local c{i} = setmetatable({{}}, c{i - 1}) c{i}.__index = c{i}" for i in range(1, levels)]
    made = [f"local o{i} = setmetatable({{}}, c{levels - 1}) printh(o{i}.speed)" for i in range(objects)]
    solved("speed = 1\nfunction main()\n" + "\n".join(chain + made) + "\nend")
    solver = solvers[-1]
    reads = solver.table_global_reads(valueflow._GlobalsReach(solver))
    asked = []
    held = solver.held
    monkeypatch.setattr(solver, "held", lambda node: asked.append(node) or held(node))
    found = [reads(fid, op) for fid, function in solver.functions.items() if isinstance(fid, int)
             for block in function.blocks for op in block.operations if isinstance(op, ir.LoadIndex)]
    assert found.count(frozenset({"speed"})) == objects
    # each table's metatables once, and each metatable's __index tables once
    assert len(asked) <= 2 * (objects + levels) + 3 * levels + 10


def test_the_tables_reaching_the_global_table_kept_across_rounds_are_those_found_afresh(monkeypatch):
    # the start order's rounds keep what reached the global table and follow only the links the solve added since
    solvers = []
    init = valueflow._Solver.__init__

    def capture(self, *arguments):
        solvers.append(self)
        init(self, *arguments)
    monkeypatch.setattr(valueflow._Solver, "__init__", capture)
    # the test looks at the solver once solved, which empties it
    monkeypatch.setattr(valueflow._Solver, "release", lambda self: None)
    solved("""
    speed = 1
    function main()
        local mt = {__index = _ENV}
        local o = setmetatable({}, mt)
        local p, q = {}, {}
        q.__index = nil
        printh(o.speed, p.x, q.x, getmetatable(p), getmetatable(mt))
    end
    """)
    solver = solvers[-1]
    reach = valueflow._GlobalsReach(solver)
    globals_table, reaching = reach.bits()
    tables = [value.site for value in solver.values if isinstance(value, Table) and value.site != valueflow.GLOBALS]
    found = [site for site in tables if reaching & 1 << solver.index[Table(site)]]
    assert reaching & globals_table and len(found) == 1
    meta = next(m.site for m in solver.held(solver.metatable(found[0])) if isinstance(m, Table))
    p, q = [site for site in tables if site not in (found[0], meta)][:2]

    def grown(node: int, value: valueflow.AbstractValue) -> int:
        # the solve is over, so what a node gains is as good as passed on, though it can't make new nodes
        solver.add(node, {value})
        kept = reach.bits()
        assert kept == valueflow._GlobalsReach(solver).bits()
        return kept[1]
    # a metatable before it leads, a handler of one that then does, and a metatable that already leads
    assert not grown(solver.metatable(p), Table(q)) & 1 << solver.index[Table(p)]
    assert grown(solver.field(q, b"__index"), Table(found[0])) & 1 << solver.index[Table(p)]
    assert grown(solver.metatable(meta), Table(q)) & 1 << solver.index[Table(meta)]


def test_a_call_made_in_every_context_of_its_caller_hands_its_callee_the_arguments_once(monkeypatch):
    # the callee's context is the call's syntactic site, so what each of the caller's contexts passes joins in the same
    # parameters: handed over by each of them, a caller with many contexts multiplies the edges into them
    solvers = []
    init = valueflow._Solver.__init__

    def capture(self, *arguments):
        solvers.append(self)
        init(self, *arguments)
    monkeypatch.setattr(valueflow._Solver, "__init__", capture)
    # the test looks at the solver once solved, which empties it
    monkeypatch.setattr(valueflow._Solver, "release", lambda self: None)
    callers = 30
    calls = "\n".join(f"printh(outer({{n={i}}}))" for i in range(callers))
    flow, infos = solved(f"""
    function inner(t) return t.n end
    function outer(t) return inner(t) end
    function main()
        {calls}
    end
    """)
    solver = solvers[-1]
    inner = function(infos, "inner").index
    contexts = [key.function for key in solver.keys if isinstance(key, Param) and isinstance(key.function, Context)
                and key.function.function == inner and key.function.site[0] == "call"]
    assert len(contexts) == 1
    param = solver.find(solver.nodes.param[contexts[0], 0])
    sources = [node for node, targets in enumerate(solver.edges) if targets is not None
               and param in valueflow._targets(targets, solver.find)]
    assert len(sources) == 1
    assert sites(flow.parameter(function(infos, "inner"), 0)) == sites(flow.parameter(function(infos, "outer"), 0))


def test_a_bounded_read_gathers_what_the_tables_it_reads_ask_rather_than_a_node_for_each(monkeypatch):
    flow, infos, solver = solved_with_solver(monkeypatch, '''
    mt={__index=function(t,k) return "fallback" end}
    function make(i) local t={} t[i]=i return setmetatable(t,mt) end
    function main()
      local ts={make(3),{1,2},{3,4},{5,6}}
      local s=""
      for t in all(ts) do
        for i=1,#t do local v=t[i] s..=tostr(v) end
      end
      return s
    end
    ''')
    read = flow.variable(variable(infos, "main", "v"))
    # make's table misses the elements below 3, which its __index answers
    assert Str(b"fallback") in read and Primitive.NUMBER in read, read
    assert not [key for key in solver.keys if isinstance(key, Lookup) and isinstance(key.site, tuple)]


def test_calls_of_a_table_made_before_it_has_a_call_handler_reach_the_handler_once_it_does():
    flow, infos = solved('''
    mt={}
    o=setmetatable({},mt)
    function handler(self,a) return a end
    function main()
      return o(5),o("s")
    end
    function _update()
      mt.__call=handler
    end
    ''')
    handler = function(infos, "handler")
    assert {type(value) for value in flow.parameter(handler, 0)} == {Table}
    # each call waiting on the table gets its own arguments to the handler
    assert len(flow.parameter(handler, 1)) == 2, flow.parameter(handler, 1)


def test_unpack_gives_at_each_position_what_every_table_it_can_unpack_holds_there():
    flow, infos = solved('''
    function main()
      local t=rnd(1)<0.5 and {1,2} or {"a","b","c"}
      local a,b,c,d=unpack(t)
      local e,f=unpack(t, 2)
      return a,b,c,d,e,f
    end
    ''')
    def held(name):
        return flow.variable(variable(infos, "main", name))
    # both tables have a first and a second element
    assert held("a") == {ONE, Str(b"a")}
    assert held("b") == {Num(2 << 16), Str(b"b")}
    assert held("c") == {Str(b"c"), Primitive.NIL}
    assert held("d") == {Primitive.NIL}
    # started elsewhere, each result can be any element
    assert held("e") == held("f") == {Primitive.NUMBER, Str(b"a"), Str(b"b"), Str(b"c"), Primitive.NIL}


def test_every_key_read_along_a_chain_finds_what_its_tables_hold_whether_or_not_the_chain_merges():
    for depth in (3, valueflow.MEGAMORPHIC + 6):
        links = "\n".join(f"t{i}.__index=t{i} t{i + 1}=setmetatable({{}},t{i})" for i in range(depth))
        flow, infos = solved(f'''
        t0={{x=1}}
        {links}
        function main()
          local t=t{depth}
          local a,b=t.x,t.y
          t.y="s"
          local c=t.y
          return a,b,c
        end
        ''')
        assert numeric(flow.variable(variable(infos, "main", "a"))), depth
        assert Primitive.NIL in flow.variable(variable(infos, "main", "b")), depth
        assert {Primitive.STRING, Str(b"s")} & flow.variable(variable(infos, "main", "c")), depth


def test_a_key_read_along_a_chain_longer_than_the_stack_is_deep_catches_up_with_it(monkeypatch):
    # a chain only this long when it never merges, as it would past MEGAMORPHIC tables
    monkeypatch.setattr(valueflow, "MEGAMORPHIC", 1 << 30)
    depth = sys.getrecursionlimit()
    links = "\n".join(f"t{i}.__index=t{i} t{i + 1}=setmetatable({{}},t{i})" for i in range(depth))
    flow, infos = solved(f'''
    t0={{x=1,y="s"}}
    {links}
    function main()
      local t=t{depth}
      local a,b=t.x
      -- read only once the read of x has gone down the whole chain, so the read of y catches up with every link
      if a then b=t.y end
      return a,b
    end
    ''')
    assert numeric(flow.variable(variable(infos, "main", "a")))
    assert {Primitive.STRING, Str(b"s")} & flow.variable(variable(infos, "main", "b"))


def test_a_read_along_a_chain_finds_nil_only_where_the_chain_can_end_at_a_table_missing_its_key():
    flow, infos = solved('''
    base={x=1}
    base.__index=base
    ended={}
    ended.__index=nil
    o=setmetatable({},base)
    p=setmetatable({},ended)
    function main()
      local a,b,c=o.x,o.y,p.x
      return a,b,c
    end
    ''')
    assert flow.variable(variable(infos, "main", "a")) == {Primitive.NUMBER} or \
        Primitive.NIL not in flow.variable(variable(infos, "main", "a")), flow.variable(variable(infos, "main", "a"))
    assert Primitive.NIL in flow.variable(variable(infos, "main", "b"))
    assert Primitive.NIL in flow.variable(variable(infos, "main", "c"))


def test_the_handlers_of_every_metatable_a_site_can_have_answer_its_operators():
    flow, infos = solved('''
    mt1={__add=function(a,b) return 1 end}
    mt2={__add=function(a,b) return "s" end}
    function pick() if rnd(1)<0.5 then return mt1 end return mt2 end
    function main()
      local o=setmetatable({},pick())
      local p=setmetatable({},rnd(1)<0.5 and mt1 or mt2)
      local r,q=o+1,p+1
      return r,q
    end
    ''')
    for name in "rq":
        held = flow.variable(variable(infos, "main", name))
        assert numeric(held) and {Primitive.STRING, Str(b"s")} & held, held


def test_a_number_key_write_stores_its_value_along_every_chain_of_newindex_tables_and_functions():
    flow, infos = solved('''
    a={}
    got=nil
    b=setmetatable({},{__newindex=a})
    c=setmetatable({},{__newindex=b})
    d=setmetatable({},{__newindex=function(t,k,v) got=v end})
    e=setmetatable({},{__newindex=d})
    function main()
      local t=rnd(1)<0.5 and c or e
      t[1]="s"
      local x,y=a[1],got
      return x,y
    end
    ''')
    for name in "xy":
        assert {Primitive.STRING, Str(b"s")} & flow.variable(variable(infos, "main", name)), name


def test_a_bounded_read_follows_every_index_table_and_function_a_table_can_have():
    flow, infos = solved('''
    function main()
      local numbers,texts={1,2,3},{"a","b","c"}
      local asked=setmetatable({},{__index=function(t,k) return true end})
      local o=setmetatable({},rnd(1)<0.5 and {__index=numbers} or {__index=texts})
      local p=setmetatable({},rnd(1)<0.5 and {__index=asked} or {__index=numbers})
      for i=1,3 do
        local v,w=o[i],p[i]
        printh(tostr(v)..tostr(w))
      end
    end
    ''')
    v, w = (flow.variable(variable(infos, "main", name)) for name in "vw")
    assert Primitive.NUMBER in v and {Primitive.STRING, Str(b"a")} & v, v
    assert Primitive.NUMBER in w and Primitive.TRUE in w, w


def test_an_access_calls_the_index_and_newindex_functions_of_every_table_it_reaches():
    flow, infos = solved('''
    read,written={},{}
    a=setmetatable({},{__index=function(t,k) return 1 end,__newindex=function(t,k,v) written[1]=v end})
    b=setmetatable({},{__index=function(t,k) return "s" end})
    c={x=true}
    function main()
      local r=rnd(3)
      local o=r<1 and a or r<2 and b or c
      local x=o.x
      o.y=false
      local w=written[1]
      return x,w
    end
    ''')
    x = flow.variable(variable(infos, "main", "x"))
    assert numeric(x) and {Primitive.STRING, Str(b"s")} & x and Primitive.TRUE in x, x
    assert Primitive.FALSE in flow.variable(variable(infos, "main", "w"))


def test_the_tables_of_every_chain_whose_index_can_be_a_function_are_found_in_one_node(monkeypatch):
    # each object's chain is its own batch of tables, which a node of each chain's own for each batch gathered again
    solvers = []
    init = valueflow._Solver.__init__

    def capture(self, *arguments):
        solvers.append(self)
        init(self, *arguments)
    monkeypatch.setattr(valueflow._Solver, "__init__", capture)
    # the test looks at the solver once solved, which empties it
    monkeypatch.setattr(valueflow._Solver, "release", lambda self: None)
    levels, objects = 6, 40
    chain = ["local c0 = setmetatable({}, {__index = function(t, k) return 'found' end}) c0.__index = c0"] + [
        f"local c{i} = setmetatable({{}}, c{i - 1}) c{i}.__index = c{i}" for i in range(1, levels)]
    made = [f"local o{i} = setmetatable({{}}, {{__index = c{i % levels}}}) x = o{i}.missing" for i in range(objects)]
    flow, _ = solved("function main()\n" + "\n".join(chain + made) + "\nend")
    assert Str(b"found") in flow.global_("x")
    solver = solvers[-1]
    handled = [key for key in solver.keys if isinstance(key, FunctionsHandled)]
    assert len(handled) <= 2, handled


def test_what_getmetatable_gives_is_found_once_for_each_metatable(monkeypatch):
    # each table here can have each metatable, and taken apart for every pair what each metatable shows is gathered
    # again for every table
    solvers = []
    init = valueflow._Solver.__init__

    def capture(self, *arguments):
        solvers.append(self)
        init(self, *arguments)
    monkeypatch.setattr(valueflow._Solver, "__init__", capture)
    # the test looks at the solver once solved, which empties it
    monkeypatch.setattr(valueflow._Solver, "release", lambda self: None)
    metas, objects = 8, 40
    made = "\n".join(f"add(objects, setmetatable({{n = {i}}}, metas[flr(rnd({metas})) + 1]))" for i in range(objects))
    flow, _ = solved(f"""
    metas = {{{{__metatable = "locked"}}, {", ".join("{}" for _ in range(metas - 1))}}}
    objects = {{}}
    function main()
        {made}
        for o in all(objects) do shown = getmetatable(o) end
    end
    """)
    shown = flow.global_("shown")
    assert Str(b"locked") in shown and sum(isinstance(value, Table) for value in shown) == metas - 1, shown
    solver = solvers[-1]
    filters = [key for key in solver.done if isinstance(key, tuple) and key[0] == "without"]
    assert len(filters) <= 2 * metas + objects, len(filters)


def test_an_access_reading_many_tables_calls_their_index_functions_without_a_call_for_each_table(monkeypatch):
    # the __index functions of every table an access reads are one call of the access, whose handlers the access
    # joins for each batch of tables rather than each table on its own
    solvers = []
    init = valueflow._Solver.__init__

    def capture(self, *arguments):
        solvers.append(self)
        init(self, *arguments)
    monkeypatch.setattr(valueflow._Solver, "__init__", capture)
    # the test looks at the solver once solved, which empties it
    monkeypatch.setattr(valueflow._Solver, "release", lambda self: None)
    objects = 40
    made = "\n".join(f"add(objects, setmetatable({{n = {i}}}, mt))" for i in range(objects))
    flow, _ = solved(f"""
    mt = {{__index = function(t, k) return "asked" end}}
    objects = {{}}
    function main()
        {made}
        for o in all(objects) do x = o.missing end
    end
    """)
    assert Str(b"asked") in flow.global_("x")
    solver = solvers[-1]
    calls = [key for key in solver.done if isinstance(key, tuple) and key[0] in ("index call", "index summary")]
    assert len(calls) <= 4, calls
    handlers = {solver.find(index) for index in solver.nodes.index_handlers.values()}
    joined = [node for node, targets in enumerate(solver.edges) if targets is not None
              and handlers & set(valueflow._targets(targets, solver.find))]
    assert len(joined) <= 4, len(joined)


def test_a_pairs_copy_writes_each_name_what_the_walked_table_holds_under_it():
    flow, infos = solved('''
    function copy(a,b) for k,v in pairs(a) do b[k]=v end return b end
    function main()
      local x=copy({p=1,q="s"},{})
      local y=copy({r=true,[1]=2},{})
      local p,q,r,e=x.p,x.q,y.r,y[1]
      return p,q,r,e
    end
    ''')
    assert flow.variable(variable(infos, "main", "p")) == {ONE, Primitive.NIL}
    assert flow.variable(variable(infos, "main", "q")) == {Str(b"s"), Primitive.NIL}
    assert flow.variable(variable(infos, "main", "r")) == {Primitive.TRUE, Primitive.NIL}
    assert flow.variable(variable(infos, "main", "e")) == {Num(2 << 16), Primitive.NIL}


def test_a_copy_through_pairs_a_table_takes_over_writes_whatever_its_handler_gives():
    flow, infos = solved('''
    function copy(a,b) for k,v in pairs(a) do b[k]=v end return b end
    function main()
      local odd=setmetatable({p=1},{__pairs=function(t) return function(t,k) if k==nil then return "z","w" end end,t,nil end})
      local x=copy(odd,{})
      local z=x.z
      return z
    end
    ''')
    assert Str(b"w") in flow.variable(variable(infos, "main", "z"))


def test_a_copy_of_number_keys_a_handler_takes_over_later_writes_its_elements_once():
    flow, infos = solved('''
    function main()
      local x={}
      for k,v in pairs({1,2}) do x[k]=v end
      local odd=setmetatable({},{__pairs=function(t) return function(t,k) if k==nil then return 1,"w" end end,t,nil end})
      local walked={1,2}
      for i=1,2 do
        for k,v in pairs(walked) do x[k]=v end
        walked=odd
      end
      local e=x[1]
      return e
    end
    ''')
    assert Str(b"w") in flow.variable(variable(infos, "main", "e"))


def test_a_copy_of_more_tables_than_megamorphic_writes_any_of_their_values_under_any_of_their_keys():
    count = valueflow.MEGAMORPHIC + 1
    tables = " or ".join(f'(rnd()<0.5 and {{n="v",m="w{i}"}})' for i in range(count))
    flow, infos = solved(f'''
    function main()
      local x={{}}
      local walked={tables} or {{}}
      for k,v in pairs(walked) do x[k]=v end
      local n=x.n
      return n
    end
    ''')
    # one write rather than a copy for each table, as a call past MEGAMORPHIC callees is one call of all of them
    assert Str(b"w0") in flow.variable(variable(infos, "main", "n"))


def test_a_copy_into_more_tables_than_megamorphic_writes_any_of_their_values_under_any_of_their_keys():
    count = valueflow.MEGAMORPHIC + 1
    tables = " or ".join(f"(rnd()<0.5 and {{}})" for i in range(count))
    flow, infos = solved(f'''
    function main()
      local x={tables} or {{}}
      for k,v in pairs({{n="v",m="w"}}) do x[k]=v end
      local n=x.n
      return n
    end
    ''')
    assert Str(b"w") in flow.variable(variable(infos, "main", "n"))


def test_a_copy_writes_the_names_past_megamorphic_of_all_it_walks_as_any_string_the_same_whichever_come_first():
    count = valueflow.MEGAMORPHIC // 2 + 3
    ones = ",".join(f'a{i}="v{i}"' for i in range(count))
    others = ",".join(f'b{i}="w{i}"' for i in range(count))
    flow, infos = solved(f'''
    function main()
      local x={{}}
      local walked=rnd()<0.5 and {{{others}}} or {{{ones}}}
      for k,v in pairs(walked) do x[k]=v end
      local one,other=x.a0,x.b0
      return one,other
    end
    ''')
    # as many tables have each name, so the names go by their bytes: every a before any b
    one = flow.variable(variable(infos, "main", "one"))
    other = flow.variable(variable(infos, "main", "other"))
    last = max(f"b{i}" for i in range(count))
    assert Str(b"w" + last[1:].encode()) in one
    assert not any(isinstance(v, Str) and v.value.startswith(b"v") for v in other)


def test_a_copy_of_more_names_than_megamorphic_writes_them_as_any_string():
    count = valueflow.MEGAMORPHIC + 6
    fields = ",".join(f'k{i}="v{i}"' for i in range(count))
    flow, infos = solved(f'''
    function copy(a,b) for k,v in pairs(a) do b[k]=v end return b end
    function main()
      local x=copy({{{fields}}},{{}})
      local first=x.k0
      return first
    end
    ''')
    # one node of every name's values for each written table, as a write past MEGAMORPHIC names has
    assert Str(f"v{count - 1}".encode()) in flow.variable(variable(infos, "main", "first"))


def test_a_factory_reading_back_a_field_it_set_keeps_its_table_apart_from_what_callers_write_to_theirs():
    flow, infos = solved('''
    function make()
      local b={}
      b.r=rnd(1)
      local r=b.r
      b.s=r
      return b
    end
    function main()
      local x=make()
      x.r=nil
      return 0
    end
    ''')
    assert flow.variable(variable(infos, "make", "r")) == {Primitive.NUMBER}


def test_reference_counting_frees_the_solver_once_its_facts_are_taken():
    # compiles pause collections, so whatever the solve built held in a cycle would stay until the compile ends
    src = '''
    proto={hit=function(self) self.n+=1 end}
    function make() return setmetatable({n=0}, {__index=proto}) end
    function _update()
      local o=make()
      o:hit()
      local t={x=1}
      t.x+=1
      local co=cocreate(function(v) yield(t.x+v) end)
      coresume(co, 2)
      for k,v in pairs(t) do print(k..v) end
    end
    '''
    tree = parse(src)
    res = resolve(tree)
    arguments = solving(tree, res)
    held = []
    finish = valueflow._finish

    def finishing(solver):
        held.extend(weakref.ref(part) for part in (solver, solver.absence, solver.effect_graph,
                                                    solver.effect_graph.graph, solver.field_forwarding))
        return finish(solver)
    valueflow._finish = finishing
    enabled = gc.isenabled()
    gc.disable()
    try:
        flow = valueflow.solve(*arguments)
        assert held and not [ref for ref in held if ref() is not None]
    finally:
        valueflow._finish = finish
        if enabled:
            gc.enable()
    assert flow.invoked


def test_kinds_of_a_set_are_those_of_its_values_by_type():
    values = [Primitive.NIL, Primitive.TRUE, Primitive.STRING, ONE, Str(b"x"), Table(3), valueflow.Fn(1),
              valueflow.Native("add"), valueflow.Iterator(2), valueflow.Coroutine(4)]
    for count in range(len(values) + 1):
        chosen = values[:count]
        expected = 0
        for value in chosen:
            expected |= valueflow.kind(value)
        assert valueflow.kinds(chosen) == expected
        assert valueflow.kinds(frozenset(chosen)) == expected
        assert valueflow.kinds(iter(chosen)) == expected


def test_an_existing_keyed_call_accepts_new_bundles_and_their_later_values(monkeypatch):
    _, infos, solver = solved_with_solver(monkeypatch, '''
    function identity(value) return value end
    function main() return identity(1) end
    ''')
    identity = function(infos, "identity")
    call = next(call for call in solver.site_calls.values() if call.callee.function == identity.index)
    key, result = call.callers[0]
    args = solver.values_bundle(("later arguments",), [frozenset({Str(b"new bundle")})])
    solver.invoke_function(key, call.callee, args, result, call.entry == valueflow.EntryMode.GENERIC)
    solver.run()
    assert Str(b"new bundle") in held(solver, solver.nodes.position.get((result, 0)))
    solver.add(args[0], {Str(b"later value")})
    solver.run()
    assert {ONE, Str(b"new bundle"), Str(b"later value")} <= held(solver, solver.nodes.position.get((result, 0)))
