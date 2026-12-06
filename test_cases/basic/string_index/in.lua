-- pico-8 0.2.5d and later: a position is rounded down and counts from the end when negative, a string spelling a
-- number is one, and one past either end gives nil; the output is pico-8 0.2.7's
function main()
	local s = "pico"
	printh(s[1] .. s[4])
	printh(s[5] == nil)
	printh(s.len == nil)
	local n = 0
	for i = 1, #s do
		if s[i] >= "j" then n += 1 end
	end
	printh(n)
	printh(s[2.9] .. s[-1] .. s[-4] .. s[-0.5])
	printh(tostr(s[0]) .. " " .. tostr(s[-5]) .. " " .. tostr(s[99]) .. " " .. tostr(s[-99]))
	local keys = {"2", " 3 ", "0x4", "-1", "1e1", "2x", "", true}
	for k in all(keys) do printh(tostr(s[k])) end
	local count = 0
	local function walk(i)
		if s[i] == nil then return end
		count += 1
		return walk(i + 1)
	end
	walk(1)
	printh(count)
	return 0
end
