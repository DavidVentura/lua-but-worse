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
	return 0
end
