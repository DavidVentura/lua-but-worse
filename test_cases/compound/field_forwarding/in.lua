function set(t, v) t.x = v end
function fresh() return {x = 100} end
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
    return 0
end
