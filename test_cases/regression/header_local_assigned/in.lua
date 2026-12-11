-- assigning a header local by name assigns the local every function of the cart reads, and leaves the global
local function g() return sub("abc", 2) end
sub = function(s, i) return "mine" end
printh(sub("abc", 2))
printh(g())
printh(_ENV.sub("abc", 2))
printh(rand)
rand = 3
printh(rand)
function main() printh(g()) end
