function p(...) local s="" for i=1,select("#",...) do s=s..tostr((select(i,...))).." " end printh(s) end
function main()
  local a={1,nil,3} add(a,nil) a[5]=5 p("n1", #a)
  local b={1,nil,3} b[#b+1]=nil b[5]=5 p("n2", #b)
  local c={1,nil,3} a[5]=5 p("n3", #c)
end
