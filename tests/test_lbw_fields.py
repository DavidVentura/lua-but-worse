"""Field forwarding (lbw/forwarding.py): which reads of a table's field become a value the function already has."""
from lbw.cartfold import Folding
from lbw import ir
from lbw.codegen import CartGen
from lbw.forwarding import field_forwards
from lbw.compile import builtins_from
from lbw.parser import parse
from lbw.resolve import resolve
from lbw.lattice import NUM, Body
from conftest import EVALUATOR


def field_reads(source: str, function: str = "f") -> int:
    """How many reads of a field the named function still makes."""
    tree = parse(source)
    res = resolve(tree)
    # these look at calls of the cart's own functions, which on constants would be worked out at compile time instead
    cart = CartGen(tree, res, builtins_from(EVALUATOR, []), [], "fields.lua", True, folding=Folding.BUILTINS)
    info = next(info for info in res.functions.values() if info.node is not None and info.node.name == function)
    return sum(isinstance(op, ir.LoadIndex) for block in cart.lowered_functions[info.index].blocks
               for op in block.operations)


def test_a_field_read_again_across_builtins_is_the_first_read():
    assert field_reads('''
    function f(p) printh(p.x * cos(0.1) + p.x * sin(0.1)) end
    function main() f({x=rnd(1)}) return 0 end
    ''') == 1


def test_a_field_read_after_a_write_is_what_was_written():
    assert field_reads('''
    function f(p) p.x = 3 printh(p.x) end
    function main() f({x=rnd(1)}) return 0 end
    ''') == 0


def test_a_constructor_field_is_what_the_constructor_gave():
    assert field_reads('function main() local p = {x=rnd(1), y=rnd(2)} printh(p.x + p.y) return 0 end', 'main') == 0


def test_a_call_that_may_write_the_table_reads_it_again():
    assert field_reads('''
    function set(t) t.x = 9 end
    function f(p) local a = p.x set(p) printh(a + p.x) end
    function main() f({x=rnd(1)}) return 0 end
    ''') == 2


def test_a_call_building_only_its_own_tables_keeps_what_is_known():
    assert field_reads('''
    function make() return {x=rnd(5)} end
    function f(p) local a = p.x local m = make() printh(a + p.x + m.x) end
    function main() f({x=rnd(1)}) return 0 end
    ''') == 2


def test_tables_with_a_metatable_are_read_every_time():
    assert field_reads('''
    function f(p) printh(p.x + p.x) end
    function main() f(setmetatable({}, {__index = {x = rnd(1)}})) return 0 end
    ''') == 2


def test_a_boxed_local_is_read_every_time():
    assert field_reads('''
    function main()
        local p = {x = rnd(1)}
        local swap = function() p = {x = rnd(2)} end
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
    function main() f({x=rnd(1)}, true) f({x=rnd(2)}, false) return 0 end
    ''') == 2


def test_a_value_that_may_be_nil_is_a_table_once_a_read_of_it_went_through():
    assert field_reads('''
    function f(p) printh(p.x + p.x) end
    function main() f({x=rnd(1)}) f(nil) return 0 end
    ''') == 1


def test_a_string_is_read_every_time():
    assert field_reads('''
    function f(p) printh(p.x) printh(p.x) end
    function main() f({x=rnd(1)}) f("text") return 0 end
    ''') == 2


def test_a_write_through_a_global_holding_the_parameter_reads_it_again():
    assert field_reads('''
    function f(p) local a = p.x g.x = 2 printh(a + p.x) end
    function main() g = {x=rnd(1)} f(g) return 0 end
    ''') == 2


def test_a_write_to_a_table_built_elsewhere_keeps_what_is_known():
    assert field_reads('''
    function f(p) local a = p.x other.x = 2 printh(a + p.x) end
    function main() other = {x=rnd(0)} f({x=rnd(1)}) return 0 end
    ''') == 1


def test_a_write_by_another_key_to_the_same_site_keeps_what_is_known():
    assert field_reads('''
    function f(p, q) local a = p.x q.y = 2 printh(a + p.x) end
    function main() local t = {x=rnd(1), y=rnd(1)} f(t, t) return 0 end
    ''') == 1


def test_add_changes_only_number_keys():
    assert field_reads('''
    function f(p) local a, b = p.x, p[1] add(p, 5) printh(a + p.x + b + p[1]) end
    function main() f({x=rnd(1)}) return 0 end
    ''') == 3


