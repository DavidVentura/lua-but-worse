function main()
	printh("10" + 1)
	printh(2 * "0x10")
	printh(-"3")
	printh(abs("-2.5"))
	printh(pcall == nil)
	-- the same rounding as literals in source
	printh(tonum("1234.1") == 1234.1)
	printh(tonum("0.1") == 0.1)
	return 0
end
