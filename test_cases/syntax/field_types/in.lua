function vec(x, y) return {x = x, y = y} end
function add(a, b) return vec(a.x + b.x, a.y + b.y) end
function len2(v) return v.x * v.x + v.y * v.y end

proto = {kind = "proto"}
mt = {__index = proto}

function main()
	local p = add(vec(1, 2), vec(3, 4))
	printh(p.x .. "," .. p.y)
	printh(len2(p))
	-- a field that's missing reads as nil
	printh(p.z)
	-- a missing field found through an __index table
	local o = setmetatable({}, mt)
	printh(o.kind)
	-- written through rawset with a constant key
	rawset(p, "x", 10)
	printh(p.x + 1)
	-- pack's count
	printh(pack(1, 2, 3).n)
	return 0
end
