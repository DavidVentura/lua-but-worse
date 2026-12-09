from conftest import emitted_function
from lbw import ir
from lbw.flow_facts import operation_key
from lbw.lattice import Body
from lbw.resumable import resumable_tail_calls

MODES = '''
function a(n) yield() if n > 0 then return b(n - 1) end end
function b(n) yield() local r = a(n) printh(r) end
function main()
    local co = cocreate(function() a(rnd(5)) end)
    while costatus(co) != "dead" do coresume(co) end
    return 0
end
'''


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
