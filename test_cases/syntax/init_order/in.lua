-- the test harness runs main(), so it plays _init's part here
function show() printh(early) end
show()
function setup()
	speed = 2
end
function main()
	f = 0
	early = 5
	setup()
	for i = 1, 3 do f += speed end
	printh(f)
	show()
	return 0
end
