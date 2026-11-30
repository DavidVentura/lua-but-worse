function main()
	srand(1)
	local p = {x = rnd(128), y = rnd(128)}
	printh(p.x >= 0 and p.x < 128)
	printh(flr(rnd(1)))
	printh(rnd({7}))
	-- nothing to pick from an empty table
	printh(rnd({}))
	return 0
end
