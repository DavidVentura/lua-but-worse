function show(...)
	local s = ""
	for i = 1, select("#", ...) do s = s .. tostr((select(i, ...))) .. "|" end
	printh(s)
end

function nothing() end

-- a function that holds tables, strings and a captured local when its error stops it
function deep(n)
	local t = {n, {n}}
	local name = "deep" .. n
	local count = 0
	local bump = function() count += 1 end
	bump()
	if n == 0 then
		return t[1] + nothing()
	end
	return deep(n - 1), name, bump
end

function waits(n)
	local kept = {n}
	yield(n)
	return kept[1] + nothing()
end

function main()
	-- an error after a yield: the coroutine dies, and resuming it again says so
	local co = cocreate(function(a)
		local b = yield(a + 1)
		local s = "held" .. b
		return deep(3)
	end)
	show(coresume(co, 1))
	show(costatus(co))
	show(coresume(co, 2))
	show(costatus(co))
	show(coresume(co))
	show(costatus(co))

	-- an error in a resumable function the body called, which suspended once first
	local co2 = cocreate(function() local x = {waits(5)} return x end)
	show(coresume(co2))
	show(coresume(co2))
	show(costatus(co2))

	-- an error calling, indexing, comparing, concatenating and taking a length
	show(coresume(cocreate(function() nothing()() end)))
	show(coresume(cocreate(function() return nothing().x end)))
	show(coresume(cocreate(function() return 1 < "x" end)))
	show(coresume(cocreate(function() return "a" .. {} end)))
	show(coresume(cocreate(function() return #nothing() end)))

	-- asserts
	show(coresume(cocreate(function() assert(false) end)))
	show(coresume(cocreate(function() assert(nil, "custom") end)))
	show(coresume(cocreate(function() assert(1 == 2, 42) end)))
	show(coresume(cocreate(function() assert(false, {}) end)))
	show(coresume(cocreate(function() return assert(1, 2, 3) end)))

	-- an error in a metamethod, a foreach callback and a __concat the coroutine reached
	local mt = {__index = function(t, k) return nothing() + #k end, __add = function(a, b) return {} .. "x" end,
		__concat = function(a, b) return #nothing() end}
	show(coresume(cocreate(function() local t = setmetatable({}, mt) return t.q end)))
	show(coresume(cocreate(function() local t = setmetatable({}, mt) return t + 1 end)))
	show(coresume(cocreate(function() local t = setmetatable({}, mt) return "a" .. t .. "b" end)))
	show(coresume(cocreate(function() foreach({1, 2, 3}, function(v) if v == 2 then nothing()() end end) end)))

	-- an error in a coroutine the coroutine resumed: only the inner one dies
	local outer
	local inner = cocreate(function()
		show("inner sees", costatus(outer))
		yield(5)
		return nothing() + 1
	end)
	outer = cocreate(function()
		show("o1", coresume(inner))
		show("o2", coresume(inner))
		show("o3", costatus(inner))
		yield(7)
		return {} .. "x"
	end)
	show(coresume(outer))
	show(costatus(outer), costatus(inner))
	show(coresume(outer))
	show(costatus(outer))
	return 0
end
