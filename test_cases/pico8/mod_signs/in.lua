-- modulo against pico-8 0.2.7's output: the remainder of the bits by the divisor's magnitude, never below 0, also
-- where the quotient is past either end or the divisor is negative or a fraction, both computed and folded
function h(l,x) printh(l.." "..tostr(x,true)) end
function main()
  -- runtime values, so nothing folds at compile time
  v=split("5.5,-2,-5.5,0x7fff.ffff,0.5,0x8000.0001,-0x8000,-1,100,0x0.0041,6.0001,-3,0x8000.0000,3,-0x0.0001,0x1234.5678,-0x0.9abc,16,-16,0.25")
  h("5.5 % -2", v[1]%v[2])
  h("-5.5 % -2", v[3]%v[2])
  h("-5.5 % 2", v[3]%(-v[2]))
  h("max % 0.5", v[4]%v[5])
  h("0x8000.0001 % 0.5", v[6]%v[5])
  h("-32768 % -1", v[7]%v[8])
  h("max % -1", v[4]%v[8])
  h("100 % tiny", v[9]%v[10])
  h("6.0001 % -3", v[11]%v[12])
  h("max % -32768", v[4]%v[13])
  h("-32768 % 3", v[13]%v[14])
  h("-tiny % 3", v[15]%v[14])
  h("0x1234.5678 % -0x0.9abc", v[16]%v[17])
  h("-5.5 % 16", v[3]%v[18])
  h("-5.5 % -16", v[3]%v[19])
  h("-5.5 % 0.25", v[3]%v[20])
  h("-tiny % 0", v[15]%0)
  -- constants, which the compiler folds
  h("fold 5.5 % -2", 5.5%-2)
  h("fold -5.5 % -2", -5.5%-2)
  h("fold max % 0.5", 0x7fff.ffff%0.5)
  h("fold -tiny % 3", -0x0.0001%3)
  h("fold -1 % 0", -1%0)
  -- a constant divisor, and a power of two
  local x=v[3]
  h("-5.5 % 3", x%3)
  h("-5.5 % -3", x%-3)
  h("-5.5 % 8", x%8)
  h("-5.5 % -8", x%-8)
  h("-5.5 % 0.5", x%0.5)
  h("-5.5 % 1.5", x%1.5)
  return 0
end
