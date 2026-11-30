-- copying fields over with pairs gives no field anything it didn't hold
function copy(src)
	local dst = {}
	for k, v in pairs(src) do dst[k] = v end
	return dst
end

function main()
	local p = copy({x = 3, y = 4})
	printh(p.x * p.y)
	return 0
end
