function returned_tables_1()
	local var = {field=1}
	return var
end

function _nested_returned_tables()
	__internal_debug_assert_eq(__internal_debug_tables_used(), 0)
	local t = returned_tables_1()
	__internal_debug_assert_eq(__internal_debug_tables_used(), 1)
	-- read again so the table is still held at the count above
	__internal_debug_assert_eq(t.field, 1)
end
function nested_returned_tables()
	__internal_debug_assert_eq(__internal_debug_tables_used(), 0)
	_nested_returned_tables()
	__internal_debug_assert_eq(__internal_debug_tables_used(), 0)
end

function main()
	nested_returned_tables()
end
