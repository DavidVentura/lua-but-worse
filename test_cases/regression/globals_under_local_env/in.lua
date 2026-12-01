function draw_dot(_ENV)
	-- pico-8 keeps its drawing and math functions on the globals under a table _ENV
	return flr(x) + max(1, y)
end

function shadowed(_ENV)
	return rnd
end

function main()
	printh(draw_dot({x = 2.5, y = 3, flr = function() return 100 end}))
	-- everything else is still a field of the table
	printh(shadowed({rnd = 1}))
	return 0
end
