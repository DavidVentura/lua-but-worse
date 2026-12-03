from lbw import ir
from lbw.types import TypeAnalysis
from lbw.parser import parse
from lbw.resolve import resolve


def infer(src: str):
    """The whole-cart summaries for src, as the compiler infers them, with every global function's name."""
    from lbw import ast as A
    from lbw.types import escaping_functions, infer_summaries, own_calls
    from lbw.summaries import fixed_builtin_results
    tree = parse(src)
    res = resolve(tree)
    functions, known = [], {}
    for stmt in tree.stmts:
        if isinstance(stmt, A.Assign) and isinstance(stmt.values[0], A.Function):
            known[stmt.targets[0].name] = res.function(stmt.values[0])
    pending = [res.main]
    while pending:
        info = pending.pop()
        functions.append((info, info.node.body if info.node is not None else tree))
        pending.extend(info.children)
    escaping = escaping_functions(res, tree, known, ("_update",), False)
    count = lambda e: fixed_builtin_results(res, e, lambda name: True)
    lowered = ir.lower(res, functions, known, lambda name: True)
    counts = {id(call): count(call) for _, body in functions for call in own_calls(body)}
    found = infer_summaries(res, lowered, known, lambda name: True, escaping, counts, id(res.main), False, known.get("_init"))
    return tree, res, found, known, escaping


def analysis_of_first(src: str) -> tuple:
    """The analysis of src's first function, with nothing assumed about who calls it."""
    _, res, found, known, _ = infer(src)
    func = res.main.children[0]
    analysis = TypeAnalysis(res, lambda name: True, found, known).analyze(
        ir.lower(res, [(func, func.node.body)], known, lambda name: True)[id(func)])
    return func, analysis


def numeric_names(src: str) -> set[str]:
    func, analysis = analysis_of_first(src)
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
    setmetatable({}, mt)""") == {"d"}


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


def local_types(src: str) -> dict[str, int]:
    func, analysis = analysis_of_first(src)
    return {v.name: analysis.var_types[id(v)] for v in func.locals}


def test_and_or_keep_what_each_side_can_give():
    from lbw.types import NUM, NIL, FALSE, TRUE, ANY
    t = local_types("""
    function f(c, x)
        local pick = c and 1 or 2
        local maybe = c and 1
        local fallback = x or 0
        local flag = c == 1
        local unknown = c and x
    end""")
    assert t["pick"] == NUM
    # c's falsy values pass through `and`
    assert t["maybe"] == NIL | FALSE | NUM
    assert t["fallback"] == (ANY & ~(NIL | FALSE)) | NUM
    assert t["flag"] == TRUE | FALSE
    assert t["unknown"] == ANY


def test_scalar_locals_hold_no_references():
    func, analysis = analysis_of_first("""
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
    generic = {n: found.parameters(id(i), Body.GENERIC) for n, i in known.items()}
    return {n: None if p is None else list(p.types) for n, p in generic.items()}, \
        {n: found.results[id(i)] for n, i in known.items()}, escaping


def test_parameters_take_what_every_call_passes():
    from lbw.types import NUM, NIL, ANY, STR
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
    # passed as a value, so anything could call it with anything
    assert "show" in escaping and params["show"] is None
    assert params["sum"] == [NUM, NIL]
    # a trailing call known to give one number passes a number
    assert params["nested"] == [NUM]
    # the engine calls entry points
    assert "_update" in escaping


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
    end""")
    from lbw.types import NUM, NIL, TAB, ANY
    # an empty table gives nil
    assert (t["a"], t["b"], t["c"], t["d"], t["e"]) == (NUM, NUM, NUM, NUM | NIL, ANY)
    assert t["p"] == TAB | NIL


def global_types(src: str) -> dict[str, int]:
    return infer(src)[2].globals


def test_globals_assigned_before_anything_reads_them_are_never_nil():
    from lbw.types import NUM, NIL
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
    from lbw.types import NUM, NIL
    g = global_types("""
    function show() printh(early) end
    show()
    function _init()
        early = 1
        late = 2
    end""")
    assert (g["early"], g["late"]) == (NIL | NUM, NUM)


def test_code_that_cant_be_followed_ends_the_proof():
    from lbw.types import NUM, NIL
    g = global_types("""
    function _init()
        a = 1
        obj:start()
        b = 2
    end""")
    # the method could read b while it's still nil
    assert (g["a"], g["b"]) == (NUM, NIL | NUM)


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
    set({}, {})
    """)[2]
    assert found.may_call_index()


