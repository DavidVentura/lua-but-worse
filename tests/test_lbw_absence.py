from lbw import ir, valueflow
from lbw.absence import LOST, Passed, Ran, Returned, Observed, _Code, _Walk
from lbw.parser import parse
from lbw.resolve import resolve
from test_lbw_valueflow import function, solving

# wrap hands its parameter to a call the solve can follow into one function, or into many (the merged call)
SOURCE = '''
function give(t) return setmetatable(t, {}) end
function wrap(t)
  local call = fs[1]
  call(t)
  return t
end
fs = {give}
function main() return wrap({}) end
'''


def wrap_parameter(callees: frozenset[int] | None, given: Passed) -> Passed:
    """What wrap does to a fresh table as its parameter, its call reaching callees (None for code the solve doesn't
    follow apart), each doing given to it."""
    tree = parse(SOURCE)
    res = resolve(tree)
    functions = solving(tree, res)[1]
    wrap = functions[function(valueflow._infos(res), "wrap").index]
    code = _Code(wrap)
    every = Ran(frozenset(code.uses), frozenset(code.blocks),
                frozenset((block.index, successor) for block in wrap.blocks for successor in ir.successors(block.end)))
    walk = _Walk(code, every, lambda _call: callees, lambda _function, _index: given)
    return walk.parameter(0).found


def test_a_parameter_passed_to_code_the_solve_does_not_follow_comes_back_lost():
    followed = wrap_parameter(frozenset({0}), Passed(Observed(), Returned(frozenset({b"x"}), True, True)))
    merged = wrap_parameter(None, Passed(Observed(), LOST))
    assert merged.returned == LOST
    # as the call grows past the functions it was followed into, what wrap does only grows
    assert followed.within(merged)
