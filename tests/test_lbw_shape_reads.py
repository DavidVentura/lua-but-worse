import re

from lbw.compile import compile_source
from test_lbw_cases import run_cart


def function_body(generated: str, name: str) -> str:
    start = generated.index(f"// {name} (line")
    return generated[start:generated.index("\n}\n", start)]


def test_read_of_a_constructed_table_uses_its_slot(tmp_path):
    source = '''
    function vec(x,y) return {x=x,y=y} end
    function main()
        local v=vec(1,2)
        printh(v.x+v.y)
        return 0
    end
    '''
    main = function_body(compile_source(source, test_hooks=True), "main")
    assert "rt_get_field(" in main and "rt_get_site(" not in main
    assert "rt_tonumber_arith" not in main
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['3']


def test_nil_slot_still_asks_index(tmp_path):
    source = '''
    function make()
        return setmetatable({x=nil,y=2},{__index=function(t,k) return 7 end})
    end
    function main()
        local t=make()
        printh(t.x)
        printh(t.y)
        return 0
    end
    '''
    assert "rt_get_field(" in function_body(compile_source(source, test_hooks=True), "main")
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['7', '2']


def test_value_of_two_shapes_keeps_the_cached_read(tmp_path):
    source = '''
    function pick(c)
        if c then return {x=1} end
        return {y=3,x=2}
    end
    function main()
        printh(pick(true).x)
        printh(pick(false).x)
        return 0
    end
    '''
    assert "rt_get_field(" not in function_body(compile_source(source, test_hooks=True), "main")
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['1', '2']


def test_later_writes_by_name_widen_a_shaped_field(tmp_path):
    source = '''
    function vec(x,y) return {x=x,y=y} end
    function spoil(t) t.x="5" end
    spoiler=spoil
    function main()
        local v=vec(1,2)
        spoiler(v)
        printh(v.x+1)
        return 0
    end
    '''
    main = function_body(compile_source(source, test_hooks=True), "main")
    assert "rt_get_field(" in main and "rt_tonumber_arith" in main
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['6']


def test_functions_called_through_values_read_slots_in_their_direct_body(tmp_path):
    source = '''
    function vec(x,y) return {x=x,y=y,plus=add_vec} end
    function add_vec(a,b) return vec(a.x+b.x,a.y+b.y) end
    function main()
        local s=add_vec(vec(1,2),vec(3,4))
        printh(s.x..","..s.y)
        local other={x=10,y=20,plus=add_vec}
        local t=other:plus({x=1,y=1})
        printh(t.x..","..t.y)
        return 0
    end
    '''
    generated = compile_source(source, test_hooks=True)
    bodies = re.findall(r"// add_vec \(line \d+\)\n(static .*?)\n}\n", generated, re.S)
    generic = [b for b in bodies if b.startswith("static void f")]
    direct = [b for b in bodies if not b.startswith("static void f")]
    assert len(generic) == 1 and "rt_get_site(" in generic[0] and "rt_get_field(" not in generic[0]
    assert direct and all("rt_get_site(" not in b and "rt_get_field(" in b for b in direct)
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['4,6', '11,21']
