-- constants the value flow works out: operators and builtins on them, the branches they decide, the tables split
-- makes of them and the text concatenation makes of them, with numbers written the way pico-8 writes them
limit = 3
step = 1 / 3

function counted()
  local i = 0
  while i < limit do i += 1 end
  return i
end

function parse(s)
  local t = split(s)
  return #t, t[1]
end

function main()
  if limit > 5 then printh("never") else printh("decided") end
  printh(limit * 2 + 1)
  printh(step .. "")
  printh(sqrt(limit * 3) .. chr(ord("a") + 1))
  printh(sub("hello", tonum"2"))
  printh(counted())
  local n, first = parse("4,x,5")
  printh(n .. first)
  n, first = parse("y")
  printh(n .. first)
  printh(assert(limit, "never"))
  printh(-limit \ 2)
  return 0
end
