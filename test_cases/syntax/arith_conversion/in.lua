function main()
	local s = "10"
	-- a string converts in arithmetic
	printh(s + 1)
	printh(-s)
	local maybe = nil
	if s then maybe = 2 end
	-- nil or a number: a number here
	printh(maybe * 3)
	local t = {x = 4}
	printh(t.x + maybe)
	return 0
end
