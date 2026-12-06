function _inner()
	local s = "$"
	local intermediate
	-- two digits, as a string of one byte comes with the string table
	for i=11,20 do
		-- intermediate = tostring(i)
		s = "#" .. tostring(i)
	end
	-- 1 string exists past the one-byte ones: "#20"
	__internal_debug_assert_eq(__internal_debug_str_used(), 1) -- got 11
	-- read again so "#20" is still held at the count above
	__internal_debug_assert_eq(#s, 3)
end
function main()
	-- the constants "#" and "$" are one-byte strings, which aren't counted
	__internal_debug_assert_eq(__internal_debug_str_used(), 0)
	_inner()
	-- locals ("#20") were removed by refcount (scope)
	__internal_debug_assert_eq(__internal_debug_str_used(), 0) -- got 10
	return 0
end
