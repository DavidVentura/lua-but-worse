import pytest

from lbw import ir
from lbw.parser import parse
from lbw.parser import BINARY_PRECEDENCE, UNARY_OPS
from lbw.resolve import resolve
from conftest import NO_FOLDING


@pytest.mark.parametrize('source', [
    '''
    function make(box) box.item={x=1} return {y=2} end
    function f() local box={} saved=make(box) end
    function main() f() printh(saved.y) return 0 end
    ''',
    '''
    counts=setmetatable({},{__index=function(t,k) return 0 end})
    function f() local p={x=2} counts[p]+=1 end
    function main() f() for k in pairs(counts) do printh(k.x) end return 0 end
    ''',
    '''
    store={}
    function f() local p={x=2} rawset(store,p,true) end
    function main() f() for k in pairs(store) do printh(k.x) end return 0 end
    ''',
    '''
    seen=setmetatable({},{__index=function(t,k) saved=k return 0 end})
    function f() local p={x=2} local value=seen[p] end
    function main() f() printh(saved.x) return 0 end
    ''',
    '''
    function f()
        local seen=setmetatable({},{__index=function(t,k) saved=k return 0 end})
        local p={x=2}
        local value=seen[p]
    end
    function main() f() printh(saved.x) return 0 end
    ''',
    '''
    function iter(state,control) saved=state return nil end
    function f() local p={x=2} for v in iter,p do end end
    function main() f() printh(saved.x) return 0 end
    ''',
])
def test_lowered_retention_preserves_escaping_tables(source, tmp_path, run_cart):
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['2']


def test_indexed_compound_assignment_reuses_evaluated_owner_and_key():
    tree = parse('counts[key()] += value()')
    resolution = resolve(tree)
    program = ir.lower(resolution, [(resolution.main, tree)], {}, lambda name: False, NO_FOLDING)
    operations = [op for block in program[resolution.main.index].blocks for op in block.operations]
    read = next(op for op in operations if isinstance(op, ir.LoadIndex))
    write = next(op for op in operations if isinstance(op, ir.StoreIndex))
    assert (read.owner, read.key) == (write.owner, write.key)
    assert len([op for op in operations if isinstance(op, ir.Call)]) == 2


def test_rawset_and_assignment_lower_to_key_and_value_stores():
    tree = parse('rawset(t,k,v) t[k]=v')
    resolution = resolve(tree)
    program = ir.lower(resolution, [(resolution.main, tree)], {}, lambda name: name == 'rawset', NO_FOLDING)
    stores = [op for block in program[resolution.main.index].blocks for op in block.operations if isinstance(op, ir.StoreIndex)]
    assert [op.mode for op in stores] == [ir.IndexMode.RAW, ir.IndexMode.LUA]


