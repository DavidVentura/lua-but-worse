function nothing() end
function maybe(x) if x then return x end end
function two() return 1, 2 end

function main()
	-- a function without a return must yield nil, whatever the caller's result slot held before
	local a = maybe(5)
	printh(a)
	printh(maybe(false))
	printh(nothing())
	local p, q = two()
	local r, s = nothing()
	printh(r)
	printh(s)
	for i = 1, 3 do
		local v = maybe(i == 2 and i)
		printh(v)
	end
	return 0
end
