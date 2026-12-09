from conftest import emitted_function
from lbw import ir
from lbw.callplan import Fixed, JoinedNumber, NativeFirst, OptionalValue
from lbw.lattice import Body


def planned(source, name):
    emitter = emitted_function(source, name, body=Body.GENERIC)
    return {(op.target.name if isinstance(op.target, (ir.Builtin, ir.Method)) else type(op.target).__name__):
            emitter.call_plans[op.result]
            for block in emitter.function.blocks for op in block.operations if isinstance(op, ir.Call)}


def test_each_call_is_planned_by_how_its_results_are_taken():
    source = '''
    function two() return rnd(1), {rnd(2)} end
    function f(s, t)
        local a, b = two()
        local n = tonum(s..t)
        printh(sub(s, 1, 2))
        return a, b, n, flr(a)
    end
    function main() printh(f(chr(65+flr(rnd(3))), "1")) return 0 end
    '''
    plans = planned(source, "f")
    assert plans["Direct"] == Fixed(2)
    assert plans["tonum"] == JoinedNumber(1, False)
    assert isinstance(plans["sub"], OptionalValue)
    assert plans["flr"] == NativeFirst(1, Fixed(1))
