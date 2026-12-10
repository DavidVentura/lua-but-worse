from conftest import emitted_function
from lbw import ir
from lbw.function_index import FunctionIndex
from lbw.idioms import idioms
from lbw.lattice import Body
from lbw.uses import result_bundles, value_uses


def analysed(source, name):
    emitter = emitted_function(source, name, body=Body.GENERIC)
    function = emitter.function
    defined = FunctionIndex(function).definitions
    walks = {op.state for block in function.blocks for op in block.operations if isinstance(op, ir.IteratorNext)}
    found = idioms(function, emitter.flow, emitter.info, defined, walks, emitter.cart.unread_globals)
    used = value_uses(function, found, walks)
    return function, used, result_bundles(function, used)


def operations(function, kind):
    return [op for block in function.blocks for op in block.operations if isinstance(op, kind)]


def test_only_the_results_something_reads_are_picked():
    source = '''
    function two() return rnd(1), rnd(2) end
    function first() local a,b=two() return a end
    function main() printh(first()) return 0 end
    '''
    function, used, bundles = analysed(source, "first")
    call, = [op for op in operations(function, ir.Call) if isinstance(op.target, ir.Direct)]
    assert bundles[call.result].picks == 1
    assert dict(bundles[call.result].pick_counts) == {0: 1}
    assert all(pick.result not in used for pick in operations(function, ir.Pick)
               if pick.bundle == call.result and pick.index == 1)


def test_results_passed_on_whole_are_consumed_by_the_call_after_its_fixed_arguments():
    source = '''
    function two() return rnd(1), rnd(2) end
    function pass() return max(1, two()) end
    function main() printh(pass()) return 0 end
    '''
    function, _, bundles = analysed(source, "pass")
    call, = [op for op in operations(function, ir.Call) if isinstance(op.target, ir.Direct)]
    bundle = bundles[call.result]
    assert isinstance(bundle.consumer, ir.Call) and bundle.consumer.arguments.tail == call.result
    assert bundle.fixed == 1 and bundle.picks == 0


def test_every_use_is_also_a_storage_use_of_what_its_alias_or_pick_reads():
    source = '''
    function two() return {rnd(1)}, rnd(2) end
    function first() local a=two() return a[1] end
    function main() printh(first()) return 0 end
    '''
    function, used, _ = analysed(source, "first")
    call, = [op for op in operations(function, ir.Call) if isinstance(op.target, ir.Direct)]
    picks = [op for op in operations(function, ir.Pick) if op.bundle == call.result and op.result in used]
    assert picks
    for pick in picks:
        assert set(used.at[pick.result]) <= used.storage[call.result]


def test_a_constructors_table_is_used_at_its_last_store():
    source = '''
    function make(a,b) return {x=a,y=b} end
    function main() local p=make(rnd(1),rnd(2)) printh(p.x..p.y) return 0 end
    '''
    function, used, _ = analysed(source, "make")
    last, = [op for op in operations(function, ir.StoreIndex) if op.slot == 1]
    block, = [b for b in function.blocks if last in b.operations]
    assert (block.index, block.operations.index(last)) in used.at[last.owner]
    for value in used.at:
        for where in used.at[value]:
            assert value in used.by_position[where.block][where.at]
