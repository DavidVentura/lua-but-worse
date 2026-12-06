function show(...)
	local s = select('#', ...) .. ":"
	for i = 1, select('#', ...) do
		s = s .. " " .. tostr((select(i, ...)))
	end
	return s
end

-- yields with what the caller passed, and calls on a function that yields with its own varargs
function relay(...)
	local a = ...
	local got = yield("relay", a)
	local t = {0, ...}
	return #t, got
end

function gen(...)
	printh("n " .. select('#', ...))
	for i = 1, select('#', ...) do
		yield((select(i, ...)))
	end
	local t = {...}
	local u = {"p", ...}
	printh("t " .. #t .. " u " .. #u)
	yield(...)
	printh("relay " .. show(relay(...)))
	return select('#', ...), ...
end

function drive(f, ...)
	local co = cocreate(f)
	local r = {coresume(co, ...)}
	while costatus(co) ~= "dead" do
		printh(show(unpack(r)))
		r = {coresume(co, "x")}
	end
	printh("end " .. show(unpack(r)))
end

function main()
	drive(gen)
	drive(gen, 1)
	drive(gen, 1, 2, 3)
	drive(gen, "a", "b", "c", "d", "e", "f", "g", "h", "i", "j")
	-- a trailing nil counts
	local co = cocreate(function(...)
		yield(select('#', ...))
		yield(select('#', ...), select(2, ...))
	end)
	printh(show(coresume(co, 1, nil)))
	printh(show(coresume(co)))
	-- two coroutines of one function, resumed in turn, keep their own varargs
	local c1, c2 = cocreate(gen), cocreate(gen)
	printh(show(coresume(c1, 7, 8, 9)))
	printh(show(coresume(c2, 4)))
	for i = 1, 3 do
		printh(show(coresume(c1)))
		printh(show(coresume(c2)))
	end
	printh(show(coresume(c1)))
	printh(show(coresume(c1)))
	printh(costatus(c1) .. " " .. costatus(c2))
	-- a coroutine dropped while suspended lets go of its varargs
	local dropped = cocreate(gen)
	coresume(dropped, {}, "s" .. 1, {})
	dropped = nil
	return 0
end
