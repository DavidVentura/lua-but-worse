"""Reads that miss their table and go on through metatables' __index tables that nothing can change, and what the
analyses must prove for them: which globals hold their value before anything reads them, and which tables surely
have a metatable."""
from test_lbw_valueflow import sites, solved, variable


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


def constructor_sites(flow, infos, function_name, name):
    return sites(flow.variable(variable(infos, function_name, name)))


def test_a_table_handed_to_a_function_that_gives_it_a_metatable_has_one_from_the_start():
    flow, infos = solved('''
    mt={__index=_ENV}
    function envtable(t) return setmetatable(t, mt) end
    Class={}
    Class.__index=Class
    function Class:new(o)
      setmetatable(o, self)
      add(objects, o)
      return o
    end
    objects={}
    function main()
      local a=envtable{x=1}
      local b=Class:new{x=2}
      return 0
    end
    ''')
    assert constructor_sites(flow, infos, "main", "a") <= flow.metatabled
    assert constructor_sites(flow, infos, "main", "b") <= flow.metatabled


def test_a_function_that_may_not_give_the_table_a_metatable_or_shows_it_first_gives_none():
    flow, infos = solved('''
    mt={}
    function maybe(t) if rnd(2)<1 then setmetatable(t, mt) end return t end
    function ping() seen=last end
    function shown(t) last=t ping() setmetatable(t, mt) return t end
    function read(t) local v=t.x setmetatable(t, mt) return t end
    function main()
      local a=maybe{}
      local b=shown{}
      local c=read{x=1}
      return 0
    end
    ''')
    assert not constructor_sites(flow, infos, "main", "a") & flow.metatabled
    assert not constructor_sites(flow, infos, "main", "b") & flow.metatabled
    # a read before it has one finds it without
    assert not constructor_sites(flow, infos, "main", "c") & flow.metatabled