def test_rawset_changes_the_key_it_names():
    assert field_reads('''
    function f(p, k) local a, b = p.x, p.y rawset(p, k, 5) printh(a + p.x + b + p.y) end
    function main() f({x=rnd(1), y=rnd(2)}, "x") f({x=rnd(1), y=rnd(2)}, "z") return 0 end
    ''') == 3


def test_a_computed_key_changes_every_name_and_a_number_only_number_keys():
    assert field_reads('''
    function f(p, k, i) local a = p.x p[i] = 1 local b = p.x p[k] = 1 printh(a + b + p.x) end
    function main() f({x=rnd(1)}, "x", 2) f({x=rnd(1)}, "z", 3) return 0 end
    ''') == 2


def test_a_callee_writing_a_table_reached_through_a_field_of_one_built_here_reads_it_again():
    assert field_reads('''
    function h(t) t.child.x = 9 end
    function f(old) local a = old.x local t = {child = old} h(t) printh(a + old.x) end
    function main() f({x=rnd(1)}) return 0 end
    ''') == 2


def test_a_callee_writing_what_it_is_passed_is_told_apart_by_what_is_passed():
    assert field_reads('''
    function set(t) t.x = 9 end
    function f(p) local a = p.x set({x=rnd(2)}) printh(a + p.x) end
    function main() f({x=rnd(1)}) return 0 end
    ''') == 1


def test_a_recursive_call_writing_its_own_tables_keeps_what_is_known_of_the_callers():
    assert field_reads('''
    function f(deeper) local t = {x = rnd(1)} if deeper then f(false) end printh(t.x) end
    function main() f(true) return 0 end
    ''') == 0


def test_a_recursive_call_writing_the_callers_table_through_a_global_reads_it_again():
    assert field_reads('''
    function f(deeper) local t = {x = rnd(1)} if deeper then last = t f(false) else last.x = 99 end printh(t.x) end
    function main() last = {x = rnd(0)} f(true) return 0 end
    ''') == 1


def test_a_closure_writing_a_captured_table_reads_it_again():
    assert field_reads('''
    function main()
        local t = {x = rnd(1)}
        local set = function() t.x = 2 end
        local a = t.x
        set()
        printh(a + t.x)
        return 0
    end
    ''', 'main') == 1


def test_a_call_through_a_value_writes_what_its_callees_may():
    assert field_reads('''
    function f(p, q, set) local a = p.x set(q) local b = p.x set(p) printh(a + b + p.x) end
    function main() f({x=rnd(1)}, {x=rnd(2)}, function(o) o.x = 5 end) return 0 end
    ''') == 2


def test_a_method_call_writes_what_its_methods_may():
    assert field_reads('''
    function f(p) local a = p.x p:move() printh(a + p.x) end
    function main() f({x=rnd(1), move = function(self) self.x += 1 end}) return 0 end
    ''') == 2


def test_local_reassigned_on_one_branch_does_not_forward_its_old_table():
    assert field_reads('''
    function f(p, q, c)
        local a = p.x
        if c then p = q end
        printh(a + p.x)
    end
    function main() f({x=rnd(1)}, {x=rnd(2)}, true) f({x=rnd(3)}, {x=rnd(4)}, false) return 0 end
    ''') == 2


