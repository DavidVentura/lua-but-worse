-- objects whose missing fields fall back to the globals, and whose G_ fields are the globals themselves
env_mt = {
	__index = _ENV,
	__newindex = function(t, k, v)
		rawset(sub(k, 1, 2) == "G_" and _ENV or t, k, v)
	end
}

G_count = 1

function bump(_ENV)
	G_count += 1
	own = G_count * 10
end

function main()
	local o = setmetatable({}, env_mt)
	bump(o)
	printh(G_count)
	printh(o.G_count)
	printh(rawget(o, "G_count"))
	printh(o.own)
	printh(rawget(o, "own"))
	printh(own)
	-- raw access of _ENV is of the globals
	rawset(_ENV, "G_count", 7)
	printh(G_count)
	printh(rawget(_ENV, "G_count"))
	printh(o.G_count)
	rawset(_ENV, "fresh", "f")
	printh(fresh)
	printh(rawget(_ENV, "fresh"))
	return 0
end
