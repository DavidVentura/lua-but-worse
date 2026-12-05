-- a string of one character stays once made, so taking strings apart a character at a time doesn't churn the
-- intern table; longer ones made at run time still go when they're dropped
function _letters(s)
	for i=1,#s do
		local c = sub(s, i, i)
		__internal_debug_assert_eq(#c, 1)
	end
end
function main()
	local base = __internal_debug_str_used()
	_letters("abcab")
	-- "a", "b" and "c" stay
	__internal_debug_assert_eq(__internal_debug_str_used(), base + 3)
	_letters("cab")
	__internal_debug_assert_eq(__internal_debug_str_used(), base + 3)
	local s = tostring(12345)
	__internal_debug_assert_eq(#s, 5)
	s = nil
	__internal_debug_assert_eq(__internal_debug_str_used(), base + 3)
	return 0
end
