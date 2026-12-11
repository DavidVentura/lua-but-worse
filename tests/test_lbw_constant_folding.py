"""Constants in the value flow (valueflow.Num, folded_operator, _Solver.fold_builtin): numbers are a flat lattice of
one constant or any number, operators and builtins on constants give constants, and what the flow folded the same
everywhere it ran becomes constants in the code."""
from lbw import ir, valueflow
from lbw.codegen import CartGen
from lbw.cartfold import Folding
from lbw.compile import builtins_from
from lbw.parser import parse
from lbw.resolve import resolve
from lbw.valueflow import NIL_VALUE, Num, Primitive, Str, folded_operator, one_constant, raw_equality
from conftest import EVALUATOR, NO_FOLDING

ONE, TWO = Num(1 << 16), Num(2 << 16)


def test_arithmetic_on_constants_is_pico8s():
    assert folded_operator("+", (ONE, TWO)) == Num(3 << 16)
    assert folded_operator("/", (ONE, TWO)) == Num(1 << 15)
    assert folded_operator("\\", (Num(7 << 16), TWO)) == Num(3 << 16)
    assert folded_operator("-", (ONE,)) == Num(-(1 << 16))
    # 32767 + 1 wraps as the runtime's 16.16 numbers do
    assert folded_operator("+", (Num(0x7fff << 16), ONE)) == Num(-(0x8000 << 16))


def test_a_division_by_zero_is_left_to_the_runtime():
    for operator in ("/", "%", "\\"):
        assert folded_operator(operator, (ONE, Num(0))) is None


def test_bitwise_operators_on_constants_are_pico8s():
    assert folded_operator("&", (Num(0x12345678), Num(0x00ff00ff))) == Num(0x00340078)
    assert folded_operator("<<", (ONE, Num(15 << 16))) == Num(-(1 << 31))
    assert folded_operator(">>>", (Num(-(1 << 16)), ONE)) == Num(0x7fff8000)
    assert folded_operator("<<>", (Num(-0x7fffffff), ONE)) == Num(3)
    assert folded_operator("~", (Num(0),)) == Num(-1)
    # pico-8 converts a string operand at runtime, which the solve leaves to it
    assert folded_operator("&", (Str(b"3"), ONE)) is None


def test_comparisons_of_constants_are_constants():
    assert folded_operator("<", (ONE, TWO)) == Primitive.TRUE
    assert folded_operator(">=", (ONE, TWO)) == Primitive.FALSE
    assert folded_operator("<", (Str(b"a"), Str(b"b"))) == Primitive.TRUE
    # pico-8 errors comparing a number with a string
    assert folded_operator("<", (ONE, Str(b"b"))) is None


def test_the_length_of_a_constant_string_is_a_constant():
    assert folded_operator("#", (Str(b"abc"),)) == Num(3 << 16)
    assert folded_operator("#", (ONE,)) is None


def test_one_constant_is_a_set_of_a_single_constant():
    assert one_constant(frozenset({ONE})) == ONE
    assert one_constant(frozenset({Primitive.NIL})) == Primitive.NIL
    assert one_constant(frozenset({Primitive.NUMBER})) is None
    assert one_constant(frozenset({ONE, Primitive.NIL})) is None


def test_numbers_compare_equal_only_where_they_can_be_the_same():
    single: set[int] = set()
    assert raw_equality(frozenset({ONE}), frozenset({ONE}), single) == {Primitive.TRUE}
    assert raw_equality(frozenset({ONE}), frozenset({TWO}), single) == {Primitive.FALSE}
    assert raw_equality(frozenset({ONE}), frozenset({Primitive.NUMBER}), single) == {Primitive.TRUE, Primitive.FALSE}


def test_a_set_holds_one_number_at_most():
    solver = valueflow._Solver(None, {}, {}, lambda name: False, {}, {}, set(), NO_FOLDING)
    node = solver.nodes.variable[0]
    solver.add(node, {ONE})
    solver.run()
    assert solver.held(node) == {ONE}
    solver.add(node, {TWO} | NIL_VALUE)
    solver.run()
    assert solver.held(node) == {Primitive.NUMBER, Primitive.NIL}
    # and gives way to any number at once
    other = solver.nodes.variable[1]
    solver.add(other, {Primitive.NUMBER})
    solver.add(other, {ONE})
    solver.run()
    assert solver.held(other) == {Primitive.NUMBER}


def compiled(src: str) -> CartGen:
    tree = parse(src)
    res = resolve(tree)
    return CartGen(tree, res, builtins_from(EVALUATOR, []), [], "cart.lua", True, folding=Folding.BUILTINS)


