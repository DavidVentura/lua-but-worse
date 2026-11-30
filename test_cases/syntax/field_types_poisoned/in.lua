-- a computed string key can write any field with anything, so .x can't be assumed a number
function set(t, k, v) t[k] = v end

function main()
	local p = {x = 1}
	set(p, "x", "ten")
	printh(p.x .. "!")
	-- an __index function answers for any field
	local q = setmetatable({}, {__index = function(t, k) return k .. "?" end})
	printh(q.x)
	return 0
end
