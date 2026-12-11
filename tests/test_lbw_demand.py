"""Which argument positions a function's contexts are keyed by, and the clones of the tables factories hand back."""
import pytest

from lbw import valueflow
from lbw.valueflow import Num, Primitive, Str, Table
from lbw.demand import relevance
from test_lbw_valueflow import function, solved, solving, parse, resolve, variable


def found(src: str):
    tree = parse(src)
    res = resolve(tree)
    functions = solving(tree, res, ())[1]
    infos = valueflow._infos(res)
    return relevance(functions), infos


def test_a_position_only_stored_into_a_table_the_function_did_not_build_keys_no_context():
    result, infos = found('''
    function put(t, k, v) t[k] = v end
    function main() local t = {} put(t, "a", 1) put(t, "b", "x") return t end
    ''')
    assert result.positions[function(infos, "put").index] == frozenset({0, 1})


def test_inspected_returned_and_stored_into_its_own_tables_are_positions_that_key_contexts():
    result, infos = found('''
    function f(a, b, c, d, e)
      if a then print(b.x) end
      local t = {d}
      return c, t
    end
    function main() return f(1, {x=1}, 3, 4, 5) end
    ''')
    assert result.positions[function(infos, "f").index] == frozenset({0, 1, 2, 3})


def test_a_position_passed_on_keys_contexts_where_the_callee_inspects_it():
    result, infos = found('''
    function g(p, q) return p end
    function f(a, b) g(a, b) end
    function main() f(1, 2) end
    ''')
    assert result.positions[function(infos, "g").index] == frozenset({0})
    assert result.positions[function(infos, "f").index] == frozenset({0})


def test_a_position_stored_into_a_global_the_function_reads_back_keys_contexts():
    # what a context writes to a global, it reads back itself, rather than what every caller wrote
    result, infos = found('''
    function switch(c) current = c if current.focus then current.focus() end end
    function put(c) current = c end
    function main() switch({}) put({}) end
    ''')
    assert result.positions[function(infos, "switch").index] == frozenset({0})
    assert result.positions[function(infos, "put").index] == frozenset()


def test_a_function_returning_a_table_it_built_is_a_factory():
    result, infos = found('''
    function v(x, y) local r = {x, y} return r end
    function w(x) return setmetatable({x}, {}) end
    function u(t) t.x = 1 return t end
    function main() return v(1, 2), w(1), u({}) end
    ''')
    assert function(infos, "v").index in result.factories
    assert function(infos, "w").index in result.factories
    assert function(infos, "u").index not in result.factories


def test_calls_with_the_same_arguments_where_the_callee_looks_share_a_context():
    flow, infos = solved('''
    function put(t, k, v) t[k] = v end
    function main()
      local t = {}
      put(t, "a", 1)
      put(t, "a", "x")
      put(t, "b", true)
      return t
    end
    ''')
    put = function(infos, "put").index
    assert len(flow.function_contexts[put]) == 2


GROWING = '''
function f(t) return t.x end
function main()
  local t={x=1}
  for i=1,3 do
    printh(f(t))
    t={x=t}
  end
end
'''


def test_a_context_only_one_call_entered_grows_with_what_the_call_passes():
    flow, infos = solved(GROWING)
    f = function(infos, "f").index
    contexts = flow.function_contexts[f]
    assert len(contexts) == 1
    assert contexts[0].site[0] == "facts"


def test_a_call_whose_key_would_name_too_many_values_runs_in_a_context_of_its_call_site(monkeypatch):
    solvers = []
    init = valueflow._Solver.__init__

    def capture(self, *arguments):
        solvers.append(self)
        init(self, *arguments)
    monkeypatch.setattr(valueflow._Solver, "__init__", capture)
    # the test looks at the solver once solved, which empties it
    monkeypatch.setattr(valueflow._Solver, "release", lambda self: None)
    monkeypatch.setattr(valueflow, "KEY_VALUES", 1)
    flow, infos = solved(GROWING)
    f = function(infos, "f").index
    contexts = flow.function_contexts[f]
    assert [context.site[0] for context in contexts] == ["call"]
    # the context the call entered before is out of the solution: what it found, the call site's context found too
    retired = [context for context in solvers[-1].retired if context.function == f]
    assert retired
    published = flow.sets
    assert not any(key[0] in retired for key in [*published.context_values, *published.bundle_positions,
                                                 *published.parameters, *published.context_results,
                                                 *published.call_counts])
    assert not any(key[2] in retired for key in published.access_handlers)
    assert not set(retired) & (published.coroutine_contexts | set(published.return_counts))


def test_a_context_whose_calls_leave_it_in_different_rounds_is_retired_once_the_last_leaves(monkeypatch):
    # both calls of f share a context until each one's key grows: the first's once the loop comes round, the
    # second's a round later, once g's call has entered a context of what a holds then; kept, the shared context
    # would hold both numbers, which together are any number
    monkeypatch.setattr(valueflow, "KEY_VALUES", 1)
    flow, infos = solved('''
    function f(t, o) sink[1] = o return t.n end
    function g(t) return t end
    function main()
      sink = {}
      local a = {n={}}
      local b = a
      for i=1,3 do
        f(a, 0)
        f(b, 1)
        b = g(a)
        a = a.n
      end
    end
    ''')
    contexts = flow.function_contexts[function(infos, "f").index]
    assert [context.site[0] for context in contexts] == ["call", "call"]
    assert {flow.context_parameter(context, 1) for context in contexts} == {frozenset({Num(0)}), frozenset({Num(1 << 16)})}


