from conftest import emitted_function
from lbw import ir
from lbw.flow_facts import operation_key
from lbw.lattice import Body
from lbw.codegen import CartGen
from lbw.compile import builtins_from
from lbw.parser import parse
from lbw.resolve import resolve
from lbw.resumable import resumable_tail_calls
from conftest import EVALUATOR

MODES = '''
function a(n) yield() if n > 0 then return b(n - 1) end end
function b(n) yield() local r = a(n) printh(r) end
function main()
    local co = cocreate(function() a(rnd(5)) end)
    while costatus(co) != "dead" do coresume(co) end
    return 0
end
'''


def cart_for(source):
    tree = parse(source)
    return CartGen(tree, resolve(tree), builtins_from(EVALUATOR, []), [], 'resumable.lua', True)


def tails(name):
    emitter = emitted_function(MODES, name, body=Body.GENERIC)
    assert emitter.resumable
    found = resumable_tail_calls(emitter.function, emitter.uses, emitter.flow, emitter.cart.resumable)
    calls = [op for block in emitter.function.blocks for op in block.operations
             if isinstance(op, ir.Call) and isinstance(op.target, ir.Direct)]
    return [operation_key(call) in found for call in calls]


def test_a_call_whose_results_are_returned_leaves_the_frame_first():
    assert tails("a") == [True]


def test_a_call_whose_results_are_used_after_it_stays_a_call():
    assert tails("b") == [False]


def test_a_function_whose_calls_enter_no_context_that_yields_is_not_resumable(tmp_path, run_cart):
    # run calls what it is handed: in the coroutine that is wait, which yields, while plain hands it quiet, so
    # plain's call through a value never suspends though run's code can
    source = '''
    function run(fn) fn() end
    function wait() yield() end
    function quiet() printh("quiet") end
    function plain() local go=run if (rnd(1)<2) go(quiet) end
    function main()
        local co = cocreate(function() run(wait) end)
        coresume(co)
        plain()
        coresume(co)
        printh(costatus(co))
        return 0
    end
    '''
    cart = cart_for(source)
    names = {info.node.name: info.index for info in cart.function_infos.values()
             if info.node is not None and info.node.name is not None}
    assert names["run"] in cart.resumable and names["wait"] in cart.resumable
    assert names["plain"] not in cart.resumable
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ["quiet", "dead"]
