count = 0

-- writes through the _ENV in effect when it runs, whatever table that is
function set_all(names, values)
	for i, name in ipairs(split(names)) do
		_ENV[name] = values[i]
	end
end

-- an object built by swapping the global _ENV for a table that falls back to the globals
function make(list, x, y)
	count += 1
	local saved = _ENV
	_ENV = setmetatable({}, {__index = _ENV})
	set_all("id,x,y,area", {count, x, y, function(_ENV) return x * y end})
	local made = _ENV
	_ENV = saved
	return add(list, made)
end

function main()
	local list = {}
	make(list, 2, 3)
	local o = make(list, 4, 5)
	printh(o.id .. " " .. o.x .. " " .. o.y .. " " .. o:area())
	printh(tostr(x) .. " " .. count .. " " .. #list .. " " .. list[1]:area())
	-- while swapped, a global assigned and read by name is the table's, and a name it lacks is the globals'
	local saved = _ENV
	_ENV = setmetatable({}, {__index = saved})
	shadow = 5
	count = 10
	local inner = _ENV
	printh(shadow .. " " .. count)
	_ENV = saved
	printh(tostr(shadow) .. " " .. count .. " " .. inner.shadow .. " " .. inner.count)
	-- a function defined while swapped is a field of the table, and sees the swapped _ENV when called
	_ENV = setmetatable({label = "inner"}, {__index = saved})
	function describe() return label end
	local swapped = _ENV
	_ENV = saved
	label = "outer"
	printh(tostr(describe) .. " " .. swapped.describe())
	_ENV = swapped
	printh(describe())
	_ENV = saved
	return 0
end
