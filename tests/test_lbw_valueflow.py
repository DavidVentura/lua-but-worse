"""The whole-cart value flow (lbw/valueflow.py): what each variable, parameter and field can hold."""
from lbw import valueflow
from lbw.codegen import CartGen, ENTRY_POINTS
from lbw.compile import builtins_from
from lbw.lattice import FUN, NIL, NUM, STR, TAB
from lbw.parser import parse
from lbw.resolve import resolve
from lbw.valueflow import Primitive, Str, Table
from test_lbw_cases import ROOT


# the console's API, for the builtins carts call on it, as pico-8 has them (load, reload)
CONSOLE = (ROOT.parent / "src" / "console_api.h", "CONSOLE_API", "p8_", "CONSOLE_DIRECT_API")


def solved(src: str, apis: tuple = ()):
    tree = parse(src)
    res = resolve(tree)
    cart = CartGen(tree, res, builtins_from(list(apis)), [], "cart.lua", True)
    flow = valueflow.solve(res, cart.lowered_functions, cart.is_builtin, cart.direct, cart.facts, ENTRY_POINTS + ("main",),
                           cart.constant_functions.get("_init"))
    return flow, valueflow._infos(res)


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
    assert id(update) in flow.through_values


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
    assert valueflow.kinds(flow.variable(variable(infos, "read", "x"))) == NUM | NIL
    assert flow.variable(variable(infos, "read", "name")) == {Str(b"a"), Primitive.NIL}


def test_a_constructor_field_reads_without_nil():
    flow, infos = solved('''
    function main()
      local v={x=1,y=2}
      local x=v.x
      return 0
    end
    ''')
    assert flow.variable(variable(infos, "main", "x")) == {Primitive.NUMBER}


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


def test_each_result_of_a_call_is_told_apart():
    flow, infos = solved('''
    function two() return 1, "a" end
    function main()
      local a, b, c = two()
      return 0
    end
    ''')
    assert flow.variable(variable(infos, "main", "a")) == {Primitive.NUMBER}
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
    assert flow.variable(variable(infos, "main", "a")) == {Primitive.NUMBER}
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
    assert Primitive.NUMBER in flow.variable(variable(infos, "main", "got"))
    body = next(info for info in infos.values() if info.node is not None and info.node.name is None)
    assert flow.parameter(body, 0) >= {Primitive.NUMBER}
    assert Str(b"again") in flow.variable(next(var for var in body.locals if var.name == "back"))


def test_engine_entry_points_are_called_through_values():
    flow, infos = solved('''
    function _update() end
    function helper() end
    function main() helper() return 0 end
    ''')
    assert id(function(infos, "_update")) in flow.through_values
    assert id(function(infos, "helper")) not in flow.through_values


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
    flow, infos = solved('''
    function main()
      local numbers, mixed, kept, chars = split("1,2,0x3"), split("1;a", ";"), split("1,2", ",", false), split("ab", "")
      local n, m, k, c = numbers[1], mixed[1], kept[1], chars[1]
      return 0
    end
    ''')
    def kinds(name):
        return valueflow.kinds(flow.variable(variable(infos, "main", name))) & ~NIL
    assert kinds("n") == NUM
    assert kinds("m") == NUM | STR
    assert kinds("k") == STR
    assert kinds("c") == STR


def test_split_of_an_unknown_string_can_give_either():
    flow, infos = solved('''
    function main()
      local n = split(sub("1,a", 1))[1]
      return 0
    end
    ''')
    assert valueflow.kinds(flow.variable(variable(infos, "main", "n"))) & ~NIL == NUM | STR


def test_top_level_code_reads_a_builtin_before_the_cart_overrides_it():
    flow, _ = solved('''
    saved = tostr
    function tostr(v) return saved(v) end
    function main() printh(tostr(1)) return 0 end
    ''')
    assert valueflow.Native("tostr") in flow.global_("saved")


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
