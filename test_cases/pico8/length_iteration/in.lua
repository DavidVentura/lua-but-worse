function p(...) local s="" for i=1,select("#",...) do s=s..tostr((select(i,...))).." " end printh(s) end
function main()
  local t={1,2,nil,nil,5} local s=""
  for e in all(t) do if e==1 then t[5]=nil t[4]=4 end s=s..e.."," end p("h1", s)
  local u={1,2,nil,nil,5} s=""
  foreach(u, function(e) if e==1 then u[5]=nil u[4]=4 end s=s..e.."," end) p("h2", s)
  local v={1,2,3} s=""
  for e in all(v) do if e==1 then v[3]=nil v[2]=nil v[5]=5 end s=s..e.."," end p("h3", s, #v)
  local w={1,2} add(w,9,3) p("h4", #w, w[3])
  local x={1,2,3} p("h5", deli(x,5), #x, deli(x,0), #x)
  local y={} for i=1,10 do y[i]=i end for i=1,10 do if i%2==0 then y[i]=nil end end p("h6", #y, count(y), count(y,9))
  local z={} for i=1,10 do z[i]=i end for i=1,10 do if i%2==0 then z[i]=nil end end
  s="" for e in all(z) do s=s..e.."," end p("h7", s)
  local a={} a[1]=1 a[2]=2 a[4]=4 p("h8", #a, rawlen(a))
  local b={} b[1]=1 b[2]=2 b[4]=4 local n=0 for k,v in pairs(b) do n+=1 end p("h9", n)
  local c={} for i=1,8 do add(c,i) end for i=1,8 do deli(c,1) end c[3]=3 p("h10", #c)
  local d={} for i=1,8 do add(d,i) end for i=1,7 do del(d,i) end d[4]=4 p("h11", #d, d[1])
  local e={} e[1]=1 e[2]=2 e[3]=3 e[4]=4 e[2]=nil e[5]=5 e[2]=2 e[6]=6 e[8]=8 p("h12", #e)
end
