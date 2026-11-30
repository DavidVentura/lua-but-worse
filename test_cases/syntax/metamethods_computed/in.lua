-- the metamethods are only ever named through computed keys
function define(mt, name, f) mt[name] = f end

function main()
	local mt = {}
	define(mt, "__add", function(a, b) return a.v + b.v end)
	define(mt, "__concat", function(a, b) return "cat" end)
	define(mt, "__len", function(a) return 42 end)
	define(mt, "__index", function(t, k) return k .. "!" end)
	local a = setmetatable({v = 1}, mt)
	local b = setmetatable({v = 2}, mt)
	printh(a + b)
	printh(a .. b)
	printh(#a)
	printh(a.missing)
	return 0
end
