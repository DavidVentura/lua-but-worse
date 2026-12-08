-- a global holding a builtin until the cart replaces it: functions other than the main chunk that read it before
-- then get the builtin, as crimson_night's _update does with time
t=sqrt
state=0
function step()
  if state==1 then
    local builtin=sqrt
    t=function(x) return builtin(x)+1 end
    sqrt=t
  end
  state+=1
  printh(t(16))
end
function main()
  step() step() step()
end