def test_a_function_keyed_by_the_tables_its_own_contexts_make_has_few_contexts():
    flow, infos = solved('''
    function f(t, n) if n > 0 then local u = {t} f(u, n - 1) printh(u[1]) end end
    function main() f({}, 10) end
    ''')
    assert len(flow.function_contexts[function(infos, "f").index]) <= 2 + valueflow.KEY_DEPTH


def solved_in(src: str, order: valueflow.WorklistOrder):
    tree = parse(src)
    res = resolve(tree)
    arguments = solving(tree, res, ())
    return valueflow.solve(*arguments[:-2], order, arguments[-1]), valueflow._infos(res)


ORDERS = (valueflow.Worklist.QUEUED, valueflow.Worklist.REVERSED, valueflow.Shuffled(1))


@pytest.mark.parametrize("order", ORDERS)
def test_calls_of_a_factory_with_the_same_arguments_share_a_context_and_each_get_their_own_table(order):
    flow, infos = solved_in('''
    function new(x) return {x=x} end
    function main()
      local p=new(1)
      p.k="s"
      local q=new(2)
      local v=q.k
      return p, v
    end
    ''', order)
    assert [context.site[0] for context in flow.function_contexts[function(infos, "new").index]] == ["facts"]
    assert flow.variable(variable(infos, "main", "v")) == {Primitive.NIL}


KEPT = {
    "global": "function new(x) local t={x=x} last=t return t end",
    "global handed back": "function new(x) last={x=x} return last end",
    "given table": "function new(x) local t={} add(given, t) return t end",
    "closure": "function new(x) local t={} getter=function() return t end return t end",
}


@pytest.mark.parametrize("factory", KEPT.values(), ids=KEPT.keys())
def test_a_factory_whose_tables_can_be_kept_elsewhere_keeps_a_context_per_call_site(factory):
    src = factory + '''
    given={}
    function main()
      local p=new(1)
      p.k="s"
      local q=new(2)
      return p, q.k
    end
    '''
    result, _ = found(src)
    flow, infos = solved(src)
    new = function(infos, "new").index
    assert new in result.kept
    assert [context.site[0] for context in flow.function_contexts[new]] == ["call", "call"]


@pytest.mark.parametrize("order", ORDERS)
def test_a_table_a_factory_table_holds_is_each_call_sites_own(order):
    flow, infos = solved_in('''
    function new() return {list={}} end
    function main()
      local p=new()
      p.list.k="s"
      local q=new()
      local v=q.list.k
      return p, v
    end
    ''', order)
    assert [context.site[0] for context in flow.function_contexts[function(infos, "new").index]] == ["facts"]
    assert flow.variable(variable(infos, "main", "v")) == {Primitive.NIL}


@pytest.mark.parametrize("order", ORDERS)
def test_a_table_a_factory_table_holds_escapes_with_it(order):
    flow, infos = solved_in('''
    mt={__newindex=function(t, k, v) last=t rawset(t, k, v) end}
    function new() return setmetatable({list={}}, mt) end
    function main()
      local p=new()
      p.x=1
      last.list.k="s"
      local v=p.list.k
      return p, v
    end
    ''', order)
    assert [context.site[0] for context in flow.function_contexts[function(infos, "new").index]] == ["facts"]
    assert Str(b"s") in flow.variable(variable(infos, "main", "v"))


@pytest.mark.parametrize("order", ORDERS)
def test_a_factory_table_a_metamethod_keeps_is_one_with_each_call_sites_table(order):
    # only the solve finds that the table's __newindex keeps it
    flow, infos = solved_in('''
    mt={__newindex=function(t, k, v) last=t rawset(t, k, v) end}
    function new(x) local t=setmetatable({}, mt) t.x=x return t end
    function main()
      local p=new(1)
      p.k="s"
      local q=new(2)
      local v, w=q.k, last.k
      return p, v, w
    end
    ''', order)
    assert [context.site[0] for context in flow.function_contexts[function(infos, "new").index]] == ["facts"]
    assert Str(b"s") in flow.variable(variable(infos, "main", "v"))
    assert Str(b"s") in flow.variable(variable(infos, "main", "w"))


def test_a_table_a_factory_context_made_passed_back_into_that_context_is_one_with_its_clones(monkeypatch):
    solvers = []
    init = valueflow._Solver.__init__

    def capture(self, *arguments):
        solvers.append(self)
        init(self, *arguments)
    monkeypatch.setattr(valueflow._Solver, "__init__", capture)
    # the test looks at the solver once solved, which empties it
    monkeypatch.setattr(valueflow._Solver, "release", lambda self: None)
    # a key names every table by its constructor, so the context making one is the one its own tables enter
    monkeypatch.setattr(valueflow, "KEY_DEPTH", 0)
    solved('''
    function f(t, n)
      local u={}
      if n==0 then return t end
      local r=f(u, n-1)
      r.k="s"
      printh(u.k)
      return u
    end
    function main() f("top", 3) end
    ''')
    solver = solvers[-1]
    entered = [site for site, context in solver.made_sites.items()
               if any(Table(site) in solver.held(node) for node in solver.positions(("context args", context)))]
    assert entered
    assert all(site in solver.escaped for site in entered)


@pytest.mark.parametrize("order", ORDERS)
def test_a_factory_table_given_to_setmetatable_is_each_call_sites_own(order):
    flow, infos = solved_in('''
    mt={}
    function new(x) return setmetatable({x=x}, mt) end
    function main()
      local p=new(1)
      p.k="s"
      local q=new(1)
      local v=q.k
      return p, v
    end
    ''', order)
    assert flow.variable(variable(infos, "main", "v")) == {Primitive.NIL}
