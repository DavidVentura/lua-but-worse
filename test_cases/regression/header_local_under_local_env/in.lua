-- a local _ENV hides no header local, and holding one of their names doesn't make it called
local p = printh
function main()
	local _ENV = {}
	p(flr(2.5))
	local function h()
		local _ENV = {flr = function() return "env flr" end}
		return flr(3.5)
	end
	p(h())
end
