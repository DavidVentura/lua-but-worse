function fill(t)
	-- inserts, growing the hash through rehashes
	for i = 1, 20 do t["k" .. i] = {i} end
end

function main()
	local base = __internal_debug_tables_used()
	do
		-- a constructor holding tables and a dynamic string
		local a = {x = {1}, y = 2, name = "n" .. tostr(1), inner = {z = {3}}}
		-- an overwrite through a cached store, then a plain insert
		a.y = {4}
		a.extra = {5}
		local b = {}
		fill(b)
		-- large enough that freeing walks every slot
		local big = {}
		for i = 1, 40 do big["s" .. i] = {i} end
		a = nil
		b = nil
		big = nil
	end
	printh(__internal_debug_tables_used() - base)
	return 0
end
