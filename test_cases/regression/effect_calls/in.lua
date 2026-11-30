shared = 1
other = 0
holder = {}

function readonly(t)
	return t.value
end

function unrelated()
	other = "changed"
	return 0
end

function rebind()
	shared = "rebound"
end

function mutate(t)
	local alias = t
	alias.value = 9
end

function callback()
	shared = "callback"
end

function replace_number()
	shared = 99
	return 1
end

function replace_string()
	text = "new"
	return "!"
end

function suspend()
	yield()
	printh(type(shared))
end

function main()
	shared = 2
	local value = unrelated() + shared
	printh(value)
	holder.item = {value = 7}
	printh(readonly(holder.item))
	mutate(holder.item)
	printh(holder.item.value)
	printh(shared + 1)
	rebind()
	printh(type(shared))
	shared = 3
	foreach({1}, callback)
	printh(type(shared))
	local co = cocreate(suspend)
	coresume(co)
	shared = "resumed"
	coresume(co)
	local meta = {__eq = function(a, b) list = nil return true end}
	local a = setmetatable({}, meta)
	local b = setmetatable({}, meta)
	list = {a}
	printh(del(list, b) == a)
	printh(list == nil)
	shared = 3
	shared += replace_number()
	printh(shared)
	text = "old"
	text ..= replace_string()
	printh(text)
	return 0
end
