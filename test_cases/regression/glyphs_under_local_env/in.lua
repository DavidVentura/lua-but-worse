-- pico-8 0.2.7 prints what in.out has
o = setmetatable({}, {__index = _ENV})

function init(p)
	local _ENV = p
	function p:get()
		return tostr(⬅️) .. " " .. tostr(➡️) .. " " .. tostr(❎) .. " " .. tostr(█)
	end
end

function plain(_ENV)
	return tostr(⬆️) .. " " .. tostr(🅾️)
end

function main()
	printh(tostr(_ENV["⬅️"]) .. " " .. tostr(_ENV.⬇️))
	init(o)
	printh(o:get())
	printh(plain({}))
	local t = {⬅️ = 1}
	t.➡️ = 2
	printh(tostr(t["⬅️"]) .. " " .. tostr(t["➡️"]))
	return 0
end
