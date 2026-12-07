from dataclasses import replace

import pytest

from lbw import ir
from lbw.resolve import LocalRef, Resolution, Var, FunctionInfo
from lbw.codegen import direct_calls
from lbw.lattice import ANY, BOOL, NIL, NUM, STR, TypeSummaries
from test_lbw_types import analysis_of_first, analyze_function, infer
from test_lbw_narrowing import reads
from test_lbw_top5 import CONSOLE
from conftest import NO_FOLDING


def test_types_follow_ir_values_without_a_source_tree():
    info = FunctionInfo(None, None, 0)
    var = Var('value', info, 1, 0)
    binding = LocalRef(var)
    number, first, text, second = (ir.Value(i) for i in range(1, 5))
    function = ir.Function(info.index, (), False, (
        ir.Block(0, (ir.Constant(number, 65536), ir.Store(binding, number), ir.Load(first, binding),
                     ir.Constant(text, b'later'), ir.Store(binding, text), ir.Load(second, binding)),
                 ir.Return(ir.Arguments((first, second)))),), {binding: ()}, False)
    resolution = Resolution(info, {}, {}, {}, set(), {})
    analysis = analyze_function(resolution, lambda name: False, TypeSummaries(), {}, function)
    assert analysis.var_types[id(var)] == NUM | STR
    assert analysis.get(first) == NUM
    assert analysis.get(second) == STR


def test_reassigned_bindings_do_not_change_saved_values():
    info, analysis, res = analysis_of_first('''
    function probe()
        local x=1
        local saved=x
        x="later"
        return saved,x
    end
    ''')
    returned = info.node.body.stmts[-1].values
    assert [analysis.type_of(value, res) for value in returned] == [NUM, STR]


def test_short_circuit_guards_refine_both_operands():
    assert reads('''
    function probe(x,y)
        if type(x)=="number" and type(y)=="number" then
            printh(x+y)
        end
    end
    ''', 'x') == [ANY, NUM]


def test_short_circuit_callback_cannot_refine_an_earlier_global_read():
    found = reads('''
    function probe()
        shared=1
        if shared and change() then printh(shared) end
    end
    function change() shared="changed" return true end
    function _update() probe() end
    ''', 'shared')
    assert found[-1] & STR


def test_complete_return_branches_do_not_add_a_nil_result():
    _, _, summaries, known, _ = infer('''
    function choose(flag)
        if flag then return 1 else return 2 end
    end
    function _update() choose(true) end
    ''')
    assert summaries.functions[known['choose'].index].result.types == NUM


def test_global_initialization_merges_all_paths():
    _, _, summaries, _, _ = infer('''
    function _init()
        if flag then shared=1 else shared=2 end
    end
    function _update() printh(shared) end
    ''')
    assert summaries.globals['shared'] == NUM


def test_startup_callback_keeps_prior_reads_nullable():
    _, _, summaries, _, _ = infer('''
    function external() printh(after) end
    function _init()
        before=1
        local callback=external
        callback()
        after=2
    end
    ''')
    assert summaries.globals['before'] == NUM
    assert summaries.globals['after'] == NUM | NIL


@pytest.mark.parametrize('operator', ['@', '%', '$'])
def test_memory_reads_are_numeric(operator):
    info, analysis, _ = analysis_of_first(f'function probe() local n={operator}0 return n end')
    assert id(info.locals[0]) in analysis.numeric_vars()


@pytest.mark.parametrize('assignment', [
    'local a,b=pair()',
    'local a,b=0,{} a,b=pair()',
    'local prefix,a,b=9,pair()',
])
def test_multiple_results_keep_reference_results_with_numeric_locals(assignment, tmp_path, run_cart):
    run = run_cart('''
    function pair() return 7,{x=8} end
    function main()
    ''' + assignment + '''
        printh(a)
        printh(b.x)
        return 0
    end
    ''', tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['7', '8']


def test_boxed_numeric_parameters_remain_dynamic(tmp_path, run_cart):
    run = run_cart('''
    function probe(x)
        local function change() x="changed" end
        change()
        return x
    end
    function main() printh(probe(1)) return 0 end
    ''', tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['changed']


@pytest.mark.parametrize('operator,expected', [('^^', '6'), ('&', '1'), ('|', '7'), ('<<', '40'), ('>>', '0.625')])
def test_numeric_compound_operators_use_lowered_types(operator, expected, tmp_path, run_cart):
    run = run_cart('function main() local x=5 x' + operator + '=3 printh(x) return 0 end', tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == [expected]


def test_nonreturning_chunk_keeps_initial_globals_numeric():
    _, _, summaries, _, _ = infer('''
    counter=1
    ::frame::
    printh(counter)
    counter+=1
    goto frame
    ''')
    assert summaries.globals['counter'] == NUM


def test_direct_builtin_calls_take_the_type_of_the_entry_they_reach():
    _, res, found, known, _ = infer('''
    function probe(...)
        return btn(), btn(0), print("a"), print("a", 1, 2), btn(...)
    end
    function _update() probe(0) probe() end
    ''')
    summaries = replace(found, direct=direct_calls(CONSOLE[0], CONSOLE[3]))
    func = res.main.children[0]
    analysis = analyze_function(res, lambda name: True, summaries, known,
        ir.lower(res, [(func, func.node.body)], known, lambda name: True, NO_FOLDING)[func.index])
    returned = func.node.body.stmts[-1].values
    assert [analysis.type_of(value, res) for value in returned] == [NUM, BOOL, NUM, NUM, NIL | BOOL | NUM]
