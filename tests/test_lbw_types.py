from collections import defaultdict
from dataclasses import replace
from enum import Enum, auto

from lbw.cartfold import Folding
from lbw import ir, valueflow
from lbw.parser import parse
from lbw.resolve import resolve
from lbw.results import ResultCount
from lbw.valueflow import EntryMode, ExplicitRoot, Fn, solve_roots
from conftest import EVALUATOR, NO_FOLDING, unlowered_analyses


def infer(src: str):
    """The whole-cart summaries for src, as the compiler infers them, with every global function's name."""
    from lbw.codegen import CartGen
    from lbw.compile import builtins_from
    from test_lbw_call_coverage import CONSOLE
    tree = parse(src)
    res = resolve(tree)
    # these look at calls of the cart's own functions, which on constants would be worked out at compile time instead
    cart = CartGen(tree, res, builtins_from(EVALUATOR, [CONSOLE]), [], "cart.lua", False, folding=Folding.BUILTINS)
    return tree, res, cart.type_summaries, cart.known_globals, cart.escaping


class Callers(Enum):
    # explicit representative values reach the function independently of the cart's calls
    REPRESENTATIVE = auto()
    # only what the cart's calls pass, as the solved flow says
    SOLVED = auto()


def analyze_function(res, is_builtin, summaries, known, function, parameters=None):
    if summaries.flow is None:
        if function.params:
            raise ValueError('standalone parameters require explicit abstract root values')
        root = ExplicitRoot(function.index, (), EntryMode.DIRECT, ResultCount(0))
        flow = solve_roots(res, {function.index: function}, is_builtin, summaries.direct, summaries.facts,
                           (root,), frozenset(), NO_FOLDING)
        summaries = replace(summaries, flow=flow)
    analyses = unlowered_analyses(res, {function.index: function}, summaries)
    return analyses.body(function.index)


def analysis_of_first(src: str, callers: Callers = Callers.REPRESENTATIVE) -> tuple:
    """src's first function, its analysis and the resolution the analysis knows src's nodes by."""
    if callers == Callers.REPRESENTATIVE:
        initial = resolve(parse(src)).main.children[0]
        arguments = ','.join('__cfe_choice(rnd())' for _ in initial.params)
        src += '''
        function __cfe_closure() return 0 end
        function __cfe_choice(n)
            if n==0 then return nil end
            if n==1 then return false end
            if n==2 then return true end
            if n==3 then return 7 end
            if n==4 then return "text" end
            if n==5 then return {false,true,7,"text",{},__cfe_closure,cocreate(__cfe_closure),
                                 text=1,[false]=1,[true]=1,[{}]=1,[__cfe_closure]=1,[cocreate(__cfe_closure)]=1} end
            if n==6 then return __cfe_closure end
            return cocreate(__cfe_closure)
        end
        ''' + initial.node.name + '(' + arguments + ')'
    tree, res, found, known, _ = infer(src)
    func = res.main.children[0]
    is_builtin = lambda name: name in found.facts and name not in res.assigned_globals
    bodies = [(res.main, tree)] + [(info, info.node.body) for info in res.functions.values()]
    functions = ir.lower(res, bodies, known, is_builtin, NO_FOLDING)
    roots = (ExplicitRoot(res.main.index, (), EntryMode.DIRECT, ResultCount(0)),)
    flow = solve_roots(res, functions, is_builtin, found.direct, found.facts, roots, frozenset(), NO_FOLDING)
    summaries = replace(found, flow=flow)
    analysis = analyze_function(res, is_builtin, summaries, known, functions[func.index])
    return func, analysis, res


def numeric_names(src: str) -> set[str]:
    func, analysis, _ = analysis_of_first(src)
    numeric = analysis.numeric_vars()
    return {v.name for v in func.locals + func.params if id(v) in numeric}


def test_literals_arithmetic_and_loops():
    assert numeric_names("""
    function f(p)
        local a = 1
        local b = a * 2 + 0x0.8
        local c = -b
        for i = 1, 10 do a += i end
        local d = flr(p) + band(p, 3)
        local e = p + 1
    end""") == {"a", "b", "c", "i", "d", "e"}


def test_arithmetic_metamethods_keep_tables_unknown():
    assert numeric_names("""
    function f(p)
        local d = flr(p)
        local e = p + 1
    end
    mt = {__add = function(a, b) return a end}
    f(setmetatable({}, mt))""") == {"d"}


