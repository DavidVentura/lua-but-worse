-- a string of one byte comes with the string table, so taking strings apart a character at a time makes none;
-- longer ones made at run time still go when they're dropped
function _letters(s)
	for i=1,#s do
		local c = sub(s, i, i)
		__internal_debug_assert_eq(#c, 1)
	end
end
function main()
	local base = __internal_debug_str_used()
	_letters("abcab")
	__internal_debug_assert_eq(__internal_debug_str_used(), base)
	_letters("cab")
	__internal_debug_assert_eq(__internal_debug_str_used(), base)
	local s = tostring(12345)
	__internal_debug_assert_eq(#s, 5)
	s = nil
	__internal_debug_assert_eq(__internal_debug_str_used(), base)
	return 0
end
