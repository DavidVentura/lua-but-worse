-- one-character strings from every builtin that makes them, as table keys and in comparisons with strings made
-- other ways, and tonum of a join and of one character, against pico-8 0.2.7's output
function nres(...)
  return select("#", ...)
end

function hex(c)
  return tonum("0x" .. c)
end

function main()
  -- rnd(0) is 0, and keeps the strings from being known when the cart is compiled
  local z = flr(rnd(0))
  local s = sub("abca", 1 + z)
  local made = {sub(s, 1, 1), s[1], chr(97 + z), sub("xa", 2), split("a", "")[1], split("ab", 1)[1], "" .. "a", "a"}
  for c in all(s) do add(made, c) end
  local t = {a = 1}
  for i, c in ipairs(made) do
    t[c] = (t[c] or 0) + 1
    printh(i .. " " .. c .. " " .. tostr(c == "a") .. " " .. tostr(c == made[1]) .. " " .. #c .. " " .. tostr(rawequal(c, "a")))
  end
  printh("a=" .. t.a .. " " .. t[chr(97)] .. " " .. t[sub("bab", 2, 2)])
  local keys = 0
  for k, v in pairs(t) do keys += 1 end
  printh("keys " .. keys)
  local joined = {}
  joined["ab"] = 1
  joined["a" .. "b"] = (joined["a" .. "b"] or 0) + 1
  joined[sub("xaby", 2, 3)] = joined[sub("xaby", 2, 3)] + 1
  printh("ab " .. joined.ab .. " " .. tostr(sub("xaby", 2, 3) == "a" .. "b") .. " " .. tostr(chr(0) == sub("\0", 1, 1)) .. " " .. ord(chr(255)))
  local chars = sub("0123456789abcdefABCDEFgGx .-z", 1 + z)
  for i = 1, #chars do
    local c = sub(chars, i, i)
    printh("[" .. c .. "] " .. tostr(tonum("0x" .. c)) .. " " .. nres(tonum("0x" .. c)) .. " " .. nres(1, tonum("0x" .. c))
      .. " " .. tostr(tonum(c)) .. " " .. nres(tonum(c)) .. " " .. tostr(tonum("1" .. c)) .. " " .. tostr(tonum(c .. "1"))
      .. " " .. tostr(tonum("0b" .. c)) .. " " .. nres(hex(c)) .. " " .. #{tonum("0x" .. c)})
  end
  printh("num " .. tostr(tonum("0x" .. 5 + z)) .. " " .. tostr(tonum("0x" .. 1.5)) .. " " .. nres(tonum("0x" .. -1)) .. " " .. tostr(tonum("0x" .. "1.8")))
  printh("empty " .. nres(tonum("0x" .. "")) .. " " .. tostr(tonum("1" .. "")) .. " " .. tostr(tonum("" .. "")) .. " " .. tostr(tonum(" 1" .. "2 ")))
  local a, b = tonum("0x" .. sub("f", 1 + z))
  printh("two " .. tostr(a) .. " " .. tostr(b))
  local n = 0
  for i = 1, #chars do
    n += tonum("0x" .. chars[i]) or 100
  end
  printh("sum " .. n)
  printh("flr " .. flr(tonum("0x" .. chars[11])) .. " " .. flr(tonum("0x" .. chars[23])) .. " " .. flr(tonum(chars[2])))
  printh("subs " .. nres(sub(nil, 1, 1)) .. " " .. nres(1, sub(s, 2 + z, 2)) .. " " .. nres(1, sub({}, 1, 1)))
  return 0
end
