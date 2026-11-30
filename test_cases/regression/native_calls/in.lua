function length(x, y)
	return sqrt(x * x + y * y)
end

function fact(n)
	if n <= 1 then return 1 end
	return n * fact(n - 1)
end

function pair()
	return 2, 3
end

function optional(x)
	return abs(x)
end

function take(item)
	shared = nil
	return item.value + 1
end

function replace(x)
	x = "later"
	return #x
end

function install(item)
	reader = function() return item.value end
	return 1
end

function main()
	printh(length(3, 4))
	printh(fact(5))
	printh(sin(0.25))
	printh(cos(0))
	printh(flr(1.75) + ceil(1.25))
	printh(band(7, pair()))
	printh(sqrt("9"))
	printh(optional())
	local x = 1
	local function bump() x += 1 return x end
	printh(length(x, bump()))
	printh(x)
	shared = {value = 5}
	printh(take(shared))
	printh(replace(3))
	printh(install({value = 7}))
	printh(reader())
	return 0
end
