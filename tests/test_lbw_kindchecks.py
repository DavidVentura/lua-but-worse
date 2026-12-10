from conftest import emitted_function
from lbw import ir
from lbw.c import KindChecks
from lbw.lattice import ANY, NONE, Body
from lbw.representation import Repr

SOURCE = '''
function f(t, n)
    local p = {x = n, y = t}
    local s = tostr(n)
    if n > 1 then t.last = p end
    return s, p.x + 1
end
function main() local t = {} printh(f(t, flr(rnd(3)))) printh(t.last) return 0 end
'''


def test_a_build_that_trusts_kinds_tests_none():
    emitter = emitted_function(SOURCE, "f", body=Body.GENERIC)
    assert not emitter.checked.results and not emitter.checked.params


def test_a_checking_build_tests_what_it_holds_as_values_against_what_the_solve_found():
    emitter = emitted_function(SOURCE, "f", kind_checks=KindChecks.CHECKED, body=Body.GENERIC)
    checked = [(value, types) for tests in emitter.checked.results.values() for value, types in tests]
    assert checked
    for value, types in checked:
        assert emitter.reprs.values[value].repr not in (Repr.NUMBER, Repr.BOOLEAN)
        assert types == emitter.flow.get(value) and types not in (NONE, ANY)
    # the table built where its last store is gives nothing to test where it is allocated
    built = {op.result for block in emitter.function.blocks for op in block.operations
             if isinstance(op, ir.Allocate) and op.keys}
    assert built and not built & {value for value, _ in checked}
    assert emitter.checked.params


FORWARDED = '''
function f(o)
    if o.pos[1] != nil and o.pos[2] != nil then return o.pos[1] + o.pos[2] end
    return 0
end
function main() printh(f({pos = {flr(rnd(3)), 2}})) printh(f({pos = {}})) return 0 end
'''


def test_an_alias_of_a_tested_value_is_not_tested_again():
    emitter = emitted_function(FORWARDED, "f", kind_checks=KindChecks.CHECKED, body=Body.GENERIC)
    aliases = {op.result: op.value for block in emitter.function.blocks for op in block.operations
               if isinstance(op, ir.Alias)}
    assert aliases
    checked = {value for tests in emitter.checked.results.values() for value, _ in tests}
    assert checked & set(aliases.values())
    assert not checked & aliases.keys()