def test_any_non_numeric_assignment_disqualifies():
    assert numeric_names("""
    function f(t)
        local a = 1
        a = t.x
        local b
        local c = 1
        c = c + 1
        local x, y = g()
    end""") == {"c"}


def test_self_reference_and_mutual_dependency_stay_numeric():
    assert numeric_names("""
    function f()
        local a, b = 0, 0
        for i = 1, 3 do
            a = b + 1
            b = a * 2
        end
    end""") == {"a", "b", "i"}


def test_captured_and_reassigned_locals_are_boxed_not_numeric():
    assert numeric_names("""
    function f()
        local n = 0
        local g = function() n = n + 1 end
        local k = 5
        local h = function() return k end
    end""") == {"k"}


def test_parameters_hold_what_the_caller_passed():
    # swapped among themselves, they're still whatever was passed in
    assert numeric_names("""
    function f(a, b)
        if b < a then a, b = b, a end
        local n = 1
    end""") == {"n"}


def local_types(src: str, callers: Callers = Callers.REPRESENTATIVE) -> dict[str, int]:
    func, analysis, _ = analysis_of_first(src, callers)
    return {v.name: analysis.var_types[id(v)] for v in func.locals}


def test_and_or_keep_what_each_side_can_give():
    from lbw.lattice import NUM, NIL, FALSE, TRUE, ANY
    t = local_types("""
    function f(c, x)
        local pick = c and 1 or 2
        local maybe = c and 1
        local fallback = x or 0
        local flag = c == 7
        local unknown = c and x
    end""")
    assert t["pick"] == NUM
    # c's falsy values pass through `and`
    assert t["maybe"] == NIL | FALSE | NUM
    assert t["fallback"] == (ANY & ~(NIL | FALSE)) | NUM
    assert t["flag"] == TRUE | FALSE
    assert t["unknown"] == ANY


def test_scalar_locals_hold_no_references():
    func, analysis, _ = analysis_of_first("""
    function f(c)
        local done = false
        if c then done = true end
        local n = 0
        local m = c and 1
        local s = "a"
    end""")
    scalar = {v.name for v in func.locals if id(v) in analysis.scalar_vars()}
    # n is a number, which numeric locals already cover; s holds a string reference
    assert scalar == {"done", "m"}


def summaries(src: str):
    _, res, found, known, escaping = infer(src)
    from lbw.lattice import Body
    generic = {n: found.functions[i.index].parameters(Body.GENERIC) for n, i in known.items()}
    return {n: None if p is None else list(p.types) for n, p in generic.items()}, \
        {n: found.functions[i.index].result.types for n, i in known.items()}, escaping


def test_parameters_take_what_every_call_passes():
    from lbw.lattice import NUM, NIL
    params, results, escaping = summaries("""
    function scale(v, k) return v * k end
    function show(x) return x end
    function sum(a, b) return a end
    function nested(n) return n end
    function _update() scale(1, 2) sum(3) show(4) nested(flr(5)) end
    keep = show
    """)
    assert params["scale"] == [NUM, NUM]
    assert results["scale"] == NUM
    # passed as a value, but nothing calls it through one
    assert "show" in escaping and params["show"] == [NUM]
    assert params["sum"] == [NUM, NIL]
    # a trailing call known to give one number passes a number
    assert params["nested"] == [NUM]


def test_rnd_gives_a_number_unless_it_picks_from_a_table():
    t = local_types("""
    function f(n)
        local a = rnd()
        local b = rnd(128)
        local c = rnd(flr(n))
        local d = rnd({1, 2})
        local e = rnd(n)
        local picks = {{x = 1}, {x = 2}}
        local p = rnd(picks)
    end
    function _update() f(1) end""")
    from lbw.lattice import NUM, NIL, TAB, ANY
    # an empty table gives nil
    assert (t["a"], t["b"], t["c"], t["d"], t["e"]) == (NUM, NUM, NUM, NUM | NIL, ANY)
    assert t["p"] == TAB | NIL


def global_types(src: str) -> dict[str, int]:
    return infer(src)[2].globals


def test_globals_assigned_before_anything_reads_them_are_never_nil():
    from lbw.lattice import NUM, NIL
    g = global_types("""
    top = 1
    function setup()
        speed = 2
        if top > 0 then maybe = 3 end
    end
    function _init()
        cartdata("x")
        f = 0
        setup()
        for i = 1, 3 do looped = i end
    end
    function _update()
        f += speed + top
        printh(maybe, looped)
    end""")
    assert (g["top"], g["f"], g["speed"]) == (NUM, NUM, NUM)
    # assigned only on some ways through
    assert (g["maybe"], g["looped"]) == (NIL | NUM, NIL | NUM)


