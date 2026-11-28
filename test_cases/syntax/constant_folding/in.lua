function main()
	-- each folded expression is printed next to the same operation done at runtime
	local one = 1
	local two = 2
	local seven = 7
	local zero = 0
	printh(1 / 3)
	printh(one / 3)
	printh(-1 / 3)
	printh(-one / 3)
	printh(32767 + 1)
	printh(32767 + one)
	printh(200 * 200)
	printh(200 * (two * 100))
	printh(7 % 5)
	printh(seven % 5)
	printh(11 \ 5)
	printh((seven + 4) \ 5)
	printh(1 / 0)
	printh(one / zero)
	printh(0.1 + 0.2)
	printh(0.1 + 0.2 * one)
	printh(-(1.5 * 3) - 0x.8)
	printh(-(1.5 * (one * 3)) - 0x.8)
	printh(3 < 4)
	printh(3 < 4 * one)
	printh(-0.5 >= 0)
	printh(-0.5 >= zero)
	printh(1 / 2 == 0x.8)
	printh(one / 2 == 0x.8)
	return 0
end
