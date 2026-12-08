import pytest

from lbw.cartfold import Folding
from lbw import ir
from lbw.allocation import FrameBudget, plan_allocations
from lbw.codegen import CartGen
from lbw.compile import builtins_from
from lbw.evaluate import LuaSizes
from lbw.parser import parse
from lbw.resolve import resolve
from lbw.storage import FunctionStorage
from conftest import EVALUATOR



def planned_function(fields, budget=FrameBudget(), returned=frozenset(), disabled=False):
    operations = tuple(ir.Allocate(ir.Value(i + 1), ir.Source(100 + i, ()), n, sizes=LuaSizes(0, 0)) for i, n in enumerate(fields))
    function = ir.Function(1, (), False, (ir.Block(0, operations, ir.Return(ir.Arguments(()))),), {}, False)
    summary = FunctionStorage(local={op.source.expression: op.fields for op in operations
                                     if op.source.expression not in returned},
                              arena={}, returned=returned, result_fields=max(fields) if returned else 0, disabled=disabled)
    entries = frozenset({1}) if returned else frozenset()
    return function, plan_allocations({1: function}, {1: summary}, entries, {1: {}}, budget)[1]


def targets(function):
    return [op.storage if isinstance(op, ir.Allocate) else op.result_storage
            for block in function.blocks + function.unreachable for op in block.operations
            if isinstance(op, (ir.Allocate, ir.Call))]


def cart(source):
    tree = parse(source)
    res = resolve(tree)
    # these look at calls of the cart's own functions, which on constants would be worked out at compile time instead
    return CartGen(tree, res, builtins_from(EVALUATOR, []), [], 'allocation.lua', True, folding=Folding.BUILTINS)


def test_planning_assigns_buffers_before_emission_without_changing_logical_ir():
    original, plan = planned_function([2, 2, 2], FrameBudget(limit=112))
    assert targets(original) == [ir.HEAP_STORAGE] * 3
    assert targets(plan.normal) == [ir.FrameStorage(0, 2), ir.FrameStorage(1, 2), ir.HEAP_STORAGE]
    assert plan.normal.frame_storage == (ir.FrameStorage(0, 2), ir.FrameStorage(1, 2))
    assert plan.caller is None


def test_frame_budget_can_fit_a_later_smaller_allocation():
    _, plan = planned_function([10, 2], FrameBudget(limit=56))
    assert targets(plan.normal) == [ir.HEAP_STORAGE, ir.FrameStorage(0, 2)]


def test_normal_and_caller_variants_have_independent_placement():
    _, plan = planned_function([2, 2], FrameBudget(limit=56), frozenset({101}))
    assert targets(plan.normal) == [ir.FrameStorage(0, 2), ir.HEAP_STORAGE]
    assert plan.caller is not None
    assert plan.caller.result_storage == ir.CallerStorage(2)
    assert targets(plan.caller) == [ir.FrameStorage(0, 2), ir.CallerStorage(2)]
    assert plan.normal.frame_storage == plan.caller.frame_storage


def test_disabled_escape_analysis_cannot_assign_frame_storage():
    _, plan = planned_function([2], disabled=True)
    assert targets(plan.normal) == [ir.HEAP_STORAGE]
    assert not plan.normal.frame_storage


def test_unproven_allocations_remain_on_heap():
    compiler = cart('function f() local p={x=1} saved=p end function main() f() end')
    info = compiler.known_globals['f']
    assert targets(compiler.allocations[info.index].normal) == [ir.HEAP_STORAGE]


def test_caller_storage_is_explicit_through_multiple_helpers():
    compiler = cart('''
    function make(n) return {x=n} end
    function middle(n) return make(n) end
    function outer(n) return middle(n) end
    function main() local p=outer(7) printh(p.x) return 0 end
    ''')
    for name in ('make', 'middle', 'outer'):
        plan = compiler.allocations[compiler.known_globals[name].index]
        assert targets(plan.normal) == [ir.HEAP_STORAGE]
        assert plan.caller is not None
        assert targets(plan.caller) == [ir.CallerStorage(1)]
        assert not plan.caller.frame_storage
    main = compiler.allocations[next(info for info in compiler.res.functions.values() if info.node.name == 'main').index].normal
    assert targets(main)[0] == ir.FrameStorage(0, 1)


