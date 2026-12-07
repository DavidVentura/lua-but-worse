function p(...) local s="" for i=1,select("#",...) do s=s..tostr((select(i,...))).." " end printh(s) end
function f3() return 1,nil,3 end
function f12n() return 1,2,nil end
function fnn() return nil,nil end
function f5() return 1,nil,nil,4,nil end
function f17() return 1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,nil,nil end
function main()
  p("c1", #{1,2,nil,4,5,nil,nil,8})
  p("c2", #{1,2,nil}, #{1,nil}, #{nil}, #{nil,nil,3}, #{nil,2}, #{1,nil,3})
  p("c3", #{f3()}, #{f12n()}, #{fnn()}, #{f5()}, #{0,f5()}, #{f17()})
  local t={1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17} t[16]=nil t[17]=nil t[18]=18 p("c4", #t)
  local u={1,2,3,x=1} u[5]=5 p("c5", #u)
  p("c6", #{[1]=1,[2]=2,[4]=4}, #{1,2,[4]=4}, #{[2]=2}, #{[1]=1,[3]=3})
  local v={1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17,18,19} v[19]=nil v[20]=20 v[18]=nil v[17]=nil p("c7", #v)
  local w={1,2,nil,4} w[6]=6 p("c8", #w)
  local x={nil,nil,nil,nil,5} x[5]=nil x[6]=6 p("c9", #x)
  local y={a=1,b=2,1,2} y[4]=4 p("c10", #y)
  local z={f3()} z[5]=5 p("c11", #z)
end
