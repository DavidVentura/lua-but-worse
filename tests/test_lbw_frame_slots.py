from conftest import emitted_function
from lbw import ir
from lbw.lattice import Body


def joins(emitter):
    return [op.result for block in emitter.function.blocks for op in block.operations
            if isinstance(op, ir.Compute) and op.operator.value == ".."]


def test_a_slot_is_handed_out_again_once_what_held_it_is_released_in_its_block():
    source = '''
    function f(t)
        printh(t.a .. "x")
        printh(t.b .. "y")
        return 0
    end
    function main() printh(f({a = chr(65 + flr(rnd(3))), b = chr(66 + flr(rnd(3)))})) return 0 end
    '''
    emitter = emitted_function(source, "f", body=Body.GENERIC)
    slots = emitter.slots
    first, second = joins(emitter)
    assert slots.values[first] == slots.values[second] == 0
    assert first in slots.reused and second in slots.reused
    assert slots.count == 1


def test_a_local_held_in_a_slot_keeps_it_for_the_whole_call():
    source = '''
    function f(t)
        local s = t.a
        for i = 1, 3 do
            if i == 2 then s = sub(s, 2) end
            printh(sub(t.b, i))
        end
        return s
    end
    function main() printh(f({a = chr(65 + flr(rnd(3))), b = chr(66)})) return 0 end
    '''
    emitter = emitted_function(source, "f", body=Body.GENERIC)
    slots = emitter.slots
    local, = slots.bindings.values()
    held = {slot for items in slots.items.values() for slot in items if slot is not None} | set(slots.values.values())
    assert local not in held
