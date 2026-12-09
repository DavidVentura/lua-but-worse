-- a name concatenation makes of constants reads the global of that name
prefix = "val"
val7 = "found"
val8 = "other"

function main()
  printh(_ENV[prefix .. 7])
  printh(_ENV[prefix .. 3 + 5])
  return 0
end
