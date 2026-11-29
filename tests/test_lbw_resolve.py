import pytest

from lbw import ast
from lbw.parser import parse
from lbw.resolve import GlobalRef, LocalRef, ResolveError, UpvalueRef, is_constant_glyph, resolve


def names(node, out=None):
    """Every ast.Name in the tree, in source order."""
    out = [] if out is None else out
    if isinstance(node, ast.Name):
        out.append(node)
    if isinstance(node, (tuple, list)):
        for x in node:
            names(x, out)
    elif hasattr(node, "__dataclass_fields__"):
        for f in node.__dataclass_fields__:
            names(getattr(node, f), out)
    return out


def bindings(src):
    tree = parse(src)
    res = resolve(tree)
    return res, [(n.name, res.binding(n)) for n in names(tree)]


def kinds(src):
    _, bs = bindings(src)
    return [(n, type(b).__name__[0]) for n, b in bs]


def test_locals_globals_shadowing():
    assert kinds("local a = 1 print(a, b) do local a = 2 print(a) end print(a)") == [
        ("print", "G"), ("a", "L"), ("b", "G"), ("print", "G"), ("a", "L"), ("print", "G"), ("a", "L")]
    res, bs = bindings("local a = 1 do local a = 2 x = a end y = a")
    inner, outer = bs[1][1].var, bs[3][1].var
    assert inner is not outer


def test_local_initializer_sees_outer_binding():
    res, bs = bindings("local x = 1 local x = x + 1 y = x")
    first, second = res.main.locals
    uses = [b.var for n, b in bs if n == "x"]
    assert uses == [first, second]


def test_upvalues_and_boxing():
    src = """
    local copied = 1
    local shared = 2
    function f()
        return copied + shared
    end
    shared = 3
    """
    res, bs = bindings(src)
    f = res.main.children[0]
    copied, shared = (b.var for n, b in bs if n in ("copied", "shared") and isinstance(b, UpvalueRef))
    assert f.upvalues == [copied, shared]
    assert copied.captured and not copied.boxed
    assert shared.captured and shared.boxed


def test_intermediate_functions_forward_upvalues():
    src = """
    local out = {}
    foreach(items, function(a)
        foreach(items, function(b)
            add(out, a + b)
        end)
    end)
    """
    res, _ = bindings(src)
    middle = res.main.children[0]
    inner = middle.children[0]
    out = res.main.locals[0]
    a = middle.params[0]
    assert middle.upvalues == [out]
    assert inner.upvalues == [out, a]


def test_loop_variables_are_fresh_locals_per_loop():
    res, bs = bindings("for i=1,3 do add(fs, function() return i end) end")
    i = [b for n, b in bs if n == "i"][0]
    assert isinstance(i, UpvalueRef) and not i.var.boxed


def test_local_function_can_recurse():
    _, bs = bindings("local function f(n) return f(n-1) end")
    assert isinstance([b for n, b in bs if n == "f"][0], UpvalueRef)


def test_repeat_condition_sees_body_locals():
    assert ("done", "L") in kinds("repeat local done = true until done")


def test_globals_assigned_and_glyph_constants():
    res, _ = bindings("x = btn(⬅) ⬆ = 7")
    assert res.assigned_globals == {"x", "⬆"}
    assert is_constant_glyph(res, "⬅")
    assert not is_constant_glyph(res, "⬆")


def test_goto_resolution():
    res, _ = bindings("for i=1,3 do if i==2 then goto continue end print(i) ::continue:: end")
    assert len(res.goto_targets) == 1
    with pytest.raises(ResolveError, match="no visible label"):
        resolve(parse("goto nowhere"))


def test_break_outside_loop():
    with pytest.raises(ResolveError, match="break"):
        resolve(parse("break"))


def test_vararg_only_in_vararg_functions():
    resolve(parse("function f(...) return ... end"))
    with pytest.raises(ResolveError):
        resolve(parse("function f() return ... end"))
