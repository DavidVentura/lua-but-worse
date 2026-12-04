function set(t, v) t.x = v end
function fresh() return {x = 100} end
function set_global_x(v) g.x = v end
function set_child_x(t, v) t.child.x = v end
function wrap_and_set(old) local t = {child = old} set_child_x(t, 9) end
function nest(deeper)
    local t = {x = 1}
    if deeper then last = t nest(false) else last.x = 99 end
    return t.x
end
function own(deeper)
    local t = {x = 1}
    if deeper then own(false) end
    t.x += 1
    return t.x
end
function aliased(p) local a = p.x set_global_x(a + 1) return p.x end
function main()
    -- another local holding the same table
    local p = {x = 1, y = 2}
    local q = p
    q.x = 5
    printh(p.x)
    -- a global holding it
    g = p
    g.x = 6
    printh(p.x)
    -- a call writing it
    set(p, 7)
    printh(p.x)
    -- a call building its own tables leaves it alone
    local f = fresh()
    printh(p.x + f.x)
    -- a field read twice, and read after a write
    local a = p.x * cos(0.25) + p.x
    p.y = a
    printh(p.y)
    -- a closure sharing the local
    local r = {x = 1}
    local swap = function() r = {x = 2} end
    swap()
    printh(r.x)
    -- a metatable answering absent fields
    local base = {z = 3}
    local m = setmetatable({}, {__index = base})
    printh(m.z)
    base.z = 4
    printh(m.z)
    -- each pass through a loop builds another table
    local total = 0
    for i = 1, 3 do
        local t = {x = i}
        total += t.x
        t.x = 10
        total += t.x
    end
    printh(total)
    -- a field of a field
    local outer = {inner = {x = 1}}
    local inner = outer.inner
    outer.inner.x = 8
    printh(inner.x)
    -- a parameter that a global also holds
    g = {x = 1}
    printh(aliased(g))
    -- add changes the elements, rawset the key it names
    local arr = {x = 1}
    local before = arr[1]
    add(arr, 7)
    printh(arr.x + arr[1])
    rawset(arr, "x", 3)
    printh(arr.x)
    local k = "x"
    rawset(arr, k, 4)
    printh(arr.x)
    printh(before == nil)
    -- a callee writes a table it reaches through a field of one it builds
    local old = {x = 1}
    printh(old.x)
    wrap_and_set(old)
    printh(old.x)
    -- a recursive call writes the caller's table through a global, or only its own
    printh(nest(true))
    printh(own(true))
    -- a closure writes a captured table
    local c = {x = 1}
    local bump = function() c.x += 1 end
    local was = c.x
    bump()
    printh(was + c.x)
    -- a call through a value, and a method
    local o = {x = 1, move = function(self) self.x += 10 end}
    local q = {x = 2}
    local poke = function(t) t.x = 50 end
    local seen = o.x
    poke(q)
    printh(seen + o.x)
    poke(o)
    printh(o.x)
    o:move()
    printh(o.x)
    return 0
end
