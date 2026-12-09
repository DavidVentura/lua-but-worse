-- an argument passed as nil against one not passed, as pico-8 reads them
function show(...)
 local s=tostr(select('#',...))
 for i=1,select('#',...) do s=s.." "..tostr((select(i,...))) end
 printh(s)
end
function via(f,...) return f(...) end
-- whether the call fails, without its message
function fails(f,...)
 local a=pack(...)
 return not coresume(cocreate(function() f(unpack(a,1,a.n)) end))
end
function main()
 local t={1,2,3}
 show(deli(t,nil)) show(#t)
 show(deli(t)) show(#t)
 show(via(deli,t,nil)) show(#t)
 show(deli(nil))
 local p=split("1,2,a")
 show(type(p[1]),type(p[3]))
 p=split("1,2,a",",",nil)
 show(type(p[1]),type(p[3]))
 p=via(split,"1,2",",",nil)
 show(type(p[1]))
 p=split("1,2",nil)
 show(type(p[1]),#p)
 show(rnd(nil),via(rnd,nil))
 srand(1) local a=rnd() srand(1) show(a==rnd(1),a<1)
 srand(1) a=via(rnd) srand(1) show(a==rnd(1))
 show(type(nil))
 show(fails(rawget,{}))
 show(fails(rawget,{},nil))
 show(fails(rawset,{},1))
 show(fails(rawequal,1))
 show(rawequal(nil,nil))
 show(fails(setmetatable,{}))
 show(fails(getmetatable))
 show(getmetatable(nil))
 show(not coresume(cocreate(function() rawget({}) end)))
 show(not coresume(cocreate(function() rawset({},1) end)))
 show(not coresume(cocreate(function() setmetatable({}) end)))
 show(not coresume(cocreate(function() getmetatable() end)))
 show(not coresume(cocreate(function() rawequal(1) end)))
 show(not coresume(cocreate(function() rawget({},nil) end)))
 show(tostr(nil),#tostr())
 return 0
end
