from dataclasses import replace

import pytest

from lbw import ir
from lbw.lattice import NIL, NUM, STR, Body, TypeSummaries
from lbw.resolve import FunctionInfo, LocalRef, Resolution, Var
from lbw.results import ResultCount
from lbw.types import FunctionAnalyses
from lbw.valueflow import EntryMode, ExplicitRoot, Primitive, Str, solve_roots
from conftest import EVALUATOR


@pytest.fixture
def contextual():
    info = FunctionInfo(None, None)
    var = Var('argument', info, 1, 0)
    info.params.append(var)
    binding = LocalRef(var)
    value = ir.Value(1)
    function = ir.Function(id(info), (binding,), False, (
        ir.Block(0, (ir.Load(value, binding),), ir.Return(ir.Arguments((value,)))),), {binding: ()}, False)
    resolution = Resolution(info, {}, {}, {}, set(), {})
    roots = (ExplicitRoot(id(info), (frozenset({Primitive.NUMBER}),), EntryMode.DIRECT, ResultCount(1)),
             ExplicitRoot(id(info), (frozenset({Str(b'text')}),), EntryMode.GENERIC, ResultCount(1)))
    flow = solve_roots(resolution, {id(info): function}, lambda _: False, {}, {}, roots, frozenset())
    summaries = TypeSummaries(flow=flow)
    analyses = FunctionAnalyses(resolution, {id(info): function}, summaries)
    return function, analyses, summaries, value, resolution


def test_repeated_consumers_share_the_solved_body_without_running_solver(contextual, monkeypatch):
    from lbw.valueflow import _Solver

    function, analyses, summaries, value, resolution = contextual
    monkeypatch.setattr(_Solver, 'run', lambda _: pytest.fail('projection must not run the solver'))
    first = analyses.body(function.index)
    assert analyses.body(function.index) is first
    assert first.get(value) == NUM | STR
    with pytest.raises(TypeError):
        first.values[value] = NUM
    analyses.rewrite({function.index: function})
    assert analyses.body(function.index) is first


def test_body_contracts_project_matching_contexts_and_reject_mismatches(contextual):
    function, analyses, _, value, _ = contextual
    generic = analyses.body(function.index, Body.GENERIC)
    direct = analyses.body(function.index, Body.DIRECT)
    assert generic.get(value) == NUM | STR
    assert direct.get(value) == NUM
    assert analyses.body(function.index, Body.DIRECT) is direct


def test_new_generation_or_ir_revision_replaces_the_projected_body(contextual):
    function, analyses, summaries, _, resolution = contextual
    first = analyses.body(function.index)
    next_generation = FunctionAnalyses(resolution, {function.index: function}, summaries)
    assert next_generation.body(function.index) is not first
    rewritten = replace(function)
    analyses.rewrite({function.index: rewritten})
    assert analyses.body(function.index) is not first


def test_unreached_body_has_no_fabricated_entry_or_values():
    main = FunctionInfo(None, None)
    child = FunctionInfo(None, main)
    main.children.append(child)
    var = Var('argument', child, 1, 0)
    child.params.append(var)
    binding = LocalRef(var)
    caller = ir.Function(id(main), (), False, (ir.Block(0, (), ir.Return(ir.Arguments(()))),), {}, False)
    unused = ir.Function(id(child), (binding,), False, (ir.Block(0, (), ir.Unreachable()),), {binding: ()}, False)
    resolution = Resolution(main, {1: child}, {}, {}, set(), {})
    root = ExplicitRoot(id(main), (), EntryMode.GENERIC, ResultCount(0))
    flow = solve_roots(resolution, {id(main): caller, id(child): unused}, lambda _: False, {}, {}, (root,), frozenset())
    analyses = FunctionAnalyses(resolution, {id(main): caller, id(child): unused}, TypeSummaries(flow=flow))
    empty = analyses.body(id(child))
    assert not empty.initial and not empty.values and not empty.var_types
    with pytest.raises(KeyError):
        analyses.body(id(main), Body.DIRECT)


def test_nonreturning_call_has_no_fabricated_cardinality():
    info = FunctionInfo(None, None)
    value = ir.Value(1)
    function = ir.Function(id(info), (), False, (
        ir.Block(0, (ir.Call(value, ir.Direct(id(info)), ir.Arguments(()), ir.Source(1, ())),),
                 ir.Unreachable()),), {}, False)
    resolution = Resolution(info, {}, {}, {}, set(), {})
    root = ExplicitRoot(id(info), (), EntryMode.DIRECT, ResultCount(0))
    flow = solve_roots(resolution, {id(info): function}, lambda _: False, {}, {}, (root,), frozenset())
    analyses = FunctionAnalyses(resolution, {id(info): function}, TypeSummaries(flow=flow))
    facts = analyses.body(id(info))
    assert facts.counts[value] is None
    with pytest.raises(ValueError, match='nonreturning'):
        facts.count(value)


def test_bundle_arguments_use_each_cfe_result_position():
    main = FunctionInfo(None, None)
    callee = FunctionInfo(None, main)
    main.children.append(callee)
    number, text, call = ir.Value(1), ir.Value(2), ir.Value(3)
    target = ir.Function(id(callee), (), False, (
        ir.Block(0, (ir.Constant(number, 65536), ir.Constant(text, b'text')),
                 ir.Return(ir.Arguments((number, text)))),), {}, False)
    caller = ir.Function(id(main), (), False, (
        ir.Block(0, (ir.Call(call, ir.Direct(id(callee)), ir.Arguments(()), ir.Source(1, ())),),
                 ir.Return(ir.Arguments((), call))),), {}, False)
    resolution = Resolution(main, {1: callee}, {}, {}, set(), {})
    root = ExplicitRoot(id(main), (), EntryMode.DIRECT, ResultCount(0))
    flow = solve_roots(resolution, {id(main): caller, id(callee): target}, lambda _: False, {}, {}, (root,), frozenset())
    analyses = FunctionAnalyses(resolution, {id(main): caller, id(callee): target}, TypeSummaries(flow=flow))
    facts = analyses.body(id(main))
    assert facts.count(call) == ResultCount(2)
    assert facts.arguments(ir.Arguments((), call), 3) == [NUM, STR, NIL]
    unchanged = analyses.body(id(callee))
    analyses.rewrite({id(main): replace(caller), id(callee): target})
    assert analyses.body(id(main)) is not facts
    assert analyses.body(id(callee)) is unchanged


def test_constructor_growth_keeps_the_one_value_flow(monkeypatch):
    from lbw import valueflow
    from lbw.compile import compile_source

    solves = []
    original = valueflow.solve
    monkeypatch.setattr(valueflow, 'solve', lambda *args, **kwargs: solves.append(1) or original(*args, **kwargs))
    c = compile_source(EVALUATOR, '''
    function _update()
        local p = {x = 1}
        p.y = 2
        local q = {}
        q.z = 3
        printh(p.x + p.y + q.z)
    end
    ''')
    assert len(solves) == 1
    # both constructors take slots for the keys written after them
    assert c.count('rt_shape_begin') == 2
