"""Runtime errors worded as pico-8 0.2.7 words them, for the cases a cart can reach."""
import pytest


@pytest.mark.parametrize("body,message", [
    ("a={} b={} setmetatable(a,{__index=b}) setmetatable(b,{__index=a}) return a.x", "loop in gettable"),
    ("a={} b={} setmetatable(a,{__newindex=b}) setmetatable(b,{__newindex=a}) a.x=1", "loop in settable"),
    ("local t = true return t & 1", "attempt to perform arithmetic on a boolean value"),
    ('local s = "x" return s | 1', "attempt to perform arithmetic on a string value"),
    ("local t = true return -t", "attempt to perform arithmetic on a boolean value"),
    ("local t = true for i = t, 2 do end", "'for' initial value must be a number"),
    ('local s = "x" for i = 1, s do end', "'for' limit must be a number"),
    ("local t = {} for i = 1, 2, t do end", "'for' step must be a number"),
    ("local t = setmetatable({}, {__metatable = false}) setmetatable(t, nil)", "cannot change a protected metatable"),
    ("local t = {5} add(t, 1, 3)", "position out of bounds"),
    ('local t = {5} add(t, 1, "x")', "position out of bounds"),
    ("local t = true return select(t, 1)", "bad argument #1 to 'select' (number expected, got boolean)"),
    ('local s = "x" return unpack({1}, s)', "bad argument #0 to 'unpack' (number expected, got string)"),
    ("local t = true return unpack({1}, 1, t)", "bad argument #0 to 'unpack' (number expected, got boolean)"),
    ('local t = setmetatable({}, {__concat = function() return "x" end}) local n = nil return t .. "a" .. n',
     "attempt to concatenate a nil value"),
])
def test_errors_read_as_pico8s(tmp_path, body, message, run_cart):
    run = run_cart(f"function main() {body} end", tmp_path)
    assert run.returncode != 0
    assert run.stdout == f"runtime error: {message}\n"


def test_a_console_number_that_is_neither_a_number_nor_its_text_reads_as_0(tmp_path, run_cart):
    run = run_cart('function main() local t = true printh(ord(chr(t))..ord(chr({}))..ord(chr("65"))) return 0 end', tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout == "0065\n"
