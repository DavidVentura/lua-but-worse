"""A value the flow knows to be one constant in every context of a body is that constant, where what gives it does
nothing a run could tell; a branch on it keeps only the side it takes."""
from conftest import EVALUATOR
from lbw.compile import compile_source
from test_lbw_ownership import function_body

SCALE = '''
tvec={}
tvec.__index=tvec
function vec(x,y)
    local v={x or 0,y or 0}
    setmetatable(v,tvec)
    return v
end
function scale(a,b)
    if getmetatable(b)==tvec then
        printh("dot")
        return a[1]*b[1]+a[2]*b[2]
    else
        return vec(a[1]*b,a[2]*b)
    end
end
function main()
    local a=scale(vec(1,2),3)
    printh(a[1].." "..a[2])
    return 0
end
'''


def test_a_metatable_test_known_false_makes_no_call_and_keeps_no_dead_branch(tmp_path, run_cart):
    scale = function_body(compile_source(EVALUATOR, SCALE, test_hooks=True), "scale")
    assert "getmetatable" not in scale and "rt_eq" not in scale, scale
    assert "rt_bi_printh" not in scale, scale
    run = run_cart(SCALE, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ["3 6"]


SIDE_EFFECTS = '''
quiet={}
loud=setmetatable({},{__index=function(t,k) printh("asked "..k) end})
function nothing() printh("called") end
function main()
    local v=nothing()
    if v==nil then printh("nil") end
    local w=loud.missing
    if not w then printh("not") end
    if quiet.missing==nil then printh("absent") end
    return 0
end
'''


def test_an_operation_with_a_side_effect_stays_where_its_value_is_known(tmp_path, run_cart):
    main = function_body(compile_source(EVALUATOR, SIDE_EFFECTS, test_hooks=True), "main")
    # the call's and the __index's values are known nil, and so are the tests on them, but both still run
    assert "_nothing_" in main and "rt_eq" not in main, main
    assert main.count("rt_bi_printh") == 3 and "rt_get(" in main, main
    run = run_cart(SIDE_EFFECTS, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ["called", "nil", "asked missing", "not", "absent"]


def test_a_value_known_in_some_contexts_only_is_left_to_the_run(tmp_path, run_cart):
    source = SCALE.replace("local a=scale(vec(1,2),3)", "printh(scale(vec(1,2),vec(3,4)))\n    local a=scale(vec(1,2),3)")
    scale = function_body(compile_source(EVALUATOR, source, test_hooks=True), "scale")
    # no metatable of the cart holds __metatable, so getmetatable gives the metatable
    assert "rt_raw_getmetatable" in scale, scale
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ["dot", "11", "3 6"]
