import pytest

from lbw.cartfold import Folding
from lbw.codegen import CartGen
from lbw.compile import builtins_from, compile_source
from lbw.effect_facts import CapturedTable, GlobalTable, Parameter, Reached, UNKNOWN_TABLE
from lbw.parser import parse
from lbw.resolve import GlobalRef, resolve
from lbw.lattice import NUM
from conftest import EVALUATOR


def summaries(source: str):
    tree = parse(source)
    res = resolve(tree)
    # these look at calls of the cart's own functions, which on constants would be worked out at compile time instead
    cart = CartGen(tree, res, builtins_from(EVALUATOR, []), [], "test.lua", True, folding=Folding.BUILTINS)
    functions = {info.node.name: info for info, _ in cart.function_bodies() if info.node is not None}
    effects = {name: cart.type_summaries.functions[info.index].effect for name, info in functions.items()}
    return effects, cart, functions


def test_global_reads_and_reassignments_are_separate():
    found, _, _ = summaries("""
    function read() return speed + 1 end
    function write() other = 2 end
    function main() speed = 3 read() write() end
    """)
    assert GlobalRef("speed") in found["read"].global_reads
    assert found["read"].preserves_values
    assert found["write"].global_writes == frozenset({GlobalRef("other")})
    assert not found["write"].preserves_values


def test_reassigning_a_parameter_does_not_mutate_the_callers_binding():
    found, _, _ = summaries("""
    function change(value) value = "changed" return value end
    function main() change(1) end
    """)
    assert found["change"].preserves_values
    assert not found["change"].global_writes
    assert not found["change"].table_writes


def test_table_writes_follow_parameter_aliases_and_transitive_calls():
    found, _, _ = summaries("""
    function leaf(t) rawset(t, "x", 1) end
    function middle(a, b) local alias = b leaf(alias) end
    function main() middle({}, {}) end
    """)
    assert found["leaf"].table_writes == frozenset({Parameter(0)})
    assert found["middle"].table_writes == frozenset({Parameter(1)})
    assert not found["middle"].global_writes
    assert not found["middle"].preserves_values


def test_global_table_mutation_does_not_reassign_the_binding():
    found, _, _ = summaries("""
    function mutate() shared.x = 1 end
    function main() shared = {} mutate() end
    """)
    assert found["mutate"].table_writes == frozenset({GlobalTable(GlobalRef("shared"))})
    assert not found["mutate"].global_writes


def test_fresh_construction_preserves_existing_values_and_records_allocation():
    found, _, _ = summaries("""
    function build() local t = {} local alias = t alias.x = 1 return t end
    function main() build() end
    """)
    assert found["build"].preserves_values
    assert found["build"].allocates


def test_recursion_reaches_a_fixed_point():
    found, _, _ = summaries("""
    function a(n) if n > 0 then b(n - 1) end end
    function b(n) changed = 1 a(n) end
    function main() a(2) end
    """)
    assert found["a"].global_writes == found["b"].global_writes == frozenset({GlobalRef("changed")})


def test_callbacks_suspension_and_unknown_targets_propagate():
    found, _, _ = summaries("""
    function invoke(f) f() end
    function visit(t, f) local each = foreach return each(t, f) end
    function wait() yield() end
    function wrapper() wait() end
    function main() local co=cocreate(wrapper) coresume(co) visit({}, unknown) invoke(unknown) end
    """)
    assert not found["invoke"].unknown
    assert found["invoke"].may_error
    assert found["visit"].callbacks
    assert found["wrapper"].suspends
    assert not found["wrapper"].preserves_values


def test_captured_bindings_and_tables_remain_mutable():
    found, _, _ = summaries("""
    local cell = 1
    local table = {}
    function replace() cell = 2 end
    function mutate() table.x = 1 end
    function main() replace() mutate() end
    """)
    assert {var.name for var in found["replace"].captured_writes} == {"cell"}
    assert any(isinstance(root, CapturedTable) for root in found["mutate"].table_writes)
    assert not found["replace"].preserves_values
    assert not found["mutate"].preserves_values


def test_an_operator_has_its_metamethods_effects_but_numeric_operands_have_none():
    found, _, _ = summaries("""
    meta = {__add = function() changed = 1 return 0 end}
    setmetatable({}, meta)
    function generic(a, b) return a + b end
    function numeric() return 1 + 2 end
    function main() generic(setmetatable({}, meta), 1) numeric() end
    """)
    assert {binding.name for binding in found["generic"].global_writes} == {"changed"}
    assert not found["generic"].preserves_values
    assert not found["numeric"].global_writes
    assert found["numeric"].preserves_values


def test_external_effects_are_not_treated_as_lua_mutation():
    found, _, _ = summaries("""
    function report() printh(rnd()) end
    function main() report() end
    """)
    assert found["report"].external
    assert found["report"].preserves_values
    assert found["report"].may_error


