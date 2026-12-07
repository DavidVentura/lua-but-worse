"""Reads that miss their table and go on through metatables' __index tables that nothing can change, and what the
analyses must prove for them: which globals hold their value before anything reads them, and which tables surely
have a metatable."""
from test_lbw_valueflow import solved


def test_loading_the_global_table_reads_no_global_until_something_reads_it():
    flow, _ = solved('''
    mt={__index=_ENV}
    limit=5
    function main()
      local o=setmetatable({},mt)
      return 0
    end
    ''')
    assert {"mt", "limit"} <= flow.initialized


def test_a_read_through_the_global_table_reads_the_global_its_key_names():
    flow, _ = solved('''
    mt={__index=_ENV}
    o=setmetatable({},mt)
    early=o.later
    later=1
    other=2
    function main() return 0 end
    ''')
    assert "later" not in flow.initialized
    assert {"mt", "o", "other"} <= flow.initialized


def test_a_read_of_the_global_table_by_a_computed_key_can_read_any_global():
    flow, _ = solved('''
    name="b".."c"
    early=_ENV[name]
    bc=1
    function main() return 0 end
    ''')
    assert "bc" not in flow.initialized
