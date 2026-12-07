function p(...) local s="" for i=1,select("#",...) do s=s..tostr((select(i,...))).." " end printh(s) end
function main()
  local t={} for i=1,1000 do t[i]=i end t[500]=nil p("e1", #t) t[1000]=nil p("e1b", #t) t[1001]=1 p("e1c", #t)
  local u={} for i=1,2000,2 do u[i]=i end p("e2", #u)
  local v={} for i=1,300 do v[i]=i end for i=1,300,3 do v[i]=nil end v[301]=301 p("e3", #v)
  local w={} for i=1000,1,-1 do w[i]=i end w[1000]=nil w[999]=nil p("e4", #w)
  local x={} for i=1,1024 do x[i]=i end x[1025]=1 x[1024]=nil x[1023]=nil p("e5", #x)
end
