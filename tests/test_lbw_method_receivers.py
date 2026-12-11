from functools import partial
import re

import pytest

from lbw.cartfold import Folding
from lbw.compile import compile_source
from lbw.solution import compare, dump, to_json
from lbw.valueflow import Shuffled, Worklist
from conftest import EVALUATOR
from test_lbw_valueflow import function, sites, solved

compile_source = partial(compile_source, folding=Folding.BUILTINS)


def function_body(generated: str, line: int, name: str = "anon") -> str:
    """The direct body of the function called name whose code is on line."""
    bodies = re.findall(rf"\nstatic \w+ f\d+_{name}_direct\([^;{{]*\) {{\n.*?\n}}\n", generated, re.S)
    found = [body for body in bodies if f'#line {line} "' in body]
    assert len(found) == 1, found
    return found[0]


def layout_keys(generated: str) -> list[int]:
    return sorted(int(n) for n in re.findall(r"static const rt_layout LAYOUT\d+ = \{\d+, \d+, (\d+),", generated))


def untyped_arithmetic(body: str) -> bool:
    return re.search(r"\brt_(?:tonumber_arith|arith_num|arith)\(", body) is not None


KINDS = '''
function new_coin(x) return {x=x, spin=0, u=function(self) self.spin+=0.1 end} end
function new_enemy(x) return {x=x, hp=3, vx=1, u=function(self) self.x+=self.vx end} end
coin, enemy = new_coin(10), new_enemy(50)
objs={coin, enemy}
'''
SHOW = 'printh(coin.x.." "..coin.spin.." "..tostr(coin.vx).." "..enemy.x.." "..enemy.vx.." "..tostr(enemy.spin))'


def test_each_object_s_method_gets_only_objects_of_its_kind(tmp_path, run_cart):
    source = KINDS + '''
    function main()
        for o in all(objs) do o:u() end
        ''' + SHOW + '''
        return 0
    end
    '''
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    # neither kind's method types the keys of the other kind; the call reaching both merges their layouts, as that
    # adds at most four slots to each
    assert layout_keys(generated) == [5]
    enemy = function_body(generated, 3)
    assert not untyped_arithmetic(enemy) and "rt_get(" not in enemy and "rt_value_at(" not in enemy
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['10 0.1 [nil] 51 1 [nil]']


def test_a_method_of_objects_read_together_reads_its_own_kind_s_keys(tmp_path, run_cart):
    source = KINDS + '''
    function main()
        for o in all(objs) do o:u() end
        for o in all(objs) do printh(o.x) end
        return 0
    end
    '''
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    # the read of x finds both kinds, which then share a layout of all their keys, but the enemy's vx is still a
    # number there
    enemy = function_body(generated, 3)
    assert not untyped_arithmetic(enemy) and "rt_get(" not in enemy and "rt_value_at(" not in enemy
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['10', '51']


def test_a_field_called_with_its_own_object_is_a_method_call(tmp_path, run_cart):
    source = KINDS + '''
    function main()
        for o in all(objs) do o.u(o) end
        ''' + SHOW + '''
        return 0
    end
    '''
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    assert not untyped_arithmetic(function_body(generated, 3))
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['10 0.1 [nil] 51 1 [nil]']


def test_a_field_called_with_another_object_gets_that_object(tmp_path, run_cart):
    source = KINDS + '''
    function main()
        coin.vx = 2
        for o in all(objs) do o.u(coin) end
        ''' + SHOW + '''
        return 0
    end
    '''
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['12 0.1 2 50 1 [nil]']


def test_a_method_shared_through_index_gets_every_object_that_finds_it(tmp_path, run_cart):
    source = '''
    base={}
    base.__index=base
    function base:u() self.n+=1 end
    a=setmetatable({n=0,ka=1},base)
    b=setmetatable({n=5,kb=2,kc=3},base)
    c={n=10,u=function(self) self.z=self.n*2 end}
    function main()
        for o in all({a,b,c}) do o:u() end
        printh(a.n.." "..b.n.." "..c.n.." "..tostr(c.z).." "..tostr(a.z).." "..tostr(b.z))
        return 0
    end
    '''
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    # base's method reads n from a and b, and only c's own method writes z, but the call reaching all three merges
    # their layouts, as that adds at most four slots to each
    assert layout_keys(generated) == [2, 6]
    assert not untyped_arithmetic(function_body(generated, 4, "base_u"))
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['1 6 10 20 [nil] [nil]']


