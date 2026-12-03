-- sub and ord with fractional, string, boolean, nil and out of range arguments, and on non-strings, against pico-8
-- 0.2.7's output
function main()
  local s = "hello"
  local args = {1.5, 2.9, -1.5, -0.5, 0.5, "2", "2.7", "x", true, false, 0, -10, 10, 32767, -32768, 0x7fff.ffff}
  for a in all(args) do
    printh("sub " .. tostr(a) .. " [" .. tostr(sub(s, a)) .. "] [" .. tostr(sub(s, 2, a)) .. "]")
    printh("ord " .. tostr(a) .. " " .. tostr(ord(s, a)) .. " " .. tostr(ord(s, 1, a)))
  end
  printh("sub nil [" .. tostr(sub(s, nil)) .. "] [" .. tostr(sub(s, 2, nil)) .. "]")
  printh("ord nil " .. tostr(ord(s, nil)) .. " " .. tostr(ord(s, 2, nil)))
  printh("sub3 [" .. tostr(sub(s, 2, 3, 4)) .. "]")
  printh("ordn " .. select("#", ord(s, 1, 3)) .. " " .. select("#", ord(s, 4, 5)) .. " " .. select("#", ord(s, 1, 0)))
  printh("num [" .. tostr(sub(12345, 2, 3)) .. "] " .. tostr(ord(12345, 2)))
  printh(select("#", sub(nil)) .. " " .. select("#", sub({}, 1)) .. " " .. select("#", ord(nil)) .. " " .. tostr(ord(true)))
  printh(tostr(ord(12.5, 3)) .. " " .. sub(12.5, 2))
  return 0
end
