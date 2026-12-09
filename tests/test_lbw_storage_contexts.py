from lbw import ir
from lbw.codegen import CartGen
from lbw.compile import builtins_from
from lbw.parser import parse
from lbw.resolve import resolve
from conftest import EVALUATOR


def cart_for(source):
    tree = parse(source)
    return CartGen(tree, resolve(tree), builtins_from(EVALUATOR, []), [], 'storage.lua', True)


def test_a_call_through_a_parameter_hands_back_only_what_the_callees_of_its_context_do(tmp_path, run_cart):
    # mp calls whatever it is handed, and one of those hands back its argument; main's call of mp hands it only
    # norm, which builds a table of its own, so the vector main passes stays in main's frame though the result lasts
    source = '''
    function mp(a, fn) local r={} for i=1,#a do r[i]=fn(a[i]) end return r end
    function same(v) return v end
    function norm(v) return {x=v.x/2} end
    function keep() kept=mp({{x=3}}, same) end
    function main()
        keep()
        planes=mp({{x=1}}, norm)
        printh(planes[1].x..","..kept[1].x)
        return 0
    end
    '''
    cart = cart_for(source)
    main = next(info for info in cart.function_infos.values() if info.node is not None and info.node.name == 'main')
    built = [op.source.expression for block in cart.lowered_functions[main.index].blocks
             for op in block.operations if isinstance(op, ir.Allocate)]
    assert len(built) == 2 and set(built) <= cart.storage.function_id(main.index).local.keys()
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['0.5,3']