def test_a_reassigned_method_field_gets_the_objects_it_is_assigned_to(tmp_path, run_cart):
    source = KINDS + '''
    function main()
        coin.u = enemy.u
        coin.vx = 4
        for o in all(objs) do o:u() end
        ''' + SHOW + '''
        return 0
    end
    '''
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    # the enemy's method can get the coin, whose x it reads together with the enemy's
    assert layout_keys(generated) == [5]
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['14 0 4 51 1 [nil]']


def test_a_method_an_index_function_gives_gets_every_object(tmp_path, run_cart):
    source = '''
    function grow(self) self.g=(self.g or 0)+1 end
    a=setmetatable({x=1},{__index=function(t,k) if k=="u" then return grow end end})
    b={x=2,y=3,u=function(self) self.y+=1 end}
    function main()
        for o in all({a,b}) do o:u() end
        b.u=nil
        setmetatable(b,getmetatable(a))
        for o in all({a,b}) do o:u() end
        printh(a.g.." "..b.g.." "..b.y)
        return 0
    end
    '''
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['2 1 4']


def test_a_method_in_a_field_of_computed_name_gets_its_objects(tmp_path, run_cart):
    source = '''
    function grow(self) self.g=(self.g or 0)+self.x end
    a={x=1}
    b={x=2,u=function(self) self.x+=10 end}
    names=split("u,v")
    function main()
        a[names[1]]=grow
        for o in all({a,b}) do o:u() end
        printh(a.x.." "..a.g.." "..b.x.." "..tostr(b.g))
        return 0
    end
    '''
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['1 1 12 [nil]']


ESCAPED_KINDS = '''
function new_coin(x) return {x=x, spin=0, u=function(self) self.spin+=0.1 end} end
function new_enemy(x) return {x=x, hp=3, vx=1, u=function(self) self.x+=self.vx end} end
function main()
    _ENV["c"..flr(rnd(2))] = new_coin(10)
    _ENV["e"..flr(rnd(2))] = new_enemy(50)
    local o = _ENV["x"..flr(rnd(2))]
    o:u()
    return 0
end
'''


def test_each_escaped_object_s_method_gets_only_the_escaped_objects_holding_it():
    flow, infos = solved(ESCAPED_KINDS)
    coins, enemies = (sites(flow.result(function(infos, name).index, 0)) for name in ("new_coin", "new_enemy"))
    assert len(coins) == 1 and len(enemies) == 1
    methods = [info for info in infos.values() if info.node is not None and info.node.name is None]
    assert sorted(sites(flow.parameter(method, 0)) == coins for method in methods) == [False, True]
    assert sorted(sites(flow.parameter(method, 0)) == enemies for method in methods) == [False, True]


# more kinds of objects than a call reaches methods of before it is merged, escaped and not
MANY_KINDS = "".join(f"k{i}={{n={i},u=function(self) self.n+={i} end}}\n" for i in range(70)) + '''
function main()
    for i=0,69 do
        local o = _ENV["k"..i]
        o:u()
        _ENV["e"..i] = o
    end
    local p = _ENV["e"..flr(rnd(70))]
    p:u()
    k1:u()
    k2:u()
    return 0
end
'''


@pytest.mark.parametrize("source", [KINDS + "function main() for o in all(objs) do o:u() end return 0 end",
                                    ESCAPED_KINDS, MANY_KINDS], ids=["kinds", "escaped", "merged"])
def test_method_calls_are_the_same_in_any_order_the_solve_takes_its_work_in(source):
    queued = dump(EVALUATOR, source, "methods", [], Worklist.QUEUED)
    for order in (Worklist.REVERSED, Shuffled(1), Shuffled(2), Shuffled(3)):
        other = dump(EVALUATOR, source, "methods", [], order)
        assert compare(queued, other) == [], order
        assert to_json(other) == to_json(queued), order