def test_narrowing_survives_harmless_calls_and_unrelated_global_writes():
    _, cart, functions = summaries("""
    function report() printh("reported") end
    function change() other = "changed" end
    function probe(v)
        shared = v
        report()
        local n = change() or shared
        return shared + 1
    end
    function main() probe(rnd(1)) end
    """)
    info = functions["probe"]
    analysis = cart.analyses.body(info.index)
    returned = info.node.body.stmts[-1].values[0].left
    assert analysis.type_of(returned, cart.res) == NUM


def test_callback_builtins_keep_arguments_owned(tmp_path, run_cart):
    source = """
    meta = {__eq = function(a, b) list = nil return true end}
    function main()
        local obj = setmetatable({}, meta)
        list = {obj}
        del(list, obj)
    end
    """
    generated = compile_source(EVALUATOR, source, test_hooks=True)
    assert "rt_bi_del(NULL, 0," in generated
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr


def test_table_mutations_preserve_scalar_binding_facts():
    _, cart, functions = summaries("""
    container = {}
    function mutate(t) t.x = "changed" end
    function probe(v)
        shared = v
        mutate(container)
        return shared + 1
    end
    function main() probe(rnd(1)) end
    """)
    info = functions["probe"]
    analysis = cart.analyses.body(info.index)
    assert analysis.type_of(info.node.body.stmts[-1].values[0].left, cart.res) == NUM


def test_effectful_arguments_are_not_hidden_by_a_harmless_callee():
    _, cart, functions = summaries("""
    function harmless(x) return 1 end
    function change() shared = "changed" return 0 end
    function probe()
        shared = 1
        harmless(change())
        return shared
    end
    function main() probe() end
    """)
    info = functions["probe"]
    analysis = cart.analyses.body(info.index)
    assert analysis.type_of(info.node.body.stmts[-1].values[0], cart.res) != NUM


@pytest.mark.parametrize("operation", [
    'change()',
    'rawset(_ENV, "shared", "changed")',
    'rawset(_ENV, tostring(rnd()), "changed")',
    'local value = setmetatable({}, {__index=change}).x',
    'local value = setmetatable({}, {__add=change}) + 1',
])
def test_global_narrowing_is_invalidated_by_reachable_writes(operation):
    _, cart, functions = summaries(f'''
    function change() shared = "changed" return 0 end
    function probe()
        shared = 1
        {operation}
        return shared
    end
    function main() probe() end
    ''')
    info = functions["probe"]
    analysis = cart.analyses.body(info.index)
    assert analysis.type_of(info.node.body.stmts[-1].values[0], cart.res) != NUM


def test_all_loops_can_call_eq_and_pairs_loops_can_call_pairs():
    found, _, _ = summaries("""
    meta = {__eq = function() changed = 1 return false end, __pairs = function() return next end}
    setmetatable({}, meta)
    function scan(list) for v in all(list) do end end
    function walk(t) for k, v in pairs(t) do end end
    function main() scan({setmetatable({}, meta)}) walk(setmetatable({}, meta)) end
    """)
    assert found["scan"].callbacks
    assert found["walk"].callbacks


def test_either_side_of_or_can_be_written():
    found, _, _ = summaries("""
    function write(a, b) local t = a or b t.x = 1 end
    function main() write({}, {}) write(nil, {}) end
    """)
    assert found["write"].table_writes == frozenset({Parameter(0), Parameter(1)})


def test_a_table_reached_through_a_field_of_one_built_by_the_caller_may_be_older_than_it():
    found, _, _ = summaries("""
    function leaf(t) t.child.x = 1 end
    function own(t) t.x = 1 end
    function wrap(old) local t = {child = old} leaf(t) own(t) end
    function main() wrap({}) end
    """)
    assert found["leaf"].table_writes == frozenset({Reached(0)})
    assert UNKNOWN_TABLE in found["wrap"].table_writes
    assert not found["wrap"].preserves_values


def test_a_chain_of_calls_takes_in_each_callee_once_it_settled(monkeypatch):
    # every function calls the next: settling them all together, round after round, took in each call again at
    # every round, as many rounds as the chain is long
    from lbw import effects
    instantiated = 0
    instantiate = effects.FunctionEffects.instantiate

    def counted(self, effect, arguments):
        nonlocal instantiated
        instantiated += 1
        return instantiate(self, effect, arguments)
    monkeypatch.setattr(effects.FunctionEffects, "instantiate", counted)
    depth = 60
    chain = "\n".join(f"function f{i}(t) t.x{i} = {i} f{i + 1}(t) end" for i in range(depth))
    found, _, _ = summaries(f"""
    {chain}
    function f{depth}(t) t.last = 1 end
    function main() f0({{}}) end
    """)
    assert Parameter(0) in found["f0"].table_writes
    assert instantiated < 4 * depth