def test_a_computed_key_reads_what_keys_of_its_kinds_can_hold():
    from lbw.types import NUM, NIL, STR, ANY
    t = local_types("""
    function f(s, n, any)
        local list = {"a", "b"}
        local k = "x" .. s
        lookup[k] = 5
        local by_name = lookup[k]
        local by_index = list[flr(n)]
        local unknown = lookup[any]
    end
    lookup = {}""")
    assert t["by_name"] == NIL | NUM
    assert t["by_index"] == NIL | STR
    # a key that could be a table or a boolean reaches writes no summary keeps
    assert t["unknown"] == ANY


def test_pairs_and_ipairs_give_the_keys_and_values_the_table_was_written_with():
    from lbw.types import NUM, STR, TAB, TRUE, NIL, ANY
    t = local_types("""
    function f(unknown)
        local list = {"a", "b"}
        for i, v in ipairs(list) do end
        local objs = {x = 1, y = 2}
        objs[3] = "s"
        objs[list] = true
        for k, o in pairs(objs) do end
        for uk, uv in pairs(unknown) do end
    end""")
    assert (t["i"], t["v"]) == (NUM, STR)
    assert t["k"] == NUM | STR | TAB
    assert t["o"] == NUM | STR | TRUE
    assert (t["uk"], t["uv"]) == (ANY & ~NIL, ANY & ~NIL)


def test_summaries_drop_what_only_passes_before_a_shape_was_known_saw():
    from lbw.types import NUM
    params, _, _ = summaries("""
    p = {x = 1}
    function show(v) return v end
    function _update() show(p.x) end
    """)
    # until p's shape is known, p.x reads as any x, which could be nil
    assert params["show"] == [NUM]


def test_summaries_inferred_with_effects_keep_globals_across_calls_that_cant_write_them():
    from lbw import ast as A
    from lbw.effects import infer_effects
    from lbw.lattice import Body
    from lbw.summaries import fixed_builtin_results
    from lbw.types import NUM, NIL, escaping_functions, infer_summaries, own_calls
    tree = parse("""
    function fmt(t) return t end
    function show(a, c) return c end
    function _draw()
        col = 6
        show(fmt(1), col)
    end""")
    res = resolve(tree)
    known = {s.targets[0].name: res.function(s.values[0]) for s in tree.stmts
             if isinstance(s, A.Assign) and isinstance(s.values[0], A.Function)}
    functions, pending = [], [res.main]
    while pending:
        info = pending.pop()
        functions.append((info, info.node.body if info.node is not None else tree))
        pending.extend(info.children)
    escaping = escaping_functions(res, tree, known, ("_draw",), False)
    lowered = ir.lower(res, functions, known, lambda name: True)
    counts = {id(call): fixed_builtin_results(res, call, lambda name: True) for _, body in functions for call in own_calls(body)}
    infer = lambda effects: infer_summaries(res, lowered, known, lambda name: True, escaping, counts, id(res.main),
                                            False, None, effects=effects)
    wide = infer(None)
    narrow = infer(infer_effects(res, lowered, known, lambda name: True, wide))
    show = id(known["show"])
    # without effects, fmt could have changed col, which reads as nil before anything assigns it
    assert wide.parameters(show, Body.GENERIC).types[1] == NIL | NUM
    assert narrow.parameters(show, Body.GENERIC).types[1] == NUM



def test_the_falsy_side_of_and_brings_no_shape():
    func, analysis = analysis_of_first("""
    function f(c)
        local v = c and {x = 1} or {x = 2}
        local n = v.x
    end""")
    owner = next(op.owner for op in analysis.flow.operations if isinstance(op, ir.LoadIndex))
    shapes = analysis.flow.shape(owner)
    assert not shapes.unknown and len(shapes.sites) == 2



def test_a_field_of_tables_of_several_shapes_holds_what_those_shapes_put_there():
    from lbw.types import NUM, NIL, STR
    t = local_types("""
    function f(c)
        local v = c and {x = 1} or {y = "a", x = 2}
        local n = v.x
        local s = v.y
    end
    other = {x = "elsewhere"}""")
    assert t["n"] == NUM
    # not every shape has y, so it reads like any y
    assert t["s"] == NIL | STR


def test_a_write_through_a_table_of_known_shape_reaches_only_that_shape():
    from lbw.types import NUM, STR
    t = local_types("""
    function f()
        local a = {x = 1}
        local b = {x = 2}
        set_x(a, "s")
        local from_a = a.x
        local from_b = b.x
    end
    function set_x(v, s) v.x = s end""")
    assert t["from_a"] == NUM | STR
    assert t["from_b"] == NUM
