"""Which argument positions a function's contexts are keyed by, and which functions keep a context per call site."""
from lbw import valueflow
from lbw.demand import relevance
from test_lbw_valueflow import function, solved, solving, parse, resolve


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
    monkeypatch.setattr(valueflow, "KEY_VALUES", 1)
    flow, infos = solved(GROWING)
    f = function(infos, "f").index
    contexts = flow.function_contexts[f]
    assert [context.site[0] for context in contexts] == ["call"]
    # the context the call entered before is out of the solution: what it found, the call site's context found too
    retired = [context for context in solvers[-1].retired if context.function == f]
    assert retired
    assert not any(key[1] in retired for key in flow.bits if len(key) > 1)


def test_a_function_keyed_by_the_tables_its_own_contexts_make_has_few_contexts():
    flow, infos = solved('''
    function f(t, n) if n > 0 then local u = {t} f(u, n - 1) printh(u[1]) end end
    function main() f({}, 10) end
    ''')
    assert len(flow.function_contexts[function(infos, "f").index]) <= 2 + valueflow.KEY_DEPTH
