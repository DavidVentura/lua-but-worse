from conftest import emitted_function
from lbw import ir
from lbw.function_index import FunctionIndex
from lbw.lattice import Body
from lbw.ownership import Lifetimes, Ownership, ownerships


def owned(source, name):
    emitter = emitted_function(source, name, body=Body.GENERIC)
    function = emitter.function
    cart = emitter.cart
    found = ownerships(function, emitter.flow, cart.flow, Body.GENERIC, FunctionIndex(function).definitions, emitter.locals.kinds.keys(),
                       Lifetimes(cart.captured_functions, cart.framed, cart.pinned, cart.flow.made_texts))
    return function, found


def test_values_own_their_references_by_what_they_can_be():
    source = '''
    function f(n)
        local t = {n}
        local s = "a"..n
        return t, n + 1, s, "b"
    end
    function main() local t, n, s = f(rnd(1)) printh(#t..n..s) return 0 end
    '''
    function, found = owned(source, "f")
    by_op = {type(op).__name__ + (op.operator.name if isinstance(op, ir.Compute) else ""): found.values[op.result]
             for block in function.blocks for op in block.operations if isinstance(op, (ir.Allocate, ir.Compute))}
    assert by_op["Allocate"] == Ownership.COUNTED_REFERENCE
    assert by_op["ComputeADD"] == Ownership.SCALAR
    assert by_op["ComputeCONCATENATE"] == Ownership.MAYBE_COUNTED
    constants = [found.values[op.result] for block in function.blocks for op in block.operations
                 if isinstance(op, ir.Constant) and op.value == b"b"]
    assert constants and set(constants) == {Ownership.IMMORTAL_REFERENCE}
    t, = [b for b in found.locals if b.var.name == "t"]
    assert found.of_binding(t) == Ownership.COUNTED_REFERENCE
    assert found.of_binding(ir.Cell(0)) == Ownership.MAYBE_COUNTED


def test_how_a_set_is_owned_is_found_once_for_the_cart_and_the_same_as_value_by_value():
    from lbw.lattice import ANY, NUM, STR
    from lbw.ownership import classify, counts, lifetime_of
    from lbw.valueflow import Num, Primitive, Str, kind
    lifetimes = Lifetimes(frozenset(), frozenset(), {}, frozenset())
    values = frozenset({Primitive.NIL, Num(1 << 16), Str(b"x"), Primitive.STRING})
    for types in (NUM, STR, NUM | STR, ANY):
        expected = classify(types, lifetime_of(frozenset(v for v in values if kind(v) & types),
                                               frozenset(), frozenset(), {}, frozenset()))
        assert lifetimes.owned(types, values) == expected
        assert lifetimes.owned(types, frozenset(values)) is lifetimes.found_owned[types, values]
    assert lifetimes.counts(values) == counts(values, frozenset(), frozenset(), {}, frozenset())
    assert values in lifetimes.found_counts
