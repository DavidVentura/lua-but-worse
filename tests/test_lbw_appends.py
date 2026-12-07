import pytest

from conftest import EVALUATOR
from lbw.compile import compile_source

SOURCE = '''
function show(t, n)
    local s = "#" .. #t .. ":"
    for i = 1, n do
        local v = rawget(t, i)
        if type(v) == "table" then v = "{" .. v.x .. "}" end
        s = s .. " " .. tostr(v)
    end
    printh(s)
end
function vec(x) return {x = x} end
function main()
    local z = flr(rnd(1))
    local nums, strs, flags, mixed = {}, {}, {}, {}
    -- globals, which outlive the frame each vec is built in, so they keep table handles
    tabs = {}
    for i = 1, 6 do
        add(nums, i + z)
        add(tabs, vec(i + z))
        add(strs, "s" .. i + z)
        add(flags, i % 2 == z)
        add(mixed, i % 2 == z and i or "o")
    end
    local i = 1
    while i <= 7 + z do
        add(nums, -i)
        add(tabs, vec(-i))
        add(strs, "w" .. i)
        add(flags, i % 3 == z)
        add(mixed, i % 3 == z and {x = i} or i)
        i += 1
    end
    show(nums, 14) show(tabs, 14) show(strs, 14) show(flags, 14) show(mixed, 14)
    -- the value add gives back
    local r = add(tabs, vec(99))
    printh(r.x .. " " .. add(nums, 5 + z) .. " " .. add(strs, "r") .. " " .. tostr(add(flags, z == 0)))
    local maybe = z == 1 and {} or nil
    printh(tostr(add(maybe, 3)) .. " " .. tostr(maybe))
    add(maybe, 4)
    -- nil values add nothing
    local a = {1, 2}
    printh(tostr(add(a, nil)))
    show(a, 3)
    handles = {}
    add(handles, z == 1 and vec(1) or nil)
    add(handles, vec(2))
    add(handles, z == 1 and vec(1) or nil)
    show(handles, 3)
    -- keys after the array in the hash part continue it
    local h = {1, 2}
    h[4 + z] = 4
    h[5 + z] = 5
    add(h, 3)
    add(h, 6)
    show(h, 7)
    -- a hole keeps the length
    local o = {1, 2, 3}
    o[2 + z] = nil
    add(o, 9)
    show(o, 5)
    local th = {vec(1), vec(2), vec(3)}
    th[3 + z] = nil
    add(th, vec(8))
    th[2 + z] = nil
    add(th, vec(9))
    show(th, 5)
    -- add is raw, t[#t+1] isn't
    local log = ""
    local m = setmetatable({}, {__newindex = function(t, k, v) log ..= "ni" .. k .. " " rawset(t, k, v) end})
    add(m, 5 + z)
    add(m, 6 + z)
    m[#m + 1] = 7 + z
    m[#m + 1] = 8 + z
    printh(log)
    show(m, 5)
    local q = setmetatable({}, {__index = function() return 0 end})
    for i = 1, 5 + z do q[#q + 1] = vec(i) end
    add(q, vec(6))
    show(q, 7)
    -- the insert form, a nil position adding at the end
    local ins = {1, 2, 3}
    printh(add(ins, 7 + z, 2 + z))
    add(ins, 8 + z, nil)
    add(ins, 0, 1 + z)
    show(ins, 7)
    -- t[#t+1] and t[i] past the end append
    local at = {}
    ap = {}
    for i = 1, 9 + z do ap[#ap + 1] = vec(i) end
    local j = 1
    while j <= 9 + z do at[j] = j * 2 at[j] = j * 3 j += 1 end
    show(ap, 10) show(at, 10)
    -- a table built in the frame, grown past its storage
    local count = 0
    for k = 1, 3 do
        local local_t = {}
        local n = 1
        while n <= 20 * k + z do add(local_t, n) n += 1 end
        for v in all(local_t) do count += v end
    end
    printh(count)
    return 0
end
'''


# what pico-8 0.2.7 prints for it, but for the keys in the hash part: its # finds the border Lua's tables find, past
# those keys, where the runtime appends at the end of its array part and takes them in after it
EXPECTED = [
    '#13: 1 2 3 4 5 6 -1 -2 -3 -4 -5 -6 -7 [nil]',
    '#13: {1} {2} {3} {4} {5} {6} {-1} {-2} {-3} {-4} {-5} {-6} {-7} [nil]',
    '#13: s1 s2 s3 s4 s5 s6 w1 w2 w3 w4 w5 w6 w7 [nil]',
    '#13: false true false true false true false false true false false true false [nil]',
    '#13: o 2 o 4 o 6 1 2 {3} 4 5 {6} 7 [nil]',
    '99 5 r true',
    ' [nil]',
    '[nil]',
    '#2: 1 2 [nil]',
    '#1: {2} [nil] [nil]',
    '#6: 1 2 3 4 5 6 [nil]',
    '#4: 1 [nil] 3 9 [nil]',
    '#4: {1} [nil] {8} {9} [nil]',
    'ni3 ni4 ',
    '#4: 5 6 7 8 [nil]',
    '#6: {1} {2} {3} {4} {5} {6} [nil]',
    '7',
    '#6: 0 1 7 2 3 8 [nil]',
    '#9: {1} {2} {3} {4} {5} {6} {7} {8} {9} [nil]',
    '#9: 3 6 9 12 15 18 21 24 27 [nil]',
    '2860',
]


def test_add_goes_straight_into_an_array_of_each_kind(tmp_path, run_cart):
    generated = compile_source(EVALUATOR, SOURCE, test_hooks=True)
    for append in ("rt_append_number(", "RT_SLOT_COUNTED_TABLE, ", "RT_SLOT_STRING, ", "rt_append_truth(", "rt_append_boxed("):
        assert append in generated
    run = run_cart(SOURCE, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == EXPECTED


@pytest.mark.parametrize('body', [
    # a table that can be anything but a table, whose add errors as the builtin does
    'local t = z == 0 and {} or 5 add(t, 1)',
    # tables whose arrays keep different kinds
    'local t = z == 0 and {1} or {"a"} add(t, 2)',
])
def test_add_to_what_may_not_keep_one_kind_is_the_builtin(body):
    source = 'function main() local z = flr(rnd(1)) ' + body + ' return 0 end'
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    assert "rt_append_" not in generated and "rt_std_add(" in generated
