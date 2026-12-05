function _inner()
	local s = "$"
	local intermediate
	-- two digits, as a string of one character stays once made
	for i=11,20 do
		-- intermediate = tostring(i)
		s = "#" .. tostring(i)
	end
	-- 3 strings exist: "#20" "#" and "$"
	__internal_debug_assert_eq(__internal_debug_str_used(), 3) -- got 13
	-- read again so "#20" is still held at the count above
	__internal_debug_assert_eq(#s, 3)
end
function main()
	-- 2 const strings exist -- "#" and "$"
	__internal_debug_assert_eq(__internal_debug_str_used(), 2)
	_inner()
	-- locals ("#20") were removed by refcount (scope)
	__internal_debug_assert_eq(__internal_debug_str_used(), 2) -- got 12
	return 0
end
