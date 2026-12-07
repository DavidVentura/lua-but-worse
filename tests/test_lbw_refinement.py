from lbw.cartfold import Folding
from lbw import ir, valueflow
from lbw.codegen import CartGen
from lbw.compile import builtins_from
from lbw.lattice import NUM, STR, Body
from lbw.parser import parse
from lbw.resolve import resolve
from conftest import EVALUATOR


def test_matched_call_contexts_preserve_each_result(monkeypatch):
    solves = []
    solve = valueflow.solve

    def solved(*args, **kwargs):
        result = solve(*args, **kwargs)
        solves.append(result)
        return result

    monkeypatch.setattr(valueflow, 'solve', solved)
    tree = parse('''
    function identity(x) return x end
    function main()
        local number=identity(1)
        local text=identity("x")
        printh(number)
        printh(text)
    end
    ''')
    # these look at calls of the cart's own functions, which on constants would be worked out at compile time instead
    cart = CartGen(tree, resolve(tree), builtins_from(EVALUATOR, []), [], 'refinement.lua', True, folding=Folding.BUILTINS)
    main = next(info for info in cart.function_infos.values() if info.node is not None and info.node.name == 'main')
    identity = cart.known_globals['identity']
    calls = [op for block in cart.lowered_functions[main.index].blocks for op in block.operations
             if isinstance(op, ir.Call) and op.target == ir.Direct(identity.index)]
    assert len(solves) == 1
    assert [valueflow.kinds(solves[0].body_value(main.index, Body.GENERIC, op.result)) for op in calls] == [NUM, STR]


def test_unexecuted_branch_does_not_publish_a_global_write():
    tree = parse('''
    shared=1
    if false then shared="dead" end
    function main() printh(shared) end
    ''')
    # these look at calls of the cart's own functions, which on constants would be worked out at compile time instead
    cart = CartGen(tree, resolve(tree), builtins_from(EVALUATOR, []), [], 'refinement.lua', True, folding=Folding.BUILTINS)
    assert cart.type_summaries.globals['shared'] == NUM
