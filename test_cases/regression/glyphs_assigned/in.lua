-- pico-8 0.2.7 prints what in.out has: the glyph globals start at their values even when the cart assigns them
function show()
	printh(tostr(⬅️) .. " " .. tostr(▒))
end

o = setmetatable({}, {__index = _ENV})
function o:f()
	local _ENV = self
	return tostr(⬅️) .. " " .. tostr(➡️)
end

function main()
	show()
	⬅️ = 7
	▒ = nil
	show()
	printh(o:f())
	return 0
end
