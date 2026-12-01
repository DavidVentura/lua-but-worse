function later(f) return f end

function main()
	-- a local function sees itself inside its own body, both to recurse and to pass itself on
	local function fact(n)
		if n <= 1 then return 1 end
		return n * fact(n - 1)
	end
	printh(fact(5))
	local count = 0
	local function spawn()
		count += 1
		if count < 3 then return later(spawn)() end
		return count
	end
	printh(spawn())
	return 0
end
