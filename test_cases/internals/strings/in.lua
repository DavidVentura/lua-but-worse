function _inner_dyn(n)
	__internal_debug_assert_eq(__internal_debug_str_used(), 2)
	local a = "hi"
	local b = tostring(n)
	__internal_debug_assert_eq(__internal_debug_str_used(), 3)
	local c = a..b
	__internal_debug_assert_eq(__internal_debug_str_used(), 4)
	-- read again so both are still held at the counts above
	__internal_debug_assert_eq(#b, 2)
	__internal_debug_assert_eq(#c, 4)
end
function _inner()
	__internal_debug_assert_eq(__internal_debug_str_used(), 2)
	local a = "hi"
	__internal_debug_assert_eq(__internal_debug_str_used(), 2)
	local b = "2"
	__internal_debug_assert_eq(__internal_debug_str_used(), 2)
	local c = "hi".."2"
	__internal_debug_assert_eq(__internal_debug_str_used(), 2) -- "hi2" is a KNOWN str (next)
	local c = "hi2"
	__internal_debug_assert_eq(__internal_debug_str_used(), 2)
	-- kept, so that the constants are the cart's: read, they would be worked out at compile time
	kept = {a, b, c}
end

-- the constants "hi" and "hi2" are counted, "2", of one byte, isn't
function main()
	_inner()
	__internal_debug_assert_eq(__internal_debug_str_used(), 2)
	-- this is testing that local variables get collected once they fall out of scope; two digits, as a string of one
	-- byte comes with the string table and isn't counted
	-- not a constant, which would make the string one too
	_inner_dyn(flr(rnd(0)) + 37)
	__internal_debug_assert_eq(__internal_debug_str_used(), 2)
	return 0
end
