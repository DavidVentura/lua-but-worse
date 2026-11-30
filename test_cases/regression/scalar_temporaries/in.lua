holder = {}

function clear()
	holder.item = nil
	return 2
end

function use(item, n)
	return item.value + n
end

function seven()
	yield(3)
	return 7
end

function worker()
	local value = seven()
	local magnitude = abs(-value)
	return magnitude + 1
end

function combine(a, b)
	return a * 10 + b
end

function main()
	holder.item = {value = 5}
	printh(use(holder.item, clear()))
	holder.item = {value = "kept" .. 1}
	local meta = {__add = function(a, b) holder.item = nil return 2 end}
	local obj = setmetatable({}, meta)
	printh(holder.item.value .. (obj + obj))
	local values = {10, 20}
	printh(#values + band(abs(-3), 7))
	printh(flr(3.5), scalar_missing())
	local co = cocreate(worker)
	local ok, value = coresume(co)
	printh(value)
	ok, value = coresume(co)
	printh(value)
	printh(combine(abs(-1), abs(-2)))
	printh(combine(abs(-3), abs(-4)))
	return 0
end

function scalar_missing()
	return nil
end
