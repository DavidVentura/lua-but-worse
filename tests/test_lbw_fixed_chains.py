"""Reads that miss their table and go on through metatables that always hold a table as __index, and what the
analyses must prove for them: which globals hold their value before anything reads them, and which tables surely
have a metatable."""
import re

from lbw.compile import compile_source
from conftest import EVALUATOR
from test_lbw_lending import MODES, check, function_body
from test_lbw_valueflow import sites, solved, variable

WALK = re.compile(r"rt_(or_)?inherit\(")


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


@MODES
def test_objects_whose_index_is_the_global_table_read_the_globals_slots(tmp_path, run_cart, kind_checks):
    source = '''
    SPEED,G_frames=3,0
    env_mt={__index=_ENV,__newindex=function(t,k,v) rawset(sub(k,1,2)=="G_" and _ENV or t,k,v) end}
    function envtable(t) return setmetatable(t,env_mt) end
    function step(_ENV)
      x+=SPEED
      G_frames+=1
      steps=(steps or 0)+1
    end
    function main()
      local o=envtable{x=1}
      step(o) step(o)
      printh(o.x.." "..G_frames.." "..o.steps.." "..tostr(rawget(o,"G_frames")).." "..abs(-SPEED))
      return 0
    end
    '''
    step = function_body(compile_source(EVALUATOR, source, test_hooks=True, kind_checks=kind_checks), "step")
    assert not WALK.search(step) and re.search(r"G\[\d+\]", step)
    check(source, tmp_path, run_cart, kind_checks, ['7 2 2 [nil] 3'])


@MODES
def test_instances_read_methods_and_defaults_from_their_class_and_its_base(tmp_path, run_cart, kind_checks):
    source = '''
    Base={hp=10,kind="base"}
    Base.__index=Base
    function Base:describe() return self.kind.." "..self.hp end
    Class=setmetatable({kind="class"},{__index=Base})
    Class.__index=Class
    function Class:heal(n) self.hp+=n end
    function new(hp) return setmetatable({hp=hp},{__index=Class}) end
    function main()
      local a,b=new(nil),new(4)
      a:heal(1) b:heal(2)
      printh(a:describe().." "..b:describe())
      Class.kind="changed"
      Base.hp=20
      local c=new(nil)
      printh(c:describe().." "..a.hp)
      return 0
    end
    '''
    main = function_body(compile_source(EVALUATOR, source, test_hooks=True, kind_checks=kind_checks), "main")
    describe = function_body(compile_source(EVALUATOR, source, test_hooks=True, kind_checks=kind_checks), "Base_describe")
    for body in (main, describe):
        assert not WALK.search(body)
    check(source, tmp_path, run_cart, kind_checks, ['class 11 class 6', 'changed 20 11'])


@MODES
def test_a_chain_something_can_break_stays_a_walk(tmp_path, run_cart, kind_checks):
    source = '''
    A={name="a"} A.__index=A
    B={name="b"} B.__index=B
    mt={__index=A}
    gone={__index=A}
    function main()
      -- __index can become another table: still read straight from the metatable's
      local o=setmetatable({},mt)
      printh(o.name)
      if rnd(1)<2 then mt.__index=B end
      printh(o.name)
      -- a metatable that can lose its __index
      local q=setmetatable({},gone)
      printh(q.name)
      if rnd(1)<2 then gone.__index=nil end
      printh(tostr(q.name))
      -- a table that may have no metatable reads nil where it has none
      local p,r={},{}
      if rnd(1)<2 then setmetatable(p,A) end
      printh(p.name)
      printh(tostr(r.name))
      return 0
    end
    '''
    code = compile_source(EVALUATOR, source, test_hooks=True, kind_checks=kind_checks)
    main = function_body(code, "main")
    assert code.count("rt_has_meta(") == 1 and len(re.findall(r"CHAIN\d+\(", main)) == 3
    assert len(WALK.findall(main)) == 2
    check(source, tmp_path, run_cart, kind_checks, ['a', 'b', 'a', '[nil]', 'a', '[nil]'])


@MODES
def test_reads_whose_chains_differ_only_in_where_their_keys_are_share_a_function(tmp_path, run_cart, kind_checks):
    source = '''
    -- numbers and truths the flow can't tell, which it would read as constants without a chain
    Class={a=flr(rnd())+1,b=flr(rnd())+2,c=flr(rnd())+3,d=rnd()<2,e=rnd()<0}
    Class.__index=Class
    function Class.f() return 10 end
    function Class.g() return 20 end
    function new() return setmetatable({},Class) end
    function main()
      local o=new()
      local f,g=o.f,o.g
      printh(o.a+o.b+o.c.." "..tostr(o.d).." "..tostr(o.e).." "..f()+g())
      return 0
    end
    '''
    code = compile_source(EVALUATOR, source, test_hooks=True, kind_checks=kind_checks)
    calls = re.findall(r"(CHAIN\d+)\(", function_body(code, "main"))
    # numbers, functions and truths read differently, each in one function for all the keys of its kind
    assert len(calls) == 7 and len(set(calls)) == 3
    assert len(re.findall(r"^static inline rt_value CHAIN\d+\(", code, re.M)) == 3
    check(source, tmp_path, run_cart, kind_checks, ['6 true false 30'])
