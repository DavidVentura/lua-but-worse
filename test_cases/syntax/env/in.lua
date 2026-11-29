score = 1

-- a global only ever named through _ENV
function set(name, value)
	_ENV[name] = value
end

function scoped()
	local t = {hp = 5}
	do
		local _ENV = setmetatable(t, {__index = _ENV})
		-- hp is t's, score falls back to the globals, printh to the builtin
		hp += score
		printh(hp)
	end
	printh(t.hp)
end

function main()
	printh(_ENV["score"])
	_ENV["score"] = 2
	printh(score)
	set("dynamic", 7)
	printh(_ENV["dynamic"])
	printh(_ENV.printh == printh)
	scoped()
	local flags = {}
	local mark = function(_ENV) active = true end
	mark(flags)
	printh(flags.active)
	printh(active)
	-- an upvalue _ENV: the nested function reads the outer local; past it, printh is _ENV's too
	local say = printh
	local _ENV = {x = 3}
	local get = function() return x end
	say(get())
	return 0
end
