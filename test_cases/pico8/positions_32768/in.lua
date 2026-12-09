function try(f)
	local r, e = coresume(cocreate(f))
	return r and "ok" or e
end

function walks(t)
	local n, last, misses = 0, nil, 0
	for i, v in ipairs(t) do
		n += 1
		last = i
		-- the key of position 32768 is -32768, which reads no element
		if t[i] == nil then misses += 1 end
	end
	local m = 0
	local e = try(function() for k, v in pairs(t) do m += 1 end end)
	-- pico-8's all() and foreach never end on a table whose # is 32767, as every key is at most #t
	local walked = "# " .. #t .. " ipairs " .. n .. " " .. tostr(last) .. " " .. misses .. " pairs " .. m .. " " .. e
	if #t == 32767 then return walked end
	local a = 0
	for v in all(t) do a += 1 end
	local f = 0
	foreach(t, function() f += 1 end)
	return walked .. " all " .. a .. " foreach " .. f
end

-- a split into 32768 + extra pieces, as 32768 is no number of pico-8's
function pieces(extra)
	local c = "a"
	for i = 1, 15 do c = c .. c end
	if extra == 0 then return split(c, 1, false) end
	if extra < 0 then return split(sub(c, 1 - extra), 1, false) end
	return split(c .. sub(c, 1, extra), 1, false)
end

-- each in a function of its own, so pico-8 can collect its tables after
function split_32768()
	local t = pieces(0)
	printh("32768 " .. walks(t))
	printh("get " .. tostr(t[32767]) .. " " .. tostr(t[-32768]) .. " " .. tostr(t[1]))
	local k, v = next(t, 32767)
	printh("next " .. tostr(k) .. " " .. tostr(v) .. " " .. try(function() next(t, -32768) end))
	printh("count " .. count(t) .. " " .. count(t, "a"))
	printh("unpack " .. select("#", unpack(t, 32760)) .. " " .. select("#", unpack(t, 1, 100)))
	printh("deli " .. tostr(deli(t)) .. " " .. tostr(deli(t, 1)) .. " # " .. #t .. " " .. tostr(t[1]))
	printh("del " .. tostr(del(t, "a")) .. " # " .. #t .. " " .. tostr(t[1]))
	t[-32768] = "b"
	printh("set " .. tostr(t[-32768]) .. " " .. walks(t))
end

function add_past_32768()
	local u = pieces(0)
	add(u, "q")
	printh("add " .. walks(u) .. " " .. tostr(u[-32767]) .. " " .. tostr(u[-32768]))
	local u2 = pieces(0)
	printh("insert " .. tostr(coresume(cocreate(function() add(u2, "q", 1) end))) .. " # " .. #u2 .. " " .. tostr(u2[1])
		.. " " .. tostr(u2[2]))
end

function add_to_32767()
	local w = pieces(-1)
	printh("32767 " .. walks(w))
	printh("add " .. tostr(add(w, "z")) .. " " .. walks(w) .. " " .. tostr(w[-32768]))
	local s = 0
	for i = 1, #w do s += 1 end
	printh("loop " .. s)
	printh("deli " .. tostr(deli(w)) .. " # " .. #w)
end

function keyed_32768()
	local w = pieces(-1)
	w[-32768] = 5
	printh("keyed " .. walks(w) .. " " .. tostr(w[-32768]))
	add(w, "y")
	printh("keyed add " .. walks(w) .. " " .. tostr(w[-32768]))
	local w3 = pieces(-1)
	w3[#w3 + 1] = "c"
	printh("plus " .. walks(w3) .. " " .. tostr(w3[-32768]))
end

function split_40000()
	local x = pieces(7232)
	printh("40000 " .. walks(x) .. " " .. tostr(x[-25536]) .. " " .. tostr(x[32767]))
end

function added()
	local y = {}
	-- a loop to 32767 never ends, as its counter wraps
	for i = 1, 32766 do add(y, i) end
	add(y, 32767)
	add(y, 0)
	printh("added " .. walks(y) .. " " .. tostr(y[-32768]))
	add(y, -1)
	printh("added " .. walks(y) .. " " .. tostr(y[-32767]))
end

-- a table of a split the compiler can't fold, walked by ipairs, whose key at position 32768 reads no element
function ipairs_reads()
	local c = "a"
	for i = 1, 15 do c = c .. c end
	local t = split(c, 1, false)
	local misses = 0
	for i, v in ipairs(t) do
		if t[i] == nil then misses += 1 end
	end
	printh("ipairs reads " .. misses)
end

function unpack_32767()
	local t = {}
	for i = 1, 32766 do t[i] = i end
	t[32767] = 0
	printh("unpack " .. select("#", unpack(t, 1, 32767)) .. " " .. select("#", unpack(t)))
	-- a constructor stores its values by position, as add does
	local listed = {0, unpack(t)}
	printh("listed " .. walks(listed) .. " " .. tostr(listed[-32768]))
end

function main()
	split_32768()
	add_past_32768()
	add_to_32767()
	keyed_32768()
	split_40000()
	added()
	ipairs_reads()
	unpack_32767()
end
