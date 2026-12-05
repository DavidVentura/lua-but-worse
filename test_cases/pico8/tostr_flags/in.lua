-- what pico-8 itself prints for each format flag
function main()
	for v in all({17,-1.5,0x7fff.ffff,0x8000,0.5,0}) do
		printh(tostr(v,true).."|"..tostr(v,false).."|"..tostr(v,1).."|"..tostr(v,2).."|"..tostr(v,3).."|"..tostr(v,0).."|"..tostr(v,4).."|"..tostr(v,"2"))
	end
	printh(tostr(true,1).."|"..tostr("ab",2).."|"..tostr(nil,2))
	return 0
end
