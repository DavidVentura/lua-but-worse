-- given only a number or a string, a field of the constructor always fails, so its last store never runs
function track(p)
 add(p.trackers, {x=p.origin.x, y=p.origin.y, l=7})
end

function main()
 if rnd(1) > 2 then track(rnd(1) > 0.5 and 1 or "a") end
 printh("tracked")
 return 0
end