def test_a_global_read_before_init_assigns_it_can_be_nil():
    from lbw.lattice import NUM, NIL
    g = global_types("""
    function show() printh(early) end
    show()
    function _init()
        early = 1
        late = 2
    end""")
    assert (g["early"], g["late"]) == (NIL | NUM, NUM)


def test_method_read_during_startup_ends_the_proof():
    from lbw.lattice import NUM, NIL
    g = global_types("""
    obj={start=function() printh(b) end}
    function _init()
        a = 1
        obj:start()
        b = 2
    end""")
    # the method could read b while it's still nil
    assert (g["a"], g["b"]) == (NUM, NIL | NUM)


def test_startup_follows_calls_through_values_to_what_they_reach():
    from lbw.lattice import NUM, TRUE
    g = global_types("""
    modes={logo={init=function() off_y=0 shown=true end}}
    function apply(fn, v) return fn(v) end
    function double(v) scale=2 return v*2 end
    function _init()
        mode=modes.logo
        mode.init()
        doubled=apply(double, 3)
    end
    function _update() printh(off_y+scale+doubled) printh(shown) end""")
    assert (g["off_y"], g["scale"], g["doubled"], g["shown"]) == (NUM, NUM, NUM, TRUE)


def test_a_call_through_a_value_during_startup_can_still_read_a_global_first():
    from lbw.lattice import NUM, NIL
    g = global_types("""
    handlers={function() printh(late) end}
    choices={function() some=1 end, function() end}
    function _init()
        handlers[1]()
        late=1
        choices[flr(rnd(2))+1]()
        both=1
    end
    function _update() printh(late+some+both) end""")
    # one of the functions the second call can reach assigns nothing
    assert (g["late"], g["some"], g["both"]) == (NIL | NUM, NIL | NUM, NUM)


def test_a_global_assigned_nil_through_a_call_through_a_value_keeps_nil():
    from lbw.lattice import NUM, NIL
    g = global_types("""
    function clear() level=nil end
    resets={clear}
    function _init()
        level=1
        resets[1]()
    end
    function _update() printh(level) end""")
    assert g["level"] == NIL | NUM


def test_a_call_reached_only_once_a_global_can_be_nil_is_followed():
    from lbw.lattice import NUM, NIL
    g = global_types("""
    function early() printh(x) end
    function _init()
        if not started then f=early end
        f()
        x=1
    end
    function _update() started=true printh(x) end""")
    # f is only set because started starts nil, and then f() reads x before it's assigned
    assert g["x"] == NIL | NUM


