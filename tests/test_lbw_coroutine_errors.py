"""An error inside a coroutine ends the coroutine, as pico-8's coresume catches it: whatever the frames it leaves
held is released, so the live objects afterwards are those from before."""
import pytest

from lbw.c import KindChecks

MODES = pytest.mark.parametrize("kind_checks", [KindChecks.CHECKED, KindChecks.TRUSTED], ids=["checked", "trusted"])

HELPERS = """
function nothing() end

-- frames that can't suspend, holding tables, strings, captured locals and a string being built
function deep(n)
    local t = {n, {n}}
    local name = "deep" .. n
    local built = ""
    for i = 1, n do built ..= i end
    local count = 0
    local bump = function() count += 1 end
    bump()
    if n == 0 then
        return t[1] + nothing()
    end
    return deep(n - 1), name, bump, built
end

function many() return {1}, {2}, {3}, "x" .. flr(rnd(0)) end
function fails(...) local t = {...} return #t + nothing() end
-- the results of many() are expanded into the arguments of fails when it errors
function expanding() local got = fails(many()) return got end

function waits(...)
    local kept = {...}
    yield(#kept)
    return kept[1] + nothing()
end

obj = {}
function obj:boom(t) return t.x.y end

meta = {
    __index = function(t, k) return nothing() + #k end,
    __add = function(a, b) return {} .. "x" end,
    __concat = function(a, b) return #nothing() end,
    __call = function(self, ...) local all = {...} return all[1] + nothing() end,
    __eq = function(a, b) return nothing() < 1 end,
}
"""

SCENARIOS = {
    "frames that can't suspend": "deep(4)",
    "an expansion in flight": "expanding()",
    "a resumable frame keeping an expansion across a yield": "local x = {waits(many())} return x",
    "first arguments": "return nothing() + 1",
    "an __index function": "local t = setmetatable({}, meta) return t.key",
    "an __add": "local t = setmetatable({}, meta) return t + {}",
    "a __concat with its accumulator": "local t = setmetatable({}, meta) return 'a' .. t .. 'b' .. {}",
    "a __call with more arguments than fit inline": "local t = setmetatable({}, meta) return t({}, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11)",
    "an __eq in del": "local a, b = setmetatable({}, meta), setmetatable({}, meta) del({a, {}}, b)",
    "an __eq in count": "local a, b = setmetatable({}, meta), setmetatable({}, meta) return count({a, a}, b)",
    "a foreach callback": "foreach({{}, {}, {}}, function(v) local w = {v} if #w == 1 then nothing()() end end)",
    "a tail call": "local t = {} return fails(t, 'x' .. flr(rnd(0)))",
    "a method": "local t = {x = {}} return obj:boom({})",
    "a coroutine it resumed failing first": """
        local inner = cocreate(function(t) local held = {t} yield() return held.x.y end)
        coresume(inner, {})
        local ok, message = coresume(inner)
        return #message + nothing()""",
}


@MODES
@pytest.mark.parametrize("scenario", SCENARIOS)
def test_an_error_in_a_coroutine_releases_what_its_frames_held(tmp_path, run_cart, kind_checks, scenario):
    source = HELPERS + f"""
    function body(a, b)
        {SCENARIOS[scenario]}
    end
    function run()
        local co = cocreate(body)
        local ok, message = coresume(co, {{}}, "a" .. flr(rnd(0)))
        if costatus(co) == "suspended" then ok, message = coresume(co) end
        printh(tostr(ok) .. " " .. costatus(co) .. " " .. type(message))
    end
    function main()
        run()
        local before = __internal_debug_objects_used()
        run()
        printh(__internal_debug_objects_used() - before)
        return 0
    end
    """
    run = run_cart(source, tmp_path, kind_checks=kind_checks)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ["false dead string"] * 2 + ["0"]


@MODES
def test_an_error_outside_any_coroutine_still_stops_the_cart(tmp_path, run_cart, kind_checks):
    source = """
    function boom() return {} .. "x" end
    function main()
        local co = cocreate(function() yield() boom() end)
        coresume(co)
        boom()
        printh("unreached")
        return 0
    end
    """
    run = run_cart(source, tmp_path, kind_checks=kind_checks)
    assert run.returncode != 0
    assert run.stdout == "runtime error: attempt to concatenate a table value\n"
