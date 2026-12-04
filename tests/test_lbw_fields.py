"""Field forwarding (lbw/fields.py): which reads of a table's field become a value the function already has."""
from lbw import ir
from lbw.codegen import CartGen
from lbw.compile import builtins_from
from lbw.parser import parse
from lbw.resolve import resolve


def field_reads(source: str, function: str = "f") -> int:
    """How many reads of a field the named function still makes."""
    tree = parse(source)
    res = resolve(tree)
    cart = CartGen(tree, res, builtins_from([]), [], "fields.lua", True)
    info = next(info for info in res.functions.values() if info.node is not None and info.node.name == function)
    return sum(isinstance(op, ir.LoadIndex) for block in cart.lowered_functions[id(info)].blocks
               for op in block.operations)


def test_a_field_read_again_across_builtins_is_the_first_read():
    assert field_reads('''
    function f(p) printh(p.x * cos(0.1) + p.x * sin(0.1)) end
    function main() f({x=1}) return 0 end
    ''') == 1


def test_a_field_read_after_a_write_is_what_was_written():
    assert field_reads('''
    function f(p) p.x = 3 printh(p.x) end
    function main() f({x=1}) return 0 end
    ''') == 0


def test_a_constructor_field_is_what_the_constructor_gave():
    assert field_reads('function main() local p = {x=1, y=2} printh(p.x + p.y) return 0 end', 'main') == 0


def test_a_call_that_may_write_the_table_reads_it_again():
    assert field_reads('''
    function set(t) t.x = 9 end
    function f(p) local a = p.x set(p) printh(a + p.x) end
    function main() f({x=1}) return 0 end
    ''') == 2


def test_a_call_building_only_its_own_tables_keeps_what_is_known():
    assert field_reads('''
    function make() return {x=5} end
    function f(p) local a = p.x local m = make() printh(a + p.x + m.x) end
    function main() f({x=1}) return 0 end
    ''') == 2


def test_tables_with_a_metatable_are_read_every_time():
    assert field_reads('''
    function f(p) printh(p.x + p.x) end
    function main() f(setmetatable({}, {__index = {x = 1}})) return 0 end
    ''') == 2


def test_a_boxed_local_is_read_every_time():
    assert field_reads('''
    function main()
        local p = {x = 1}
        local swap = function() p = {x = 2} end
        local a = p.x
        swap()
        printh(a + p.x)
        return 0
    end
    ''', 'main') == 2


def test_a_value_known_on_only_one_path_is_read_again():
    assert field_reads('''
    function f(p, c)
        if c then printh(p.x) end
        printh(p.x)
    end
    function main() f({x=1}, true) f({x=2}, false) return 0 end
    ''') == 2
