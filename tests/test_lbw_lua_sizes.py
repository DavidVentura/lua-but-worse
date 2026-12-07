"""Which constructors build tables that keep the sizes Lua gives their parts (rt_keep_sizes): those whose tables can
have a hole, as only they have more than one border for # to find."""
import pytest

from lbw import ir
from lbw.codegen import CartGen
from lbw.compile import builtins_from
from lbw.evaluate import LuaSizes, constructor_sizes
from lbw.parser import parse
from lbw.resolve import GlobalRef, resolve
from conftest import EVALUATOR

SOURCE = '''
function main()
    local z = flr(rnd(1))
    added = {} add(added, 1) add(added, 2)
    appended = {} appended[#appended + 1] = 3
    filled = {} for i = 1, 4 do filled[i] = i end
    shaped = {x = 1, y = 2}
    listed = {1, 2, 3} deli(listed, 1) del(listed, 3)
    scattered = {} scattered[5] = 1
    holed = {1, nil, 3}
    emptied = {1, 2, 3} emptied[2] = nil
    keyed = {[1] = 1, [2] = 2}
    inserted = {1, 2} add(inserted, 3, 1)
    raw = {1} rawset(raw, 2 + z, 2)
    late = {} late[#late + 1] = (function() add(late, 0) return 1 end)()
    popped = {1, 2, 3} popped[#popped] = nil
    nils = {} add(nils, z == 1 and 1 or nil) nils[#nils + 1] = nil
    trailing = {1, z == 1 and 2 or nil}
    spread = {(function() return 1, nil, 3 end)()}
    printh(#added .. #appended .. #filled .. #listed .. #scattered .. #holed .. #emptied .. #keyed .. #inserted
           .. #raw .. #late .. #popped .. #nils .. #trailing .. #spread .. shaped.x)
end
'''


def constructors(source: str) -> dict[str, tuple[ir.Allocate, bool]]:
    """Each global main() assigns a table it builds, with that constructor and whether its tables keep Lua's sizes."""
    tree = parse(source)
    cart = CartGen(tree, resolve(tree), builtins_from(EVALUATOR, []), [], 'lua_sizes.lua', True)
    main = next(info for info in cart.function_infos.values() if info.node is not None and info.node.name == 'main')
    operations = [op for block in cart.lowered_functions[main.index].blocks for op in block.operations]
    allocations = {op.result: op for op in operations if isinstance(op, ir.Allocate)}
    return {op.binding.name: (allocations[op.value], cart.keeps_sizes(allocations[op.value].source.expression))
            for op in operations
            if isinstance(op, ir.Store) and isinstance(op.binding, GlobalRef) and op.value in allocations}


# a loop's writes from 1 up are no proof the keys come in order
KEPT = {'filled', 'scattered', 'holed', 'emptied', 'keyed', 'inserted', 'raw', 'late', 'spread'}


@pytest.fixture(scope='module')
def built():
    return constructors(SOURCE)


@pytest.mark.parametrize('name', ['added', 'appended', 'filled', 'shaped', 'listed', 'scattered', 'holed', 'emptied',
                                  'keyed', 'inserted', 'raw', 'late', 'popped', 'nils', 'trailing', 'spread'])
def test_only_tables_that_can_have_holes_keep_sizes(built, name):
    assert built[name][1] == (name in KEPT)


def test_written_keys_grow_no_slots_on_tables_keeping_sizes():
    # a key written after construction takes a node in Lua, which a slot it was built with doesn't
    found = constructors('''
function main()
    kept = {} kept.a = 1 kept[3] = 1
    grown = {} grown.a = 1
    printh(#kept .. grown.a)
end
''')
    assert found['kept'][0].grown == () and found['kept'][1]
    assert found['grown'][0].grown == (b'a',) and not found['grown'][1]


@pytest.mark.parametrize('listed, keyed, sizes', [
    (0, 0, LuaSizes(0, 0)), (3, 0, LuaSizes(3, 0)), (9, 0, LuaSizes(9, 0)), (17, 0, LuaSizes(18, 0)),
    (19, 0, LuaSizes(20, 0)), (0, 1, LuaSizes(0, 1)), (0, 3, LuaSizes(0, 4)), (2, 5, LuaSizes(2, 8)),
    (0, 17, LuaSizes(0, 32)), (100, 0, LuaSizes(104, 0))])
def test_constructor_sizes_round_as_newtable_encodes_them(listed, keyed, sizes):
    assert constructor_sizes(listed, keyed) == sizes
