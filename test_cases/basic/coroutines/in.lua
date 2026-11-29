function wait(n)
	for i = 1, n do
		yield()
	end
end

function counter(start)
	local total = start
	for i = 1, 3 do
		-- the value passed to coresume comes back from yield
		local got = yield(total)
		total += got
	end
	wait(2)
	return "done", total
end

function main()
	local co = cocreate(counter)
	printh(costatus(co))
	local ok, v = coresume(co, 10)
	printh(tostr(ok) .. " " .. v)
	ok, v = coresume(co, 1)
	printh(v)
	ok, v = coresume(co, 2)
	printh(v)
	-- the last yield in counter's loop, then the two in wait
	coresume(co, 3)
	coresume(co)
	printh(costatus(co))
	local ok2, a, b = coresume(co)
	printh(tostr(ok2) .. " " .. a .. " " .. b)
	printh(costatus(co))
	local ok3, err = coresume(co)
	printh(tostr(ok3) .. " " .. err)

	-- anonymous bodies, upvalues, method calls and a nested call that yields
	local log = {}
	local obj = {n = 0}
	function obj:step() self.n += 1 yield(self.n) end
	local co2 = cocreate(function()
		for i = 1, 3 do
			obj:step()
			add(log, i)
		end
	end)
	while costatus(co2) != "dead" do
		local _, n = coresume(co2)
		printh("step " .. tostr(n))
	end
	printh(#log .. " " .. obj.n)

	-- a suspended coroutine that is dropped releases what its frames held
	local holder = cocreate(function() local t = {1, 2, 3} yield() printh(#t) end)
	coresume(holder)
	holder = nil
	return 0
end
