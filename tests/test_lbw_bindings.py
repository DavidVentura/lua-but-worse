from conftest import emitted_function
from lbw import ir
from lbw.bindings import BindingKind, bindings
from lbw.function_index import FunctionIndex
from lbw.idioms import idioms
from lbw.lattice import Body
from lbw.resolve import LocalRef


def held(source, name):
    emitter = emitted_function(source, name, body=Body.GENERIC)
    function = emitter.function
    defined = FunctionIndex(function).definitions
    walks = {op.state for block in function.blocks for op in block.operations if isinstance(op, ir.IteratorNext)}
    found = idioms(function, emitter.flow, emitter.info, defined, walks, emitter.cart.unread_globals)
    plan = bindings(function, emitter.flow, emitter.info, defined, found, walks,
                    emitter.info.index in emitter.cart.coroutine_bodies, emitter.resumable)
    return function, plan, {b.var.name: kind for b, kind in plan.kinds.items() if isinstance(b, LocalRef)}


def test_each_local_is_held_as_what_it_can_be():
    source = '''
    function f(p, q)
        local n = 0
        local s = true
        local t = {}
        local w = ""
        for i=1,3 do n += i w = w..i end
        q = {}
        local g = function() return t end
        t = {1}
        if rnd(1) > 0.5 then s = nil end
        return n, s, g, w, p, q
    end
    function main() printh(f({}, {})) return 0 end
    '''
    _, _, kinds = held(source, "f")
    assert kinds["n"] == BindingKind.NUM
    assert kinds["s"] == BindingKind.SCALAR
    assert kinds["t"] == BindingKind.BOX
    assert kinds["w"] == BindingKind.BUILDER
    assert kinds["p"] == BindingKind.PARAM
    assert kinds["q"] == BindingKind.SLOT


def test_a_loop_variable_lends_what_the_step_gave_and_borrows_from_it():
    source = '''
    function f(list) local s = "" for v in all(list) do s = s..v.n end return s end
    function main() printh(f({{n=1},{n=2}})) return 0 end
    '''
    function, plan, kinds = held(source, "f")
    assert kinds["v"] == BindingKind.ELEMENT
    v, = [b for b in plan.kinds if isinstance(b, LocalRef) and b.var.name == "v"]
    store, = [op for block in function.blocks for op in block.operations if isinstance(op, ir.Store) and op.binding == v]
    assert plan.borrows[v] == (store.value,)


def test_a_generic_for_calling_its_iterator_steps_at_its_own_statement():
    source = '''
    function each(list) local i = 0 return function() i += 1 return list[i] end end
    function f(list) local s = 0 for v in each(list) do s += v end return s end
    function main() printh(f({1,2})) return 0 end
    '''
    function, plan, _ = held(source, "f")
    calls = [op for block in function.blocks for op in block.operations
             if isinstance(op, ir.Call) and op.source.expression in plan.loop_steps]
    assert calls