def test_callee_stored_table_does_not_use_the_return_storage():
    compiler = cart('''
    function make(box) box.item={x=1} return {y=2} end
    function main() local box={} local p=make(box) printh(p.y+box.item.x) end
    ''')
    plan = compiler.allocations[compiler.known_globals['make'].index]
    assert plan.caller is not None
    assert targets(plan.caller) == [ir.HEAP_STORAGE, ir.CallerStorage(1)]


@pytest.mark.parametrize('body', [
    'local p={x=1} yield(p.x)',
    'local p={x=1} ::again:: printh(p.x) goto again',
])
def test_suspended_and_goto_functions_use_heap_targets(body):
    compiler = cart('function f() ' + body + ' end function main() f() end')
    function = compiler.allocations[compiler.known_globals['f'].index].normal
    assert all(isinstance(target, ir.HeapStorage) for target in targets(function))
    assert not function.frame_storage


def test_generic_result_calls_have_no_storage_argument():
    compiler = cart('''
    function make() return {x=1},{y=2} end
    function main() local a,b=make() printh(a.x+b.y) end
    ''')
    function = compiler.allocations[next(info for info in compiler.res.functions.values() if info.node.name == 'main').index].normal
    assert all(isinstance(target, ir.HeapStorage) for target in targets(function))
    assert not function.frame_storage


def test_frame_targets_are_per_call_site():
    compiler = cart('''
    function make(n) return {x=n} end
    function main() local a=make(1) local b=make(2) printh(a.x+b.x) end
    ''')
    function = compiler.allocations[next(info for info in compiler.res.functions.values() if info.node.name == 'main').index].normal
    assert targets(function)[:2] == [ir.FrameStorage(0, 1), ir.FrameStorage(1, 1)]
    assert function.frame_storage == (ir.FrameStorage(0, 1), ir.FrameStorage(1, 1))


def test_c_generation_only_renders_the_completed_allocation_plan(monkeypatch):
    compiler = cart('''
    function make(n) return {x=n} end
    function main() local p=make(7) printh(p.x) end
    ''')
    def unexpected_analysis(_):
        pytest.fail('C generation consulted escape analysis')
    monkeypatch.setattr(compiler.storage, 'function_id', unexpected_analysis)
    generated = compiler.generate('cart_exports')
    assert '_make_value(rt_table_storage* table_storage' in generated and '_make_local' not in generated


def test_zero_frame_budget_is_a_planner_decision():
    compiler = cart('function main() local p={x=1} printh(p.x) end')
    compiler.allocations = plan_allocations(compiler.lowered_functions, compiler.storage.summaries,
                                           frozenset(fid for fid, entry in compiler.native_functions.items() if entry.storage),
                                           compiler.direct_calls, FrameBudget(limit=0))
    main = next(info for info in compiler.res.functions.values() if info.node is not None and info.node.name == 'main')
    assert set(targets(compiler.allocations[main.index].normal)) == {ir.HEAP_STORAGE}


def test_positional_constructors_take_frame_and_caller_storage():
    compiler = cart('''
    function plus(a,b) return {a[1]+b[1],a[2]+b[2]} end
    function main() local c=plus({1,2},{3,4}) printh(c[1]+c[2]) end
    ''')
    function = compiler.allocations[next(info for info in compiler.res.functions.values() if info.node.name == 'main').index].normal
    assert targets(function)[:3] == [ir.FrameStorage(0, 2), ir.FrameStorage(1, 2), ir.FrameStorage(2, 2)]


def test_a_constructor_expanding_its_last_call_keeps_no_element_slots():
    compiler = cart('''
    function two() return 1,2 end
    function main() local c={0,two()} printh(#c) end
    ''')
    function = compiler.allocations[next(info for info in compiler.res.functions.values() if info.node.name == 'main').index].normal
    assert targets(function)[0] == ir.HEAP_STORAGE


@pytest.mark.parametrize('read', ['unpack(p)', 'next(p)', 'rawget(p,1)'])
def test_a_table_only_read_raw_by_a_builtin_stays_in_the_frame(read):
    compiler = cart(f'''
    function first(p) local x={read} return x end
    function main() printh(first({{1,2}})) end
    ''')
    function = compiler.allocations[next(info for info in compiler.res.functions.values() if info.node.name == 'main').index].normal
    assert targets(function)[0] == ir.FrameStorage(0, 2)
