function show(...)
	local s = ""
	for i = 1, select("#", ...) do s = s .. tostr((select(i, ...))) .. "|" end
	printh(s)
end

function id(x)
	return x
end

-- each loop's function is the builtin or another value, so the loop is the builtin's only for the builtin itself
function walk_pairs(start, t)
	local n = 0
	for k, v in id(start)(t) do n += v end
	return n
end

function walk_called(start, t)
	local n = 0
	for k, v in id(start)(t) do n += v end
	return n
end

function walk_ipairs(start, t)
	local n = 0
	for i, v in id(start)(t) do n += i * v end
	return n
end

function walk_all(start, t)
	local n = 0
	for v in id(start)(t) do n += v end
	return n
end

function walk_next(step, t)
	local n = 0
	for k, v in id(step), t do n += v end
	return n
end

function each(f, t)
	local n = 0
	id(f)(t, function(v) n += v end)
	return n
end

function caught(f, ...)
	show(coresume(cocreate(f), ...))
end

-- a cart function is called as the loop's start, whose result the loop then calls
function counting(t)
	local i = 0
	return function()
		i += 1
		if i <= 2 then return i, t[i] end
	end
end

function broken(t)
	return 3, t
end

function main()
	local t = {4, 5, 6}
	local starts = {pairs, 2}
	for i = 1, #starts do caught(walk_pairs, starts[i], t) end
	local starts_i = {ipairs, "x"}
	for i = 1, #starts_i do caught(walk_ipairs, starts_i[i], t) end
	local starts_all = {all, true}
	for i = 1, #starts_all do caught(walk_all, starts_all[i], t) end
	local called = {pairs, counting, broken}
	for i = 1, #called do caught(walk_called, called[i], t) end
	local steps = {next, 7}
	for i = 1, #steps do caught(walk_next, steps[i], t) end
	local eaches = {foreach, 8}
	for i = 1, #eaches do caught(each, eaches[i], t) end
	return 0
end
