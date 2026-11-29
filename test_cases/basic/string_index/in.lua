function main()
	local s = "pico"
	printh(s[1] .. s[4])
	printh(s[5] == "")
	printh(s.len == nil)
	local n = 0
	for i = 1, #s do
		if s[i] >= "j" then n += 1 end
	end
	printh(n)
	return 0
end
