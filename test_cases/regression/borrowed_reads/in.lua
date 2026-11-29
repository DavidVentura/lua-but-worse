holder = {}

function clears_field(v)
	-- drops the table's reference to the value that was passed in; the argument must stay valid
	holder.item = nil
	collectgarbage = nil
	return v.name
end

function clears_global(v)
	shared = nil
	return v.name
end

obj = {name = "obj"}
function obj:drop_self()
	-- the receiver's only other reference goes away while the method runs
	holder.receiver = nil
	return self.name
end

computed = setmetatable({}, {__index = function(t, k) return {name = k} end})

adder_mt = {__add = function(a, b)
	holder.left = nil
	return a.n + b.n
end}

function main()
	holder.item = {name = "field"}
	printh(clears_field(holder.item))

	shared = {name = "global"}
	printh(clears_global(shared))

	holder.receiver = setmetatable({name = "receiver"}, {__index = obj})
	printh(holder.receiver:drop_self())

	-- borrowed results of an __index function, several at once in one builtin call
	printh(computed.a.name .. computed.b.name .. computed.c.name)

	holder.left = setmetatable({n = 1}, adder_mt)
	printh(holder.left + setmetatable({n = 2}, adder_mt))

	local t = {x = {y = {z = 7}}}
	printh(t.x.y.z + t.x.y.z)
	return 0
end