def test_coroutine_frames_preserve_arrays_boxes_and_literal_identifiers(tmp_path, run_cart):
    run = run_cart('''
    function worker()
        local n=1
        local held={n}
        local function bump() n+=1 return n end
        for i=1,2 do
            yield("r n0 p0 L1_a",i,bump(),held[1])
        end
    end
    function main()
        local co=cocreate(worker)
        for i=1,2 do
            local ok,text,index,value,held=coresume(co)
            printh(text)
            printh(index)
            printh(value)
            printh(held)
        end
        return 0
    end
    ''', tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['r n0 p0 L1_a', '1', '2', '1', 'r n0 p0 L1_a', '2', '3', '1']


def test_coroutine_goto_uses_labels_separate_from_frame_locals(tmp_path, run_cart):
    run = run_cart('''
    function worker()
        local n=0
        ::again::
        n+=1
        yield(n)
        if n<2 then goto again end
    end
    function main()
        local co=cocreate(worker)
        local ok,value=coresume(co)
        printh(value)
        ok,value=coresume(co)
        printh(value)
        return 0
    end
    ''', tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['1', '2']


@pytest.mark.parametrize('operator', sorted(set.union(*(ops for ops, _ in BINARY_PRECEDENCE)) | {'^'}))
def test_ir_covers_every_binary_operator(operator):
    tree = parse('local value=1 ' + operator + ' 2')
    resolution = resolve(tree)
    functions = ir.lower(resolution, [(resolution.main, tree)], {}, lambda name: False, NO_FOLDING)
    assert functions[resolution.main.index].blocks


@pytest.mark.parametrize('operator', sorted(UNARY_OPS))
def test_ir_covers_every_unary_operator(operator):
    tree = parse('local value=' + operator + ' 1')
    resolution = resolve(tree)
    functions = ir.lower(resolution, [(resolution.main, tree)], {}, lambda name: False, NO_FOLDING)
    operations = [op for block in functions[resolution.main.index].blocks for op in block.operations]
    if operator in ('@', '%', '$'):
        assert len([op for op in operations if isinstance(op, ir.ReadMemory)]) == 1


def lowered_main(source: str, builtins=()) -> tuple[list, object, object]:
    tree = parse(source)
    resolution = resolve(tree)
    program = ir.lower(resolution, [(resolution.main, tree)], {}, lambda name: name in builtins, NO_FOLDING)
    return [op for block in program[resolution.main.index].blocks for op in block.operations], resolution, tree


def test_closure_names_the_function_it_creates():
    operations, resolution, tree = lowered_main('f = function(x) return x end')
    closure = next(op for op in operations if isinstance(op, ir.Closure))
    assert closure.function == resolution.function(tree.stmts[0].values[0]).index


def test_method_call_names_its_method_and_passes_the_receiver_first():
    operations, _, _ = lowered_main('obj:move(1, 2)')
    call = next(op for op in operations if isinstance(op, ir.Call))
    receiver = next(op for op in operations if isinstance(op, ir.Load))
    assert call.target == ir.Method(b'move')
    assert call.arguments.prefix[0] == receiver.result and len(call.arguments.prefix) == 3
    assert not any(isinstance(op, ir.LoadIndex) for op in operations)


def test_declarations_are_fresh_stores_and_assignments_are_not():
    operations, _, _ = lowered_main('local a = 1 a = 2 for i = 1, 2 do end')
    stores = [op for op in operations if isinstance(op, ir.Store)]
    assert [op.fresh for op in stores] == [True, False, True]


def test_each_statement_starts_with_its_line():
    operations, _, _ = lowered_main('local a = 1\n\nprint(a)')
    assert [op.number for op in operations if isinstance(op, ir.Line)] == [1, 3]


def test_layout_constructor_names_its_keys_and_others_their_sizes():
    operations, _, _ = lowered_main('local a = {x = 1, y = 2} local b = {1, 2, k = 3}')
    allocations = [op for op in operations if isinstance(op, ir.Allocate)]
    assert (allocations[0].keys, allocations[0].fields) == ((b'x', b'y'), 2)
    assert (allocations[1].keys, allocations[1].array, allocations[1].hash) == ((), 2, 1)


def test_concatenation_chains_are_one_operation_and_literal_chains_fold():
    operations, _, _ = lowered_main('local s = a .. "x" .. b local t = "p" .. "q"')
    concats = [op for op in operations if isinstance(op, ir.Compute) and op.operator == ir.Operator.CONCATENATE]
    assert len(concats) == 1 and len(concats[0].inputs) == 3
    assert b'pq' in [op.value for op in operations if isinstance(op, ir.Constant)]


def test_number_literal_operations_and_glyph_globals_fold():
    operations, _, _ = lowered_main('local a = -(2 * 3) local b = 1 < 2 local c = 1 ~= 2')
    assert not any(isinstance(op, ir.Compute) for op in operations)
    values = [op.value for op in operations if isinstance(op, ir.Constant)]
    assert -6 << 16 & 0xFFFFFFFF in [v & 0xFFFFFFFF for v in values if type(v) is int] and True in values
