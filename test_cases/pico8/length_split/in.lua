function p(...) local s="" for i=1,select("#",...) do s=s..tostr((select(i,...))).." " end printh(s) end
function main()
  local a=split("1,2,3,4,5") a[7]=7 p("p1", #a)
  local b=split("1,2,3,4,5") b[3]=nil b.x=1 p("p2", #b)
  local c=split("1,2,3,4,5,6,7,8,9") c[11]=11 c[9]=nil p("p3", #c)
  local d=split("1,2,3") d[3]=nil d[5]=5 d.x=1 d.y=2 p("p4", #d)
  local e=split("1,2,3,4,5") e[5]=nil e[4]=nil e[8]=8 p("p5", #e)
  local f=pack(1,2,3,4,5) f[5]=nil f[4]=nil f[8]=8 p("p6", #f)
  local g=split("1,2,3,4,5,6") g[6]=nil g[5]=nil g[7]=7 p("p7", #g)
end
