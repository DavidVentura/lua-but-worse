-- what add gives back, directly and through a variable, against pico-8 0.2.7's output
function main()
  local via = add
  printh(select("#", add(nil, 1)))
  printh(add(nil, 1))
  printh(select("#", add(nil, 1, 1)))
  printh(add(nil, 1, 1))
  printh(select("#", add({}, nil)))
  printh(add({}, nil))
  printh(select("#", add({})))
  local t = {}
  printh(add(t, 7, 1))
  local p = add(nil, 3)
  printh(p)
  local q = add(t, 9)
  printh(q)
  printh(select("#", via(nil, 1)))
  printh(via(t, 5))
  local a = {10, 20}
  add(a, 5, nil)
  printh(a[3])
  return 0
end
