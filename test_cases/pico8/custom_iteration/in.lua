-- __pairs and __ipairs give their own iteration, ipairs and inext read raw, and ipairs(nil) runs no iterations,
-- against pico-8 0.2.7's output
g = "before"
function main()
  local t = setmetatable({1, 2}, {__pairs = function(t)
    g = "set by __pairs"
    return function(s, k) if not k then return 9, "x" end end, t, nil
  end})
  local seen = g
  for k, v in pairs(t) do printh("pairs " .. tostr(k) .. " " .. tostr(v)) end
  printh(seen .. " / " .. g)
  local p = setmetatable({}, {__pairs = function(t) return next, {5, 6}, nil, "extra" end})
  printh(select("#", pairs(p)))
  for k, v in pairs(p) do printh("p " .. k .. " " .. v) end
  local u = setmetatable({1}, {__index = function(t, i) printh("index " .. tostr(i)) return i * 10 end})
  for i, v in ipairs(u) do printh("ipairs " .. i .. " " .. tostr(v)) end
  printh("inext " .. tostr(inext(u, 1)))
  local w = setmetatable({1, 2, 3}, {__ipairs = function(t)
    return function(s, i) if i < 2 then return i + 1, "w" .. i end end, t, 0
  end})
  for i, v in ipairs(w) do printh("w " .. i .. " " .. v) end
  local n = 0
  for i, v in ipairs(nil) do n += 1 end
  printh("nil " .. n)
  local copy = {}
  for k, v in pairs(setmetatable({a = 1}, {__pairs = function() return next, {b = "z"}, nil end})) do copy[k] = v end
  printh(tostr(copy.a) .. " " .. tostr(copy.b))
  return 0
end
