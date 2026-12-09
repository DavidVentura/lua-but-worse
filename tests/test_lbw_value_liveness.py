from conftest import emitted_function
from lbw import ir
from lbw.lattice import Body
from lbw.value_liveness import liveness


def live(source, name):
    emitter = emitted_function(source, name, body=Body.GENERIC)
    return emitter.function, liveness(emitter.function, emitter.info, emitter.uses, emitter.locals, emitter.idioms)


def test_a_value_read_in_a_later_block_is_live_across_the_blocks_between():
    source = '''
    function f(n)
        local t = {n}
        if rnd(1) > 0.5 then printh("x") end
        return t
    end
    function main() printh(#f(rnd(1))) return 0 end
    '''
    function, found = live(source, "f")
    t, = [binding for binding in found.held.kinds if binding.var.name == "t"]
    assert t in found.live_out[function.blocks[0].index]
    assert t not in found.live_in[function.blocks[0].index]
    returning, = [block for block in function.blocks if isinstance(block.end, ir.Return)]
    assert t in found.live_in[returning.index] and t not in found.live_out[returning.index]


def test_a_phis_result_is_not_live_out_of_its_predecessors():
    source = '''
    function f(a)
        local x
        if a > 1 then x = a * 2 else x = a end
        return x + 1
    end
    function main() printh(f(rnd(3))) return 0 end
    '''
    function, found = live(source, "f")
    phis = {op.result: block.index for block in function.blocks for op in block.operations if isinstance(op, ir.Phi)}
    for result, at in phis.items():
        for block in function.blocks:
            if at in ir.successors(block.end):
                assert result not in found.live_out[block.index]


def test_what_a_borrowed_value_was_read_from_is_live_with_it():
    source = '''
    function f(t)
        local x = t.a
        printh("y")
        return x
    end
    function main() printh(f({a=rnd(1)})) return 0 end
    '''
    function, found = live(source, "f")
    read, = [op for block in function.blocks for op in block.operations if isinstance(op, ir.LoadIndex)]
    assert read.owner in found.with_sources({read.result})
