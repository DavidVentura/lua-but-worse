function p(...) local s="" for i=1,select("#",...) do s=s..tostr((select(i,...))).." " end printh(s) end
function copy_full(tab)
  local tab2 = {}
  for k,v in next, tab do
    tab2[k] = type(v) == "table" and copy_full(v) or v
  end
  return tab2
end
function main()
  local pos={{1,2,nil,"f"},{3,4}}
  local c=copy_full(pos)
  p("g1", #c[1], #c[2])
  local a,b,t,f=unpack(c[1]) p("g2", a, b, f)
  local q={1,2} q[4]="f" local c2=copy_full(q) p("g3", #c2, select("#",unpack(c2)))
end
