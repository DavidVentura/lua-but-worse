function p(...) local s="" for i=1,select("#",...) do s=s..tostr((select(i,...))).." " end printh(s) end
function seq(keys) local t={} for k in all(keys) do t[k]=k end return t end
function main()
  p("a1", #seq({1,2,4}))
  p("a2", #seq({1,2,4,5,8}))
  p("a3", #seq({8,1,2,3,4,5,6,7}))
  p("a4", #seq({10,9,8,7,6,5,4,3,2,1}))
  p("a5", #seq({1,3}), #seq({1,3,5,7}), #seq({2,4,6,8}), #seq({3}), #seq({2}))
  p("a6", #seq({1,2,3,4,5,7}), #seq({1,2,3,4,5,6,7,8,10}), #seq({1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,18,20}))
  local t=seq({1,2,3,4,5,6,7,8,9}) t[9]=nil t[8]=nil t[10]=10 p("a7", #t)
  p("a8", #seq({1,2,3,5,6,7,8,9}), #seq({1,2,3,4,6}), #seq({4,1,2}), #seq({1,4,2}))
  local u={} for i=1,20 do if i%3>0 then u[i]=i end end p("a9", #u)
  local v={} for i=1,33 do v[i]=i end v[17]=nil v[33]=nil p("a10", #v)
  local w={} for i=1,6 do w[i]=i end w[3]=nil w[7]=7 w[9]=9 p("a11", #w)
  local d={} for i=20,1,-2 do d[i]=i end p("a12", #d)
  local e={} e[1]=1 e[3]=3 e[2]=2 e[5]=5 e[4]=4 e[7]=7 p("a13", #e)
end
