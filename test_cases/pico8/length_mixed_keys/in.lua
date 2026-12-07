function p(...) local s="" for i=1,select("#",...) do s=s..tostr((select(i,...))).." " end printh(s) end
function main()
  local t={} t.a=1 t.b=2 t.c=3 t[1]=1 t[2]=2 t[4]=4 p("d1", #t)
  local u={a=1,b=2,c=3} u[1]=1 u[2]=2 u[4]=4 p("d2", #u)
  local v={a=1,b=2} v.a=nil v.b=nil v[1]=1 v[2]=2 v[4]=4 p("d3", #v)
  local w={x=1} w[1]=1 w[2]=2 w.y=1 w[4]=4 p("d4", #w)
  local x={} x[1]=1 x.a=1 x[2]=2 x.b=2 x[4]=4 p("d5", #x)
  local y={} y.n=0 y[1]=1 y[2]=2 y[3]=3 y[5]=5 y.m=1 y[6]=6 p("d6", #y)
  local z={} z["k1"]=1 z["k2"]=2 z["k3"]=3 z["k4"]=4 z["k5"]=5 z[1]=1 z[2]=2 z[4]=4 p("d7", #z)
  local o={} o.x=1 o.y=2 o.z=3 o[1]=1 o[2]=2 o[4]=4 o[8]=8 p("d8", #o)
  local q={name="q"} q[2]=2 q[1]=1 q[4]=4 p("d9", #q)
  local r={} for i=1,5 do r["s"..i]=i end for i=1,5 do r["s"..i]=nil end r[1]=1 r[2]=2 r[4]=4 p("d10", #r)
end
