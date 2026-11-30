-- count compares with ==, so a table's __eq runs cart code in the middle of it
n = 0
mt = {__eq = function(a, b) n = "5" return true end}
function main()
	local a = setmetatable({}, mt)
	local b = setmetatable({}, mt)
	n = 1
	local c = count({a}, b)
	printh(c)
	-- n is a string now, which arithmetic converts
	printh(n * 2)
	return 0
end
