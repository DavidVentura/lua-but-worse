function p(...) local s="" for i=1,select("#",...) do s=s..tostr((select(i,...))).." " end printh(s) end
function f3() return 1,nil,3 end
function main()
  local a={1,nil,3,x=1} a.y=1 p("q1", #a)
  local b={x=1} b[1]=1 b[2]=2 b[4]=4 p("q2", #b)
  local c={1,nil,3} c.x=1 p("q4", #c)
  local d={1,nil,3,x=1,y=2} d.z=1 p("q7", #d)
  local e={1,nil,3,x=1,y=2,z=3,w=4} e.v=1 p("q9", #e)
  local f={1,nil,3} f.x=1 f.y=1 p("q11", #f)
  local g={1,nil,3} g.x=1 g.y=1 g.z=1 p("q12", #g)
  local h={1,nil,3} h[5]=5 h.x=1 p("q13", #h)
  local i={nil,2,3} i.x=1 i.y=1 p("q14", #i)
  local j={} j[1]=1 j[2]=2 j[3]=3 j[2]=nil j.x=1 p("q15", #j)
  local k={1,2,3,4,5,6,7,8,9} k[7]=nil k[8]=nil k.x=1 p("q16", #k)
  local l={1,2,3,4,5,6,7,8,9} k=nil l[7]=nil l[8]=nil l[9]=nil l.x=1 l.y=1 p("q17", #l)
end
