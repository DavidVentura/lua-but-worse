-- a metamethod handler that drops its own metatable, the only reference to it, must survive until it returns
function main()
  local t = {}
  local label = sub("xcalled", 2)
  setmetatable(t, {__call = function(self, n)
    setmetatable(self, nil)
    local junk = {}
    for i = 1, 50 do junk[i] = {i} end
    return label .. n
  end})
  printh(t(1))
  local u = {}
  local stored = sub("xstored", 2)
  setmetatable(u, {__newindex = function(self, k, v)
    setmetatable(self, nil)
    local junk = {}
    for i = 1, 50 do junk[i] = {i} end
    rawset(self, k, stored .. v)
  end})
  u.x = 2
  printh(u.x)
  return 0
end
