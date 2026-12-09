from conftest import emitted_function
from lbw import ir
from lbw.callplan import EntryRoute, NumericRoute
from lbw.lattice import NUM, Body, only
from lbw.representation import Repr


def results_of(emitter, kind):
    return [op for block in emitter.function.blocks for op in block.operations if isinstance(op, kind)]


def test_values_are_held_as_numbers_booleans_or_values_as_they_are_defined():
    source = '''
    function f(t, n)
        local p = {x = 1, y = n + 1}
        local d = p.y * 2
        if d > n then t.last = p end
        return d, p
    end
    function main() local t = {} printh(f(t, flr(rnd(3)))) printh(t.last) return 0 end
    '''
    emitter = emitted_function(source, "f", body=Body.GENERIC)
    reprs = emitter.reprs
    computes = {op.operator.value: op.result for op in results_of(emitter, ir.Compute)}
    assert reprs.values[computes["+"]].repr == Repr.NUMBER
    assert reprs.values[computes["*"]].repr == Repr.NUMBER
    assert reprs.values[computes[">"]].repr == Repr.BOOLEAN
    built, = [op.result for op in results_of(emitter, ir.Allocate)]
    assert reprs.values[built].owned and reprs.values[built].repr == Repr.VALUE
    assert computes["*"] in reprs.numbers


def test_a_call_routes_through_numeric_code_or_a_native_entry_by_how_its_arguments_are_held():
    source = '''
    function f(s, n)
        local a = flr(n * 2)
        printh(sub(s, 1, a))
        return a
    end
    function main() printh(f(chr(65 + flr(rnd(3))), rnd(4))) return 0 end
    '''
    emitter = emitted_function(source, "f", body=Body.GENERIC)
    routes = {op.target.name: emitter.reprs.routes.get(op.result) for op in results_of(emitter, ir.Call)
              if isinstance(op.target, ir.Builtin)}
    assert routes["flr"] == NumericRoute("fix32_flr", True)
    assert isinstance(routes["sub"], EntryRoute)
    flr, = [op for op in results_of(emitter, ir.Call) if isinstance(op.target, ir.Builtin) and op.target.name == "flr"]
    assert [item.repr for item in emitter.reprs.items[flr.result]] == [Repr.NUMBER]



def test_a_value_is_numeric_where_it_is_emitted_as_a_number_or_found_only_numbers():
    source = '''
    function f(t)
        local n = t.x + 1
        return n, t
    end
    function main() printh(f({x = flr(rnd(3))})) return 0 end
    '''
    emitter = emitted_function(source, "f", body=Body.GENERIC)
    reprs, facts = emitter.reprs, emitter.flow
    assert reprs.numbers <= reprs.numeric
    for value in reprs.values:
        assert reprs.is_numeric(value) == (value in reprs.numbers or only(facts.get(value), NUM))
    assert any(value in reprs.numeric for value in reprs.values)


def test_varargs_are_expanded_by_a_consumer_that_takes_them_as_an_array():
    source = '''
    function f(...)
        printh(...)
        local t = {...}
        return t, ...
    end
    function g(...)
        local t = {...}
        return t
    end
    function main() printh(f(1, 2)) printh(f(flr(rnd(2)))) printh(g(1, flr(rnd(2)))[2]) return 0 end
    '''
    emitter = emitted_function(source, "f", body=Body.GENERIC)
    varargs = [op.result for op in results_of(emitter, ir.Variadic)]
    assert len(varargs) == 3
    assert emitter.reprs.expanded_varargs == frozenset(varargs)
    assert all(emitter.reprs.is_expanded(value) for value in varargs)
    # as many as the flow found, which a constructor's list stores one by one
    known = emitted_function(source, "g")
    assert not known.reprs.expanded_varargs
