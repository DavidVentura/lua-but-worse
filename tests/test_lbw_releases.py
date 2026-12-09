from conftest import emitted_function
from lbw import ir
from lbw.lattice import Body


def results_of(emitter, kind):
    return [op for block in emitter.function.blocks for op in block.operations if isinstance(op, kind)]


def test_a_value_read_where_it_is_held_names_the_slot_holding_its_reference():
    source = '''
    function f(a)
        local t = {a}
        local u = t
        g = u
        return #u
    end
    function main() printh(f(flr(rnd(3)))) return 0 end
    '''
    emitter = emitted_function(source, "f", body=Body.GENERIC)
    built, = [op.result for op in results_of(emitter, ir.Allocate)]
    assert emitter.holders[built] == built
    loads = [op.result for op in results_of(emitter, ir.Load) if op.result in emitter.holders]
    assert all(emitter.holders[value] != value for value in loads)
