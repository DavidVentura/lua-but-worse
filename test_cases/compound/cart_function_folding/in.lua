-- functions that depend only on their arguments, called on constants, as carts parse their data
function parse(b)
 local c,d={},{}
 b=split(b)
 for f=1,#b do
  local g=b[f]
  if g=="|" then
   add(d,c) c={}
  else
   g=({[g]=g,[""]=0,t=true,f=false,["{"]={}})[g]
   if tonum(g) and type(g)~="boolean" then g=tonum(g) end
   add(c,g)
  end
 end
 if(#d>0) return d
 return c
end

function spread(s) return unpack(parse(s)) end

function record(str, start)
 local tab, i = {}, start or 1
 local key, val, on_key
 local function reset()
  if key then tab[tonum(key) or key] = val end
  key, val, on_key = '', '', true
 end
 reset()
 while i <= #str do
  local char = sub(str, i, i)
  if char == ':' then
   on_key = false
  elseif char == ';' then
   val = tonum(val) or val
   reset()
  elseif char == '(' then
   val, i = record(str, i + 1)
   reset()
  elseif char == ')' then
   break
  elseif on_key then
   key ..= char
  else
   val ..= char
  end
  i += 1
 end
 return tab, i
end

counter = 0
function counted(x) counter += 1 return x end

function main()
 local names = parse"cls,pal,palt"
 printh(#names.." "..names[3])
 local n, yes, empty, word = spread"1,t,{,x"
 printh(n.." "..tostr(yes).." "..type(empty).." "..#empty.." "..word)
 local rows = parse"1,2,|,3,4,|"
 printh(#rows.." "..rows[2][1]+rows[2][2])
 -- each call makes its own tables, as the cart would
 for i=1,2 do
  local t = parse"5,6"
  t[1] += i
  printh(t[1].." "..t[2])
 end
 local r = record"x:3;y:4;name:bob;inner:(a:1;b:two;);"
 printh(r.x + r.y.." "..r.name.." "..r.inner.a.." "..r.inner.b)
 printh(counted(7).." "..counter)
 printh(counted(7).." "..counter)
end
