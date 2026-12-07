import pytest

from lbw import ir
from lbw.codegen import CartGen
from lbw.compile import builtins_from
from lbw.invocation import Invocations
from lbw.lattice import ANY_SHAPE, NIL, NUM, TAB
from lbw.parser import parse
from lbw.resolve import resolve
from conftest import EVALUATOR


def cart_for(source):
    tree = parse(source)
    return CartGen(tree, resolve(tree), builtins_from(EVALUATOR, []), [], 'invocation.lua', True)


@pytest.mark.parametrize('operation', [
    'local ignored=t+1',
    'local ignored=t.x',
    't.x=1',
    'for k,v in pairs(t) do break end',
])
def test_startup_keeps_later_global_maybe_uninitialized(operation):
    source = '''
    function _init()
        local callback=function() printh(later) return 0 end
        local t=setmetatable({}, {__add=callback, __index=callback, __newindex=callback, __pairs=callback})
        ''' + operation + '''
        later=1
    end
    '''
    assert cart_for(source).type_summaries.globals['later'] == NIL | NUM


@pytest.mark.parametrize('expression', ['#t', 't == t', 't ~= t'])
def test_noninvoking_operators_keep_table_storage_local(expression, tmp_path, run_cart):
    source = f'function main() local t={{x=1}} printh({expression}) return 0 end'
    cart = cart_for(source)
    main = next(info for info in cart.function_infos.values() if info.node is not None and info.node.name == 'main')
    assert cart.storage.function_id(main.index).local
    assert not cart.type_summaries.functions[main.index].effect.callbacks
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr


def test_unrelated_operator_metamethod_does_not_retain_plain_operands(tmp_path, run_cart):
    source = '''
    setmetatable({}, {__len=function(t) saved=t return 7 end})
    function main() local t={x=1} printh(#t) return 0 end
    '''
    cart = cart_for(source)
    main = next(info for info in cart.function_infos.values() if info.node is not None and info.node.name == 'main')
    assert cart.storage.function_id(main.index).local
    assert not cart.type_summaries.functions[main.index].effect.callbacks
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['0']


def test_operator_callback_retains_its_operand(tmp_path, run_cart):
    source = '''
    function main()
        local t=setmetatable({x=3}, {__len=function(t) saved=t return 7 end})
        printh(#t)
        printh(saved.x)
        return 0
    end
    '''
    cart = cart_for(source)
    main = next(info for info in cart.function_infos.values() if info.node is not None and info.node.name == 'main')
    effect = cart.type_summaries.functions[main.index].effect
    assert {binding.name for binding in effect.global_writes} == {"saved"} and not effect.preserves_values
    function = cart.allocations[main.index].normal
    assert all(op.storage == ir.HEAP_STORAGE for b in function.blocks for op in b.operations
               if isinstance(op, ir.Allocate))
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['7', '3']


def test_callable_table_operator_handler_returns_table(tmp_path, run_cart):
    source = '''
    function main()
        local inner=setmetatable({}, {__call=function(_, _, t) saved=t return {value=9} end})
        local handler=setmetatable({}, {__call=inner})
        local t=setmetatable({x=3}, {__len=handler})
        local result=#t
        printh(result.value)
        printh(saved.x)
        return 0
    end
    '''
    cart = cart_for(source)
    main = next(info for info in cart.function_infos.values() if info.node is not None and info.node.name == 'main')
    # a callable table as the handler is called through its own __call, which the operator's effects don't follow
    assert cart.type_summaries.functions[main.index].effect.invalidates_all_bindings
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['9', '3']


def test_recursive_callable_table_analysis_terminates():
    cart_for('''
    function main()
        local handler={}
        setmetatable(handler, {__call=handler})
        local t=setmetatable({}, {__len=handler})
        return #t
    end
    ''')


def test_computed_metatable_key_invokes_handler(tmp_path, run_cart):
    source = '''
    function main()
        local mt={}
        local key=sub("__length", 1, 5)
        mt[key]=function(t) saved=t return 7 end
        local t=setmetatable({x=3}, mt)
        printh(#t)
        printh(saved.x)
        return 0
    end
    '''
    cart = cart_for(source)
    main = next(info for info in cart.function_infos.values() if info.node is not None and info.node.name == 'main')
    assert cart.type_summaries.may_define('__len')
    invocations = Invocations(cart.type_summaries, lambda _: TAB, lambda _: ANY_SHAPE, {}, {})
    assert invocations.handles(ir.Value(0), ('__len',))
    effect = cart.type_summaries.functions[main.index].effect
    assert {binding.name for binding in effect.global_writes} == {"saved"} and not effect.preserves_values
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['7', '3']


def test_concat_intermediate_invokes_its_metamethod(tmp_path, run_cart):
    source = '''
    function main()
        local intermediate=setmetatable({}, {__concat=function(t, v) saved=11 return "ok" end})
        local first=setmetatable({}, {__concat=function(t, v) return intermediate end})
        local a,b="a","b"
        printh(first..a..b)
        printh(saved)
        return 0
    end
    '''
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['ok', '11']


def test_concat_handler_receives_each_right_operand(tmp_path, run_cart):
    source = '''
    function main()
        local intermediate=setmetatable({}, {__concat=function(left, right) return right end})
        local first=setmetatable({}, {__concat=function(left, right) return right end})
        local last=42
        local result=first..intermediate..last
        printh(result+1)
        return 0
    end
    '''
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['43']
