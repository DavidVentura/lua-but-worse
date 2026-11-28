function main()
	local out = {}
	local items = {1, 2}
	-- `out` is only used by the inner closure; the middle one must still capture it to pass it down
	foreach(items, function(a)
		foreach(items, function(b)
			add(out, a * 10 + b)
		end)
	end)
	printh(#out)
	printh(out[1])
	printh(out[4])
	return 0
end
