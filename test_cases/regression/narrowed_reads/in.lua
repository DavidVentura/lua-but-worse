function guarded(x)
	if type(x) != "number" then return 0 end
	return sqrt(x)
end

function change()
	shared = "later"
end

function change_number()
	shared = 4
	return 1
end

function lookup()
	shared = "lookup"
	return 0
end

function main()
	local x = 9
	printh(sqrt(x))
	x = "16"
	printh(sqrt(x))
	printh(guarded(nil))
	printh(guarded(25))
	shared = 1
	change()
	printh(type(shared))
	local value = 1
	for i = 1, 3 do
		printh(type(value))
		if i == 1 then value = "later" else value = {} end
	end
	local captured = 1
	local function mutate() captured = "later" end
	if type(captured) == "number" then
		mutate()
		printh(type(captured))
	end
	local count = 0
	value = 1
	::again::
	if type(value) == "number" then printh(value + 1) else printh(value) end
	if count == 0 then
		value = "jumped"
		count += 1
		goto again
	end
	shared = 1
	local obj = setmetatable({}, {__lt = function() shared = "changed" return true end})
	if obj < obj then printh(type(shared)) end
	shared = "3"
	printh(shared + change_number())
	shared = 1
	do
		local _ENV = setmetatable({}, {__index = lookup})
		local trigger = missing
	end
	printh(type(shared))
	return 0
end
