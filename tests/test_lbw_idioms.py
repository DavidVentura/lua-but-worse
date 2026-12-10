from conftest import emitted_function
from lbw import ir
from lbw.function_index import FunctionIndex
from lbw.flow_facts import operation_key
from lbw.idioms import idioms
from lbw.lattice import Body


def found(source, name, test_hooks=True):
    emitter = emitted_function(source, name, test_hooks=test_hooks, body=Body.GENERIC)
    function = emitter.function
    defined = FunctionIndex(function).definitions
    walks = {op.state for block in function.blocks for op in block.operations if isinstance(op, ir.IteratorNext)}
    return function, defined, idioms(function, emitter.flow, emitter.info, defined, walks, emitter.cart.unread_globals)


def operations(function, kind):
    return [op for block in function.blocks for op in block.operations if isinstance(op, kind)]


def test_a_string_built_a_piece_at_a_time_appends_each_piece_and_a_chr_its_byte():
    source = '''
    function word(n) local s="" for i=1,n do s=s..i..chr(64+i) end return s end
    function main() printh(word(flr(rnd(5)))) return 0 end
    '''
    function, defined, found_idioms = found(source, "word")
    (parts,) = found_idioms.appends.values()
    assert len(parts) == 2
    assert len(found_idioms.chr_bytes) == 1
    chr_call, = [op for op in operations(function, ir.Call) if op.target == ir.Builtin("chr")]
    joins = [op for op in operations(function, ir.Compute) if op.operator == ir.Operator.CONCATENATE]
    assert operation_key(chr_call) in found_idioms.folded
    assert all(operation_key(join) in found_idioms.folded for join in joins)


def test_a_join_read_again_after_its_store_is_not_appended():
    source = '''
    function word(n) local s="" for i=1,n do local j=s..i s=j printh(j) end return s end
    function main() printh(word(flr(rnd(5)))) return 0 end
    '''
    assert not found(source, "word")[2].appends


def test_tonum_of_a_join_reads_the_parts():
    source = '''
    function joined(a,b) return tonum(a..b) end
    function main() printh(joined(flr(rnd(5)),"2")) printh(joined(flr(rnd(5)),rnd(9))) return 0 end
    '''
    function, _, found_idioms = found(source, "joined")
    call, = [op for op in operations(function, ir.Call) if op.target == ir.Builtin("tonum")]
    assert len(found_idioms.joined_numbers[operation_key(call)]) == 2


def test_a_constructors_stores_end_where_its_last_value_is_stored():
    source = '''
    function make(a,b) return {x=a,y=b,z=a+b} end
    function main() local p=make(flr(rnd(5)),rnd(9)) printh(p.x..p.y..p.z) return 0 end
    '''
    function, _, found_idioms = found(source, "make")
    stores = operations(function, ir.StoreIndex)
    assert {found_idioms.constructors[operation_key(store)].slot for store in stores} == {0, 1, 2}
    last, = [store for store in stores if store.slot == 2]
    end = found_idioms.constructor_ends[last.owner]
    assert function.blocks[[b.index for b in function.blocks].index(end.block)].operations[end.at] is last


def test_a_run_of_tables_from_data_is_built_by_its_first():
    source = '''
    function grid(n)
      local rows = {}
      for y = 1, n do
        local row = {}
        for x = 1, n do add(row, {x = x, y = y}) end
        add(rows, row)
      end
      return rows
    end
    cells = grid(3)
    function main() printh(#cells) return 0 end
    '''
    function, _, found_idioms = found(source, None)
    (run,) = found_idioms.data_runs.values()
    assert len(run.tables) > 1
    assert all(operation_key(table) in found_idioms.folded for table in run.tables[1:])
    assert operation_key(run.tables[0]) not in found_idioms.folded


def test_a_global_function_only_called_directly_is_not_defined():
    source = '''
    function twice(x) return x*2 end
    function _update() printh(twice(flr(rnd(5)))) end
    '''
    function, _, found_idioms = found(source, None, test_hooks=False)
    stores = [op for op in operations(function, ir.Store) if op.binding.name == "twice"]
    assert len(stores) == 1 and operation_key(stores[0]) in found_idioms.folded
