-- what the math builtins make of values that aren't numbers, and how tostr and printh write each kind of value,
-- against pico-8 0.2.7's output
function main()
  printh(tostr(flr(true))) printh(tostr(flr("3.5"))) printh(tostr(flr("x"))) printh(tostr(abs("2")))
  printh(tostr(min(true,1))) printh(tostr(min("x",1))) printh(tostr(sin("x"))) printh(tostr(band("3",1)))
  printh(tostr(band("x",1))) printh(tostr(band(true,1))) printh(tostr(abs(true))) printh(tostr(flr({})))
  printh(tostr(abs(nil))) printh(tostr(abs())) printh(tostr(sqrt())) printh(tostr(sin()))
  printh(tostr(shl(true,1))) printh(tostr(shl(1,true))) printh(tostr(mid(true,"2",3))) printh(tostr(max("x")))
  printh(tostr(sqrt({}))) printh(tostr(bnot("bad"),true)) printh(tostr(rnd(true))) printh(tostr(rnd("x")))
  local co = cocreate(function() end)
  printh(tostr(co)) printh(co) printh(type(co)) printh({}) printh(function() end) printh(nil) printh(true)
  printh("a"..tostr().."b") printh("a"..tostr(nil).."b") printh(tostring(nil)) printh(tostring(1.5))
  printh(sub(tostring({}), 1, 9)) printh(sub(tostring(co), 1, 10))
  printh() printh(tostr(nil, true)) printh(tostr("x", true))
  return 0
end
