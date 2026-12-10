import pytest

from conftest import emitted_function
from lbw import ir
from lbw.borrows import FieldSource, Validity


def field_reads(emitter):
    return [op.result for block in emitter.function.blocks for op in block.operations
            if isinstance(op, ir.LoadIndex) and op.result in emitter.uses]


def test_a_field_read_nothing_disturbs_stays_borrowed_from_its_table():
    source = '''
    function f(t) return t.x + 1 end
    function main() return f({x=rnd(1)}) end
    '''
    emitter = emitted_function(source, "f")
    read, = field_reads(emitter)
    held = emitter.borrows.of(read)
    assert held.validity == Validity.MUTABLE and isinstance(held.source, FieldSource)
    assert read not in emitter.borrows.snapshots


def test_a_field_read_kept_across_a_call_that_writes_it_takes_its_own_reference():
    source = '''
    function g(t) t.x = {} return 1 end
    function h(a, b) return a end
    function f(t) return h(t.x, g(t)) end
    function main() local t = {x={}} return f(t) end
    '''
    emitter = emitted_function(source, "f")
    read, = field_reads(emitter)
    assert read in emitter.borrows.snapshots
    assert emitter.borrows.of(read).validity == Validity.ALWAYS


def test_a_string_constant_is_pinned():
    source = '''
    function f(s) return s .. "x" end
    function main() return f(sub("ab", flr(rnd(2)))) end
    '''
    emitter = emitted_function(source, "f")
    constants = [op.result for block in emitter.function.blocks for op in block.operations
                 if isinstance(op, ir.Constant) and isinstance(op.value, bytes)]
    assert constants and all(emitter.borrows.of(value).pinned for value in constants)


@pytest.mark.parametrize('written,snapshot', [("q", False), ("p", True)])
def test_a_field_read_used_in_a_later_block_is_borrowed_unless_something_on_the_way_writes_it(written, snapshot):
    source = f'''
    function g(t) t.{written} = {{}} return 1 end
    function h(a, b) return a end
    function f(t, c) return h(t.p, c and g(t) or 0) end
    function main() local t = {{p={{}}, q={{}}}} return f(t, rnd(1) > 0.5) end
    '''
    emitter = emitted_function(source, "f")
    read, = field_reads(emitter)
    blocks = {block for block, _ in emitter.uses.storage[read]}
    assert emitter.definitions[read].position.block not in blocks
    assert (read in emitter.borrows.snapshots) == snapshot


def test_a_forwarded_read_of_a_table_field_stays_borrowed_across_blocks():
    source = '''
    function f(t)
        if t.p then return t.p[1] end
        return 0
    end
    function main() return f({p={rnd(1)}}) + f({}) end
    '''
    emitter = emitted_function(source, "f")
    crossing = [read for read in field_reads(emitter)
                if {block for block, _ in emitter.uses.storage[read]} - {emitter.definitions[read].position.block}]
    assert crossing and not any(read in emitter.borrows.snapshots for read in crossing)
