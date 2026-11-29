function count(...)
	return select("#", ...)
end

function passthrough(...)
	return ...
end

function main()
	local t = {}
	for i = 1, 1000 do t[i] = i end
	-- more values than the old 255 argument and 32 result limits
	printh(count(unpack(t)))
	printh(count(0, unpack(t)))
	printh(#{passthrough(unpack(t))})
	local s = 0
	for _, v in ipairs({unpack(t, 990)}) do s += v end
	printh(s)
	-- part of the range outside the array part
	t[2000] = 5
	printh(count(unpack(t, 999, 1002)))
	printh(chr(unpack(split("65,66,67"))))
	local obj = {f = function(self, ...) return select("#", ...) end}
	printh(obj:f(unpack(t)))
	return 0
end
