function one(x) return x end
function none() local a = 1 end
function two() return 1, 2 end
function maybe(a) if a then return 1 end end

function main()
	-- a trailing call passes exactly the values it returns
	printh(select("#", one(5)))
	printh(select("#", none()))
	printh(select("#", two()))
	printh(select("#", maybe(false)))
	printh(select("#", maybe(true)))
	-- builtins that sometimes return nothing keep doing so
	printh(select("#", del({1}, 2)))
	printh(select("#", flr(1.5)))
	-- and so do table constructors
	printh(#{1, one(2)})
	printh(#{1, none()})
	printh(#{1, two()})
	return 0
end
