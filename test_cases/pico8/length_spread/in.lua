function p(...) local s="" for i=1,select("#",...) do s=s..tostr((select(i,...))).." " end printh(s) end
function f3() return 1,nil,3 end
function f4() return 1,nil,3,4 end
function main()
  local a={1,nil,3} a[5]=5 p("v1", #a)
  local b={f3()} p("v2", #b) b[6]=6 p("v2b", #b)
  local c={f3()} c.x=1 p("v4", #c)
  local d={f3()} d[5]=5 d[6]=6 d[7]=7 p("v5", #d)
  local e={f4()} e[6]=6 p("v6", #e)
  local f={1,nil,3,4} f[6]=6 p("v7", #f)
  local g={1,nil,nil,4} g[6]=6 p("v8", #g)
  local h={f3()} h[4]=4 p("v9", #h)
  local i={1,nil,3} i[4]=4 p("v10", #i)
  local j={nil,nil,3} j[5]=5 p("v11", #j)
end
