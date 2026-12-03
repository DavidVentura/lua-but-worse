"""Runtime errors worded as pico-8 0.2.7 words them, for the cases a cart can reach."""
import pytest

from test_lbw_cases import run_cart


@pytest.mark.parametrize("body,message", [
    ("a={} b={} setmetatable(a,{__index=b}) setmetatable(b,{__index=a}) return a.x", "loop in gettable"),
    ("a={} b={} setmetatable(a,{__newindex=b}) setmetatable(b,{__newindex=a}) a.x=1", "loop in settable"),
    ("local t = true return t & 1", "attempt to perform arithmetic on a boolean value"),
    ('local s = "x" return s | 1', "attempt to perform arithmetic on a string value"),
    ("local t = true return -t", "attempt to perform arithmetic on a boolean value"),
    ("local t = true for i = t, 2 do end", "'for' initial value must be a number"),
    ('local s = "x" for i = 1, s do end', "'for' limit must be a number"),
    ("local t = {} for i = 1, 2, t do end", "'for' step must be a number"),
    ("local t = {5} add(t, 1, 3)", "position out of bounds"),
    ('local t = {5} add(t, 1, "x")', "position out of bounds"),
])
def test_errors_read_as_pico8s(tmp_path, body, message):
    run = run_cart(f"function main() {body} end", tmp_path)
    assert run.returncode != 0
    assert run.stdout == f"runtime error: {message}\n"
