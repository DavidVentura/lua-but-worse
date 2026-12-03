-- tonum reads an exponent on a decimal, which source literals can't have, against pico-8 0.2.7's output
function main()
  v=split("1e2|2.5e-1|1e-2|1.5E1|1e|1e+2|1e5|3e4|0x1p4|.5e1|1e-5|12.5e-3|7e0|1.23456789e3","|",false)
  for i=1,#v do printh(v[i].." "..tostr(tonum(v[i]),true)) end
  return 0
end
