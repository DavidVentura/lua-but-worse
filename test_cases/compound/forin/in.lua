function main()
	local tab = {a=1, b=1, c=2, d=3, e=5, f=8}
	-- pairs visits every key once, in an order lua leaves undefined
	local seen, count = {}, 0
	for k, v in pairs(tab) do
		seen[k] = v
		count += 1
	end
	printh(count)
	for k in all(split("a,b,c,d,e,f")) do
		printh(k .. "=" .. seen[k])
	end
	printh("ipairs over fib table")
	-- this should be empty, as ipairs iterates over integer, contiguous indexes
	for k, v in ipairs(tab) do
		printh(k)
		printh(v)
	end

	printh("ipairs over num table")
	local numtab = {123, 456, n=42, x=100, y=200, 789}
	for k, v in ipairs(numtab) do
		printh(v)
	end
	return 0
end
