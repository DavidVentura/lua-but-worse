-- read before it's assigned below, so it's nil then
early = later
later = 5
count = 0
flag = false
best = nil

function bump()
	count = count + 10
	return 1
end

function main()
	printh(early)
	printh(later)
	-- Lua reads count before the call changes it
	local total = count + bump()
	printh(total)
	printh(count)
	count += 1
	printh(count)
	flag = count > 5
	printh(flag)
	if best == nil then best = 3 end
	best = nil
	printh(best)
	return 0
end
