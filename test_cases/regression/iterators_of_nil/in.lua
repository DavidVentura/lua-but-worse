function show(...)
	local s = ""
	for i = 1, select("#", ...) do s = s .. tostr((select(i, ...))) .. "|" end
	printh(s)
end

-- pico-8 puts where the error happened in front of some messages
function message(m)
	local at = 1
	for i = 1, #m - 1 do
		if sub(m, i, i + 1) == ": " then
			at = i + 2
			break
		end
	end
	return sub(m, at)
end

function caught(f, ...)
	local ok, m = coresume(cocreate(f), ...)
	show(ok, ok and m or message(m))
end

function id(x)
	return x
end

function loops(t)
	local n = 0
	for k, v in pairs(t) do n += 1 end
	for i, v in ipairs(t) do n += 10 end
	return n
end

-- the function pairs and ipairs give for nil, kept and then stepped with or called
function kept(t)
	local n = 0
	local f, s, c = pairs(t)
	for k, v in f, s, c do n += 1 end
	local g, u, d = ipairs(t)
	for i, v in g, u, d do n += 10 end
	return n
end

function called_on(t)
	local f = pairs(nil)
	local g = ipairs(nil)
	show(f(t))
	show(f(t, 1))
	show(g(t, 0))
	show(select("#", f(t)), select("#", g(t, 0)))
end

function main()
	show(loops(nil), loops({4, 5}))
	show(kept(nil), kept({4, 5}))
	show(select("#", pairs(nil)), select("#", ipairs(nil)), select("#", pairs({})), select("#", ipairs({})))
	show(type(pairs(nil)), type(ipairs(nil)))
	called_on(nil)
	called_on({1, 2})
	local f, g = pairs(nil), ipairs(nil)
	show(f == pairs(nil), g == ipairs(nil), f == g, f == next, g == inext, f == all(nil), g == all(nil))
	show(id(pairs)(nil) == f, id(ipairs)(nil) == g)
	for v in all({3, "ab", true}) do
		caught(function() for k, w in pairs(v) do end return "walked" end)
		caught(function() for k, w in ipairs(v) do end return "walked" end)
		caught(function() local h = pairs(v) return "given" end)
		caught(function() local h = ipairs(v) return "given" end)
		caught(function() for k, w in id(pairs)(v) do end return "walked" end)
	end
	return 0
end
