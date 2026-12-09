from conftest import emitted_function
from lbw import ir
from lbw.definitions import Position
from lbw.lattice import Body
from lbw.resolve import GlobalRef
from lbw.writes import StoreForm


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


def positions_of(emitter, kind):
    return [(Position(block.index, i), op) for block in emitter.function.blocks
            for i, op in enumerate(block.operations) if isinstance(op, kind)]


def test_a_store_that_is_the_last_use_of_a_table_takes_its_reference():
    source = '''
    function f(a)
        local t = {a, a}
        g = t
    end
    function main() f(flr(rnd(3))) return 0 end
    '''
    emitter = emitted_function(source, "f", body=Body.GENERIC)
    (position, store), = [(position, op) for position, op in positions_of(emitter, ir.Store)
                          if isinstance(op.binding, GlobalRef)]
    assert emitter.releases.stores[position] == StoreForm.GLOBAL
    assert emitter.releases.taken(position) == {store.value: emitter.holders[store.value]}
    # what it took over has nothing left to release
    assert emitter.holders[store.value] not in emitter.releases.released.get(position, ())


def test_a_value_read_after_a_write_lends_it_its_reference():
    source = '''
    function f(a)
        local t = {a, a}
        g = t
        return #t
    end
    function main() printh(f(flr(rnd(3)))) return 0 end
    '''
    emitter = emitted_function(source, "f", body=Body.GENERIC)
    (position, store), = [(position, op) for position, op in positions_of(emitter, ir.Store)
                          if isinstance(op.binding, GlobalRef)]
    assert emitter.releases.taken(position) == {store.value: None}


def test_a_constructor_given_one_reference_twice_takes_it_for_neither():
    source = '''
    function f(a)
        local t = {a, a}
        local u = {t, t}
        return u
    end
    function main() printh(#f(flr(rnd(3)))) return 0 end
    '''
    emitter = emitted_function(source, "f", body=Body.GENERIC)
    tables = [op.result for _, op in positions_of(emitter, ir.Allocate)]
    end = emitter.idioms.constructor_ends[tables[1]]
    # each read of the local is a value of its own, both held in the local's slot
    taken = emitter.releases.taken(end)
    assert len(taken) == 2 and set(taken.values()) == {None}
    assert len({emitter.holders[value] for value in taken}) == 1


def test_what_dies_on_an_edge_is_released_there_after_the_phis_take_their_values():
    source = '''
    function f(a)
        local t
        if a > 1 then t = {a} else t = {a, a} end
        return #t
    end
    function main() printh(f(flr(rnd(3)))) return 0 end
    '''
    emitter = emitted_function(source, "f", body=Body.GENERIC)
    built = {op.result for _, op in positions_of(emitter, ir.Allocate)}
    phis = {op.result for _, op in positions_of(emitter, ir.Phi)}
    moved = [edge for edge in emitter.releases.edges.values() if edge.moves]
    for edge in moved:
        assert edge.moves.keys() <= phis
        assert set(edge.moves.values()) <= built
        assert not set(edge.moves.values()) & set(edge.released)
