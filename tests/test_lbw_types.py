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
