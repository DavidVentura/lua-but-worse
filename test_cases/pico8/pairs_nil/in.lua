-- the table is nil on some calls only, so the loop runs the iterator pairs() returns
function count(t)
	local n = 0
	for k, v in pairs(t) do
		n += 1
	end
	return n
end

-- the table is always nil, so the compiler knows the loop can only end
function nothing(extra)
	for k, v in pairs(extra) do
		printh("never")
	end
	return "done"
end

function main()
	printh(count({1, 2, x = 3}))
	printh(count(nil))
	printh(nothing())
	local f, s, c = pairs(nil)
	printh(type(f))
	printh(f == next)
	printh(select("#", f(s, c)))
	printh(s)
	printh(c)
end
