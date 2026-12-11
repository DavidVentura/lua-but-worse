-- pico-8's hidden header copies sub, time, rand and others into locals of the main chunk before the cart runs, so
-- storing into their globals leaves the cart's calls with the builtins
local function replaced() return "replaced" end
_ENV["sub"] = replaced
printh(sub("abc", 2))
local k = "su" .. "b"
_ENV[k] = replaced
printh(sub("abc", 3))
printh(_ENV.sub("abc", 2))
-- t is no header local, but time and tonum are
_ENV.t = function() return "t replaced" end
_ENV.time = function() return "time replaced" end
_ENV.tonum = function() return "tonum replaced" end
-- rand is a header local holding nil, as there is no global rand when the cart starts
_ENV.rand = 1
printh(rand)

function main()
	printh(sub("xyz", 2))
	printh(t())
	printh(time ~= _ENV.time)
	printh(_ENV.time())
	printh(tonum("5"))
	printh(_ENV.tonum("5"))
end
