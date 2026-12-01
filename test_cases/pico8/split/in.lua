function main()
	local t = split(123)
	printh(#t .. " " .. type(t[1]) .. " " .. t[1])
	t = split("abc", "")
	printh(#t .. " " .. t[1] .. t[2] .. t[3])
	t = split("1234", 2)
	printh(type(t[1]) .. " " .. t[1] .. " " .. t[2])
	t = split("1,x,3")
	printh(type(t[1]) .. " " .. t[2] .. " " .. type(t[3]))
	t = split("1,2", ",", false)
	printh(type(t[1]))
	-- pieces of a multi-line string start with the line break, which numbers may be surrounded by
	t = split([[
		7,8,
		9]])
	printh(type(t[1]) .. " " .. t[2] + t[3] .. " " .. tonum(" \r\n4\n"))
	printh(tostr(split(nil)) .. " " .. tostr(split(false, ":")) .. " " .. tostr(split({})) .. " " .. #split(""))
	return 0
end
