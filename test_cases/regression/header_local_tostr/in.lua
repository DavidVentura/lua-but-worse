-- print, printh and stop turn what they're given into text with the global tostr, not the header's local one
local orig = tostr
tostr = function() return "local tostr" end
printh(5)
printh(tostr(5))
_ENV.tostr = function() return "global tostr" end
printh(5)
printh("abc")

function main()
	local p = printh
	p(6)
	_ENV.tostr = orig
	printh(7)
end
