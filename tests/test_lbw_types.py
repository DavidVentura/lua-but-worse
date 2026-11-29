from lbw.types import TypeAnalysis
from lbw.parser import parse
from lbw.resolve import resolve


def numeric_names(src: str) -> set[str]:
    tree = parse(src)
    res = resolve(tree)
    func = res.main.children[0]
    analysis = TypeAnalysis(res, is_builtin=lambda name: True)
    numeric = analysis.analyze(func.node.body, lambda s: res.declarations[id(s)], func.params).numeric_vars()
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
    end""") == {"a", "b", "c", "i", "d"}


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
    tree = parse(src)
    res = resolve(tree)
    func = res.main.children[0]
    analysis = TypeAnalysis(res, is_builtin=lambda name: True).analyze(
        func.node.body, lambda s: res.declarations[id(s)], func.params)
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
    tree = parse("""
    function f(c)
        local done = false
        if c then done = true end
        local n = 0
        local m = c and 1
        local s = "a"
    end""")
    res = resolve(tree)
    func = res.main.children[0]
    analysis = TypeAnalysis(res, is_builtin=lambda name: True).analyze(
        func.node.body, lambda s: res.declarations[id(s)], func.params)
    scalar = {v.name for v in func.locals if id(v) in analysis.scalar_vars()}
    # n is a number, which numeric locals already cover; s holds a string reference
    assert scalar == {"done", "m"}
