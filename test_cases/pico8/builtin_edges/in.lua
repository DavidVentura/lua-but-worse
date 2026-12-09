function show(...)
	local s = select('#', ...) .. ":"
	for i = 1, select('#', ...) do
		s = s .. " " .. tostr((select(i, ...)), true)
	end
	return s
end

function returning(...)
	local values = pack(...)
	return cocreate(function() return unpack(values, 1, values.n) end)
end

function main()
	-- coresume hands a coroutine's results back to the border # finds in them
	for values in all({{1, nil, 3, nil}, {nil, nil, 3}, {1, 2, nil}, {nil}, {1, nil, nil, 4}}) do
		printh(show(coresume(returning(unpack(values, 1, 4)))))
	end
	-- tonum's flags: hex, bits of a whole number, and 0 for text that isn't one
	for text in all({"12", "-12", "ff", "1.8", "zz", "", "0x10", "12x4"}) do
		printh(text .. " " .. show(tonum(text)) .. " " .. show(tonum(text, 1)) .. " " .. show(tonum(text, 2))
			.. " " .. show(tonum(text, 3)) .. " " .. show(tonum(text, 4)) .. " " .. show(tonum(text, 5)))
	end
	printh(show(tonum(5, 4)) .. " " .. show(tonum(true, 4)) .. " " .. show(tonum(nil, 4)) .. " " .. show(tonum({}, 4))
		.. " " .. show(tonum("7", true)) .. " " .. show(tonum("7", "x")))
	-- unpack's bounds: nil is the default, numeric text and fractions are whole numbers
	local t = {10, 20, 30, 40}
	printh(show(unpack(t, nil, 2)) .. " " .. show(unpack(t, "2", "3")) .. " " .. show(unpack(t, 1.5, 2.9)))
	-- the table functions give nothing for what isn't a table
	for v in all({1, "s", true}) do
		printh(show(add(v, 1)) .. " " .. show(del(v, 1)) .. " " .. show(deli(v, 1)) .. " " .. show(count(v)))
	end
	printh(show(add(nil, 1)) .. " " .. show(count()) .. " " .. show(count({1, 2})) .. " " .. show(count({1, 2, 1}, 1)))
	-- with nothing passed, type gives nothing
	printh(show(type()) .. " " .. show(type(nil)) .. " " .. show(type(1)))
	local none = type()
	printh(tostr(none == nil) .. " " .. tostr(type() == nil))
end
