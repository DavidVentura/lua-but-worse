function main()
	-- keeps more than 32 closures and captured variables alive at once, so both arenas
	-- have to grow while every existing slot is still in use
	local fns = {}
	for i = 1, 40 do
		local captured = i * 2
		add(fns, function() return captured end)
	end
	local sum = 0
	for i = 1, 40 do
		sum += fns[i]()
	end
	printh(sum)
	printh(fns[1]())
	printh(fns[40]())
	return 0
end
