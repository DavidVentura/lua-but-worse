-- pairs and ipairs iterate with what __pairs and __ipairs give, and all walks the array part alone, against pico-8's
-- output
function main()
	local t = setmetatable({a = 1}, {__pairs = function(t)
		printh("__pairs called")
		return function(s, k) if not k then return 1, "x" end end, t, nil
	end, __ipairs = function(t)
		printh("__ipairs called")
		return function(s, i) if i < 2 then return i + 1, "y" end end, t, 0
	end})
	for k, v in pairs(t) do printh("pairs " .. tostr(k) .. " " .. tostr(v)) end
	for i, v in ipairs(t) do printh("ipairs " .. tostr(i) .. " " .. tostr(v)) end
	for v in all(t) do printh("all " .. tostr(v)) end
	printh("done")
	return 0
end
