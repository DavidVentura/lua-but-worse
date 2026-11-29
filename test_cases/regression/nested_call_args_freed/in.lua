function vec(x, y) return {x=x, y=y} end
function add_vectors(a, b) return vec(a.x+b.x, a.y+b.y) end

function main()
	-- a call as the last argument expands into the argument list; its results must be released after the call
	local before = __internal_debug_tables_used()
	for i=1,10 do
		local v = add_vectors(vec(1, 2), vec(i, 0))
	end
	__internal_debug_assert_eq(__internal_debug_tables_used(), before)
	printh(add_vectors(vec(1, 2), vec(3, 4)).x)
	return 0
end
