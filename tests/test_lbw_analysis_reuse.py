from dataclasses import replace

import pytest

from lbw import ir
from lbw.lattice import NIL, NUM, STR, Body, TypeSummaries
from lbw.resolve import FunctionInfo, LocalRef, Resolution, Var
from lbw.results import ResultCount
from lbw.valueflow import EntryMode, ExplicitRoot, Primitive, Str, solve_roots
from conftest import EVALUATOR, NO_FOLDING, lowered_analyses


@pytest.fixture
def contextual():
    info = FunctionInfo(None, None, 0)
    var = Var('argument', info, 1, 0)
    info.params.append(var)
    binding = LocalRef(var)
    value = ir.Value(1)
    function = ir.Function(info.index, (binding,), False, (
        ir.Block(0, (ir.Load(value, binding),), ir.Return(ir.Arguments((value,)))),), {binding: ()}, False)
    resolution = Resolution(info, {}, {}, {}, set(), {})
    roots = (ExplicitRoot(info.index, (frozenset({Primitive.NUMBER}),), EntryMode.DIRECT, ResultCount(1)),
             ExplicitRoot(info.index, (frozenset({Str(b'text')}),), EntryMode.GENERIC, ResultCount(1)))
    flow = solve_roots(resolution, {info.index: function}, lambda _: False, {}, {}, roots, frozenset(), NO_FOLDING)
    summaries = TypeSummaries(flow=flow)
    analyses, lowered = lowered_analyses(resolution, {info.index: function}, summaries)
    return lowered[info.index], analyses, summaries, value, resolution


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
    next_generation, _ = lowered_analyses(resolution, {function.index: function}, summaries)
    assert next_generation.body(function.index) is not first
    rewritten = replace(function)
    analyses.rewrite({function.index: rewritten})
    assert analyses.body(function.index) is not first


def test_unreached_body_has_no_fabricated_entry_or_values():
    main = FunctionInfo(None, None, 0)
    child = FunctionInfo(None, main, 1)
    main.children.append(child)
    var = Var('argument', child, 1, 0)
    child.params.append(var)
    binding = LocalRef(var)
    caller = ir.Function(main.index, (), False, (ir.Block(0, (), ir.Return(ir.Arguments(()))),), {}, False)
    unused = ir.Function(child.index, (binding,), False, (ir.Block(0, (), ir.Unreachable()),), {binding: ()}, False)
    resolution = Resolution(main, {1: child}, {}, {}, set(), {})
    root = ExplicitRoot(main.index, (), EntryMode.GENERIC, ResultCount(0))
    flow = solve_roots(resolution, {main.index: caller, child.index: unused}, lambda _: False, {}, {}, (root,), frozenset(), NO_FOLDING)
    analyses, _ = lowered_analyses(resolution, {main.index: caller, child.index: unused}, TypeSummaries(flow=flow))
    empty = analyses.body(child.index)
    assert not empty.initial and not empty.values and not empty.var_types
    with pytest.raises(KeyError):
        analyses.body(main.index, Body.DIRECT)


def test_nonreturning_call_has_no_fabricated_cardinality():
    info = FunctionInfo(None, None, 0)
    value = ir.Value(1)
    function = ir.Function(info.index, (), False, (
        ir.Block(0, (ir.Call(value, ir.Direct(info.index), ir.Arguments(()), ir.Source(1, ())),),
                 ir.Unreachable()),), {}, False)
    resolution = Resolution(info, {}, {}, {}, set(), {})
    root = ExplicitRoot(info.index, (), EntryMode.DIRECT, ResultCount(0))
    flow = solve_roots(resolution, {info.index: function}, lambda _: False, {}, {}, (root,), frozenset(), NO_FOLDING)
    analyses, _ = lowered_analyses(resolution, {info.index: function}, TypeSummaries(flow=flow))
    facts = analyses.body(info.index)
    assert facts.counts[value] is None
    with pytest.raises(ValueError, match='nonreturning'):
        facts.count(value)


def test_bundle_arguments_use_each_cfe_result_position():
    main = FunctionInfo(None, None, 0)
    callee = FunctionInfo(None, main, 1)
    main.children.append(callee)
    number, text, call = ir.Value(1), ir.Value(2), ir.Value(3)
    target = ir.Function(callee.index, (), False, (
        ir.Block(0, (ir.Constant(number, 65536), ir.Constant(text, b'text')),
                 ir.Return(ir.Arguments((number, text)))),), {}, False)
    caller = ir.Function(main.index, (), False, (
        ir.Block(0, (ir.Call(call, ir.Direct(callee.index), ir.Arguments(()), ir.Source(1, ())),),
                 ir.Return(ir.Arguments((), call))),), {}, False)
    resolution = Resolution(main, {1: callee}, {}, {}, set(), {})
    root = ExplicitRoot(main.index, (), EntryMode.DIRECT, ResultCount(0))
    flow = solve_roots(resolution, {main.index: caller, callee.index: target}, lambda _: False, {}, {}, (root,), frozenset(), NO_FOLDING)
    analyses, lowered = lowered_analyses(resolution, {main.index: caller, callee.index: target},
                                         TypeSummaries(flow=flow))
    caller, target = lowered[main.index], lowered[callee.index]
    facts = analyses.body(main.index)
    assert facts.count(call) == ResultCount(2)
    assert facts.arguments(ir.Arguments((), call), 3) == [NUM, STR, NIL]
    unchanged = analyses.body(callee.index)
    analyses.rewrite({main.index: replace(caller), callee.index: target})
    assert analyses.body(main.index) is not facts
    assert analyses.body(callee.index) is unchanged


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
        printh(p)
        printh(q)
    end
    ''')
    assert len(solves) == 1
    # both constructors take slots for the keys written after them
    assert c.count('rt_shape_begin') == 2
