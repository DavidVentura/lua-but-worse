import re
import pytest

from lbw import ir
from lbw.codegen import CartGen
from lbw.compile import builtins_from, compile_source
from lbw.lattice import NUM
from lbw.parser import parse
from lbw.resolve import resolve
from lbw.table_writes import ANY_KEY, NUMBER_KEYS, KeyClass, overlaps
from conftest import EVALUATOR

# an all() step that lends each element, generic or for an array of one kind
BORROWED_STEP = re.compile(r"rt_all_next_borrowed(_boxed|_number|_handle|_truth)?\(")


@pytest.mark.parametrize('left,right,expected', [
    (frozenset(), ANY_KEY, False),
    (NUMBER_KEYS, frozenset({1 << 16}), True),
    (NUMBER_KEYS, frozenset({b'x'}), False),
    (frozenset({KeyClass.STRINGS}), frozenset({b'x'}), True),
    (frozenset({KeyClass.STRINGS}), NUMBER_KEYS, False),
    (frozenset({b'x'}), frozenset({b'y'}), False),
    (ANY_KEY, NUMBER_KEYS, True),
])
def test_mutation_key_overlap_is_symmetric(left, right, expected):
    assert overlaps(left, right) == expected
    assert overlaps(right, left) == expected


def test_resolved_indirect_calls_share_effects_and_preserve_narrowing(tmp_path, run_cart):
    source = '''
    function read(t) return t.x end
    function probe(t, f, s)
        shared=s
        local n=f(t)
        return shared+n
    end
    function _draw() shared="later" end
    function main() printh(probe({x=2},read,flr(rnd(1))+1)) return 0 end
    '''
    tree = parse(source)
    cart = CartGen(tree, resolve(tree), builtins_from(EVALUATOR, []), [], 'mutation.lua', True)
    probe = cart.known_globals['probe']
    function = cart.lowered_functions[probe.index]
    effects = cart.type_summaries.functions[probe.index].effect
    assert not effects.unknown
    analysis = cart.analyses.body(function.index)
    assert analysis.type_of(probe.node.body.stmts[-1].values[0].left, cart.res) == NUM
    call = next(op for block in function.blocks for op in block.operations if isinstance(op, ir.Call))
    written = cart.operation_effects[probe.index][call.result].writes
    assert not written.anything
    assert not written.sites()
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['3']


def test_resolved_read_only_callback_allows_borrowed_iteration(tmp_path, run_cart):
    source = '''
    function read(t) return t.n end
    function visit(list, fn)
        for t in all(list) do printh(fn(t)) end
    end
    function main() visit({{n=1},{n=2}}, read) return 0 end
    '''
    assert BORROWED_STEP.search(compile_source(EVALUATOR, source, test_hooks=True))
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['1', '2']


def test_string_writes_on_the_walked_table_preserve_element_borrows(tmp_path, run_cart):
    source = '''
    function main()
        local list={{n=1},{n=2}}
        for t in all(list) do
            list["last"..t.n]=t
            printh(t.n)
        end
        return 0
    end
    '''
    assert BORROWED_STEP.search(compile_source(EVALUATOR, source, test_hooks=True))
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['1', '2']
