function first()
	return later(1)
end

function later(x)
	return x + 1
end

function main()
	-- later() is referenced (in first) before its definition; both call sites must reach the same global
	printh(first())
	printh(later(5))
	return 0
end
