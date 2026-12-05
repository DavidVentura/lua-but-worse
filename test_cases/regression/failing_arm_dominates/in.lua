-- the else arm always fails, so the then arm dominates the return, which reads the field the then arm wrote
function f(s)
	local u = {}
	if type(s) == "number" then
		u.n = s * 2
	else
		u.n = s
		local z = nil
		z.x = 1
	end
	return u.n + 1
end

function main()
	printh(f(3))
end