def test_a_global_read_first_through_a_value_call_reads_nil(tmp_path, run_cart):
    run = run_cart("""
    function early() printh(x) end
    hooks={}
    if not started then hooks[1]=early end
    hooks[1]()
    x=1
    started=true
    function main() printh(x+1) return 0 end""", tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ["[nil]", "2"]


def test_only_tables_given_as_metatables_define_metamethods():
    found = infer("""
    handlers = {}
    function register(k, f) handlers[k] = f end
    register("hit", function() end)
    ops = {__add = function(a, b) return a end}
    mt = {__eq = function(a, b) return true end}
    setmetatable({}, mt)
    p = {x = 1}
    """)[2]
    # a function stored by computed key in a table no setmetatable sees can't answer a read
    assert found.fields is not None
    assert found.metamethods == frozenset({"__eq"})


def test_a_computed_write_into_a_metatable_can_define_any_metamethod():
    found = infer("""
    mt = {}
    function register(k, f) mt[k] = f end
    register("__index", function() end)
    setmetatable({}, mt)
    """)[2]
    assert found.may_call_index()


def test_setmetatable_through_a_value_makes_every_table_a_possible_metatable():
    found = infer("""
    handlers = {}
    function register(k, f) handlers[k] = f end
    register("__index", function() end)
    local set = setmetatable
    set({}, handlers)
    """)[2]
    assert found.may_call_index()


def test_a_computed_key_reads_what_keys_of_its_kinds_can_hold():
    from lbw.lattice import NUM, NIL, STR
    t = local_types("""
    function f(s, n, any)
        local list = {"a", "b"}
        local k = "x" .. s
        lookup[k] = 5
        local by_name = lookup[k]
        local by_index = list[flr(n)]
        local unknown = lookup[any]
    end
    lookup = {}
    f("a", 1, {})
    f("b", 2, true)""", Callers.SOLVED)
    assert t["by_name"] == NIL | NUM
    assert t["by_index"] == NIL | STR
    # lookup only ever gets string keys, so a table or a boolean finds nothing
    assert t["unknown"] == NIL


def test_pairs_and_ipairs_give_the_keys_and_values_the_table_was_written_with():
    from lbw.lattice import NUM, STR, TAB, TRUE, NIL, ANY
    t = local_types("""
    function f(unknown)
        local list = {"a", "b"}
        for i, v in ipairs(list) do end
        local objs = {x = 1, y = 2}
        objs[3] = "s"
        objs[list] = true
        for k, o in pairs(objs) do end
        for uk, uv in pairs(unknown) do end
    end
    function _update() f({}) end""")
    assert (t["i"], t["v"]) == (NUM, STR)
    assert t["k"] == NUM | STR | TAB
    assert t["o"] == NUM | STR | TRUE
    assert (t["uk"], t["uv"]) == (ANY & ~NIL, ANY & ~NIL)


def test_summaries_drop_what_only_passes_before_a_shape_was_known_saw():
    from lbw.lattice import NUM
    params, _, _ = summaries("""
    p = {x = 1}
    function show(v) return v end
    function _update() show(p.x) end
    """)
    # until p's shape is known, p.x reads as any x, which could be nil
    assert params["show"] == [NUM]


def test_summaries_inferred_with_effects_keep_globals_across_calls_that_cant_write_them():
    from lbw.lattice import Body, NUM
    _, _, found, known, _ = infer("""
    function fmt(t) return t end
    function show(a, c) return c end
    function _draw()
        col = 6
        show(fmt(1), col)
    end""")
    # without effects, fmt could have changed col, which reads as nil before anything assigns it
    assert found.functions[known["show"].index].parameters(Body.GENERIC).types[1] == NUM


def test_the_falsy_side_of_and_brings_no_shape():
    func, analysis, _ = analysis_of_first("""
    function f(c)
        local v = c and {x = 1} or {x = 2}
        local n = v.x
    end""")
    owner = next(op.owner for op in analysis.operations if isinstance(op, ir.LoadIndex))
    shapes = analysis.shape(owner)
    assert not shapes.unknown and len(shapes.sites) == 2



def test_a_field_of_tables_of_several_shapes_holds_what_those_shapes_put_there():
    from lbw.lattice import NUM, NIL, STR
    t = local_types("""
    function f(c)
        local v = c and {x = 1} or {y = "a", x = 2}
        local n = v.x
        local s = v.y
    end
    other = {x = "elsewhere"}
    function _update() f(true) f(false) end""")
    assert t["n"] == NUM
    # not every shape has y, so it reads like any y
    assert t["s"] == NIL | STR


def test_a_write_through_a_table_of_known_shape_reaches_only_that_shape():
    from lbw.lattice import NUM, STR
    t = local_types("""
    function f()
        local a = {x = 1}
        local b = {x = 2}
        set_x(a, "s")
        local from_a = a.x
        local from_b = b.x
    end
    function set_x(v, s) v.x = s end
    function _update() f() end""")
    assert t["from_a"] == NUM | STR
    assert t["from_b"] == NUM


def test_a_start_order_kept_across_rounds_sums_up_a_cycle_again_once_calls_enter_it_elsewhere():
    from test_lbw_valueflow import solving
    tree = parse('''
    function a() y = 1 if x then b() end end
    function b() a() print(y) end
    local h = hook
    h()
    a()
    ''')
    res = resolve(tree)
    arguments = solving(tree, res)
    functions, facts = arguments[1], arguments[4]
    hook = next(op for block in functions[res.main.index].blocks for op in block.operations
                if isinstance(op, ir.Call) and isinstance(op.target, ir.Indirect))
    b = next(info.index for info in res.functions.values() if info.node is not None and info.node.name == "b")
    callees, handled = defaultdict(valueflow.Reached), defaultdict(valueflow.Reached)
    kept = valueflow._start_order(res, functions, facts, frozenset(), False, callees, handled)
    assert "y" in kept.initialized(res.main.index, None, lambda fid, op: frozenset())
    # entered at a, b found a still being followed and so assigns nothing; entered at b, it assigns y through a
    callees[res.main.index, hook.result].apart.add(Fn(b))
    again = kept.initialized(res.main.index, None, lambda fid, op: frozenset())
    fresh = valueflow._start_order(res, functions, facts, frozenset(), False, callees, handled)
    assert again == fresh.initialized(res.main.index, None, lambda fid, op: frozenset())
    assert "y" in again
