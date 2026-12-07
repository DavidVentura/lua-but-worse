function p(...) local s="" for i=1,select("#",...) do s=s..tostr((select(i,...))).." " end printh(s) end
function main()
  local a={1,nil,nil,nil,5} a.x=1 a[2]=2 a[3]=3 a[6]=6 p("u1", #a)
  local b={1,nil,nil,nil,5} b[2]=2 b[3]=3 b[6]=6 p("u2", #b)
  local c={1,nil,nil,nil,5} c.x=1 c.y=1 c[2]=2 c[3]=3 c[6]=6 p("u3", #c)
end
