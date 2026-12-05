-- the numbers pico-8 itself gives for these seeds
function main()
	srand(1)
	for i=1,4 do printh(tostr(rnd(),true)) end
	srand(0)
	printh(tostr(rnd(),true))
	srand(12.5)
	printh(tostr(rnd(100),true))
	printh(tostr(rnd(-1),true))
	printh(tostr(rnd(0x8000),true))
	printh(tostr(rnd(0),true))
	srand(7)
	printh(tostr(rnd(-1),true))
	printh(tostr(rnd(0),true))
	printh(tostr(rnd(),true))
	local t={10,20,30,40,50,60,70}
	for i=1,6 do printh(rnd(t)) end
	printh(tostr(rnd(),true))
	printh(rnd({}))
	printh(tostr(rnd(),true))
	return 0
end