def test_loop_reassignment_does_not_forward_an_earlier_iteration(tmp_path, run_cart):
    run = run_cart('''
    function f(p, q, n)
        for i=1,n do
            printh(p.x)
            p = q
        end
    end
    function main() f({x=1}, {x=2}, 3) return 0 end
    ''', tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['1', '2', '2']


# what the table itself holds is found before __index is asked, so a key the function gave a value that isn't nil is
# that value however the table's metatable would answer a key it lacks
PRESENT = '''
cls={x=7}
cls.__index=cls
function cls.twice(s) return s.x*2 end
function f(n) local v=setmetatable({},cls) v.x=n printh(v.x+v:twice()) end
function main() f(1) f(2) return 0 end
'''


def test_a_key_stored_with_a_value_other_than_nil_is_read_past_index(tmp_path, run_cart):
    assert field_reads(PRESENT) == 0
    run = run_cart(PRESENT, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['3', '6']


def test_a_key_stored_with_what_may_be_nil_is_read_through_index(tmp_path, run_cart):
    source = PRESENT.replace("printh(v.x+v:twice())", "printh(v.x)").replace("f(2)", "f(nil)")
    assert field_reads(source) == 1
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['1', '7']


def test_a_read_forwarded_to_what_was_written_has_the_written_value_s_facts():
    tree = parse('''
    function f(p) p.x = flr(rnd(3)) printh(p.x) end
    function main() local p = {} f(p) p.x = nil f(p) return 0 end
    ''')
    res = resolve(tree)
    cart = CartGen(tree, res, builtins_from(EVALUATOR, []), [], "fields.lua", True, folding=Folding.BUILTINS)
    info = next(info for info in res.functions.values() if info.node is not None and info.node.name == "f")
    function = cart.lowered_functions[info.index]
    facts = cart.analyses.body(info.index, Body.GENERIC)
    alias, = [op for block in function.blocks for op in block.operations if isinstance(op, ir.Alias)]
    assert facts.get(alias.value) == NUM
    assert facts.get(alias.result) == NUM


def test_a_read_after_a_write_reads_again_and_later_reads_take_that_one():
    assert field_reads('''
    function set(t) t.x = 9 end
    function f(p) local a = p.x set(p) local b = p.x local c = p.x printh(a + b + c) end
    function main() f({x=rnd(1)}) return 0 end
    ''') == 2


def test_a_read_takes_the_nearest_access_every_path_goes_through():
    function = solved('''
    function f(p, c) local a = p.x if c then printh(1) end local b = p.x if c then printh(2) end printh(a + b + p.x) end
    function main() f({x=rnd(1)}, true) return 0 end
    ''')
    forwards = field_forwards(function, edges(function))
    reads = [op for block in function.blocks for op in block.operations if isinstance(op, ir.LoadIndex)]
    assert len(reads) == 3 and len(forwards) == 2
    assert forwards[reads[1].result].definition is reads[0]
    assert forwards[reads[2].result].definition is reads[1]
    # what can write a table between them: the second printh, and the sum's operator a metamethod could take
    between = forwards[reads[2].result].between
    assert {type(op) for op in between} == {ir.Call, ir.Compute}
    assert sum(isinstance(op, ir.Call) for op in between) == 1


def test_a_store_on_one_path_keeps_the_read_after_it_from_any_earlier_value():
    function = solved('''
    function f(p, c) local a = p.x if c then p.x = 3 end printh(a + p.x) end
    function main() f({x=rnd(1)}, true) return 0 end
    ''')
    assert field_forwards(function, edges(function)) == {}


def edges(function: ir.Function[ir.Solved]) -> frozenset[tuple[int, int]]:
    """Every edge of a function's code, as a solve taking all of them would."""
    return frozenset((block.index, target) for block in function.blocks for target in ir.successors(block.end))


def solved(source: str, name: str = "f") -> ir.Function[ir.Solved]:
    tree = parse(source)
    res = resolve(tree)
    info = next(info for info in res.functions.values() if info.node is not None and info.node.name == name)
    found = {}

    def keep(res, functions, *rest):
        found.update(functions)
        return original(res, functions, *rest)
    import lbw.valueflow as valueflow
    original = valueflow.solve
    valueflow.solve = keep
    try:
        CartGen(tree, res, builtins_from(EVALUATOR, []), [], "fields.lua", True, folding=Folding.BUILTINS)
    finally:
        valueflow.solve = original
    return found[info.index]


VECTORS = '''
function vec(x, y) return {x=x, y=y} end
function scaled(v, m) return vec(v.x * m, v.y * m) end
function dot(a, b) return a.x * b.x + a.y * b.y end
'''


def test_a_write_to_another_table_of_the_site_keeps_what_is_known_of_one_only_the_function_holds():
    assert field_reads(VECTORS + '''
    function f(a, b) local p = scaled(a, 2) local u = dot(p, b) b.x = p.x * u printh(p.x + u) end
    function main() f(vec(1, 2), vec(3, 4)) return 0 end
    ''') == 1


def test_a_write_to_another_table_of_the_site_reads_again_one_a_global_was_given():
    assert field_reads(VECTORS + '''
    function f(a, b) local p = scaled(a, 2) last = p b.x = p.x printh(p.x) end
    function main() last = vec(0, 0) f(vec(1, 2), last) return 0 end
    ''') == 2


def test_a_write_to_another_table_of_the_site_reads_again_one_a_callee_may_keep_or_hand_back():
    assert field_reads(VECTORS + '''
    function keep(t) last = t end
    function f(a, b) local p = scaled(a, 2) keep(p) b.x = p.x printh(p.x) end
    function main() last = vec(0, 0) f(vec(1, 2), vec(3, 4)) f(vec(1, 2), last) return 0 end
    ''') == 2
    assert field_reads(VECTORS + '''
    function same(t) return t end
    function f(a) local p = scaled(a, 2) local q = same(p) q.x = 5 printh(p.x) end
    function main() f(vec(1, 2)) return 0 end
    ''') == 1
