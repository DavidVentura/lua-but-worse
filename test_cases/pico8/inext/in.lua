function main()
	for i, v in inext, {"a", "b", "c"} do
		printh(i .. v)
	end
	printh(inext({"x"}, 1))
	return 0
end
