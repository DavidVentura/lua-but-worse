function _references_in_table_destroyed()
	__internal_debug_assert_eq(__internal_debug_tables_used(), 0)
	local tab = {}
	__internal_debug_assert_eq(__internal_debug_tables_used(), 1)
	tab[0] = {}
	__internal_debug_assert_eq(__internal_debug_tables_used(), 2)
	-- read again so both tables are still held at the count above; next() goes to the table itself, where a
	-- second tab[0] would be the table just stored
	__internal_debug_assert_eq(next(tab) ~= nil, true)
end

function test_references_in_table_destroyed()
	__internal_debug_assert_eq(__internal_debug_tables_used(), 0)
	_references_in_table_destroyed()
	__internal_debug_assert_eq(__internal_debug_tables_used(), 0)
end

function main()
	test_references_in_table_destroyed()
end