def operations(cart: CartGen, name: str) -> list:
    info = next(info for info in valueflow._infos(cart.res).values()
                if info.node is not None and info.node.name == name)
    return [op for block in cart.lowered_functions[info.index].blocks for op in block.operations]


def test_a_branch_a_constant_comparison_decides_is_gone():
    ops = operations(compiled('''
    limit = 3
    function main()
      if limit > 5 then printh("never") end
      printh("always")
      return 0
    end
    '''), "main")
    printed = [op.value for op in ops if isinstance(op, ir.Constant) and isinstance(op.value, bytes)]
    assert printed == [b"always"]


def test_a_counter_holds_any_number_once_it_holds_two():
    cart = compiled('''
    function main()
      local i = 0
      while i < 10 do i += 1 end
      printh(i)
      return 0
    end
    ''')
    info = next(info for info in valueflow._infos(cart.res).values() if info.node is not None and info.node.name == "main")
    var = next(var for var in info.locals if var.name == "i")
    assert cart.flow.variable(var) == {Primitive.NUMBER}


def test_concatenated_constants_are_a_constant_name():
    cart = compiled('''
    function main()
      local name = "sp".."r"..1
      printh(name)
      return 0
    end
    ''')
    info = next(info for info in valueflow._infos(cart.res).values() if info.node is not None and info.node.name == "main")
    var = next(var for var in info.locals if var.name == "name")
    assert cart.flow.variable(var) == {Str(b"spr1")}


def test_a_builtin_folded_everywhere_it_runs_is_its_results():
    ops = operations(compiled('''
    function main()
      local x = 2
      printh(sqrt(x * 8) .. chr(ord("a") + 1))
      return 0
    end
    '''), "main")
    assert not any(isinstance(op, ir.Call) and isinstance(op.target, ir.Builtin) and op.target.name != "printh"
                   for op in ops)
    assert b"4b" in [op.value for op in ops if isinstance(op, ir.Constant)]


def test_a_builtin_whose_argument_varies_is_called():
    ops = operations(compiled('''
    function f(x) printh(sqrt(x)) end
    function main() f(4) f(9) return 0 end
    '''), "f")
    assert any(isinstance(op, ir.Call) and isinstance(op.target, ir.Builtin) and op.target.name == "sqrt" for op in ops)


def test_split_of_each_of_several_constant_strings_gives_their_pieces():
    cart = compiled('''
    function parse(s) local t = split(s) return t[1] end
    function main() printh(parse("a,b")) printh(parse("c")) return 0 end
    ''')
    info = next(info for info in valueflow._infos(cart.res).values() if info.node is not None and info.node.name == "parse")
    # the first piece of each, as a read of a position finds what is there
    assert cart.flow.result(info.index, 0) == {Str(b"a"), Str(b"c")}


def test_a_builtin_given_several_constants_at_once_is_its_own_model():
    cart = compiled('''
    function main()
      for s in all({"1,2", "x"}) do
        local first = split(s)[1]
        printh(first)
      end
      return 0
    end
    ''')
    info = next(info for info in valueflow._infos(cart.res).values() if info.node is not None and info.node.name == "main")
    var = next(var for var in info.locals if var.name == "first")
    # the call stays, and what it gives at each position is the pieces of each text there
    assert cart.flow.variable(var) == {Num(1 << 16), Str(b"x")}
    assert any(isinstance(op, ir.Call) and isinstance(op.target, ir.Builtin) and op.target.name == "split"
               for op in operations(cart, "main"))


def test_a_folded_call_ending_a_constructor_is_stored_in_it():
    ops = operations(compiled('''
    function main()
      local t = {1, unpack(split("2,3"))}
      printh(#t)
      return 0
    end
    '''), "main")
    assert not any(isinstance(op, ir.Call) and isinstance(op.target, ir.Builtin) and op.target.name != "printh"
                   for op in ops)
    (allocation,) = [op for op in ops if isinstance(op, ir.Allocate)]
    assert allocation.array == 3
    constants = {op.result: op.value for op in ops if isinstance(op, ir.Constant)}
    stored = sorted((constants[op.key], constants[op.value]) for op in ops if isinstance(op, ir.StoreIndex))
    assert stored == [(1 << 16, 1 << 16), (2 << 16, 2 << 16), (3 << 16, 3 << 16)]


def test_a_bitwise_operator_on_constants_is_a_constant():
    cart = compiled('''
    function main()
      local mask = 1 << 4 | 0x0.8
      printh(mask)
      return 0
    end
    ''')
    info = next(info for info in valueflow._infos(cart.res).values() if info.node is not None and info.node.name == "main")
    var = next(var for var in info.locals if var.name == "mask")
    assert cart.flow.variable(var) == {Num((16 << 16) | 0x8000)}
