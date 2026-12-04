from dataclasses import replace

import pytest

from lbw import ir
from lbw.lattice import ANY_SHAPE, NUM, STR, Parameters, TypeSummaries
from lbw.resolve import FunctionInfo, GlobalRef, LocalRef, Resolution, Var
from lbw.typeflow import TypeFlow
from lbw.types import AnalysisCache


@pytest.fixture
def inputs(monkeypatch):
    info = FunctionInfo(None, None)
    binding = LocalRef(Var('argument', info, 1, 0))
    argument, global_value = ir.Value(1), ir.Value(2)
    function = ir.Function(id(info), (binding,), False, (
        ir.Block(0, (ir.Load(argument, binding), ir.Load(global_value, GlobalRef('shared'))),
                 ir.Return(ir.Arguments((argument, global_value)))),), {binding: ()}, False)
    resolution = Resolution(info, {}, {}, {}, set(), {})
    summaries = TypeSummaries(globals={'shared': NUM})
    cache = AnalysisCache(resolution, lambda _: False, summaries, {})
    runs = []
    original = TypeFlow.analyze

    def counted(flow):
        runs.append(flow)
        return original(flow)

    monkeypatch.setattr(TypeFlow, 'analyze', counted)
    return function, resolution, summaries, cache, runs, argument, global_value


def test_equal_parameters_reuse_complete_analysis(inputs):
    function, _, _, cache, runs, argument, _ = inputs
    params = Parameters((NUM,), (ANY_SHAPE,))
    first = cache.analyze(function, params)
    second = cache.analyze(function, Parameters((NUM,), (ANY_SHAPE,)))
    assert first is second
    assert first.flow.get(argument) == NUM
    assert len(runs) == 1


def test_distinct_parameters_and_rewritten_function_are_not_reused(inputs):
    function, _, _, cache, runs, argument, _ = inputs
    number = Parameters((NUM,), (ANY_SHAPE,))
    string = Parameters((STR,), (ANY_SHAPE,))
    assert cache.analyze(function, number).flow.get(argument) == NUM
    assert cache.analyze(function, string).flow.get(argument) == STR
    rewritten = replace(function)
    assert rewritten == function and rewritten is not function
    assert cache.analyze(rewritten, number).flow.get(argument) == NUM
    assert len(runs) == 3


def test_distinct_summaries_require_distinct_owners(inputs):
    function, resolution, summaries, cache, runs, _, global_value = inputs
    assert cache.analyze(function, None).flow.get(global_value) == NUM
    new_summaries = replace(summaries, globals={'shared': STR})
    updated = AnalysisCache(resolution, lambda _: False, new_summaries, {})
    assert updated.analyze(function, None).flow.get(global_value) == STR
    assert cache.analyze(function, None).flow.get(global_value) == NUM
    assert len(runs) == 2


def test_registry_reuses_equal_snapshots_across_intermediate_summaries(inputs):
    from lbw.effects import EffectSummaries
    from lbw.types import Analyses
    from lbw.valueflow import CartNames, ValueFlow

    function, resolution, summaries, _, runs, _, global_value = inputs
    registry = Analyses(resolution, lambda _: False, {})
    first = registry.for_summaries(summaries)
    result = first.analyze(function, None)
    changed = replace(summaries, globals={'shared': STR})
    assert registry.for_summaries(changed).analyze(function, None).flow.get(global_value) == STR
    assert registry.for_summaries(replace(summaries)) is first
    assert registry.for_summaries(replace(summaries)).analyze(function, None) is result
    assert registry.for_summaries(replace(summaries, effects=EffectSummaries({}, {}))) is not first
    flow = ValueFlow({}, [], frozenset(), {}, frozenset(), frozenset(), CartNames(frozenset(), False))
    assert registry.for_summaries(replace(summaries, flow=flow)) is not first
    assert len(runs) == 2


def test_compilation_reuses_storage_and_emission_analyses(monkeypatch):
    from lbw.codegen import CartGen
    from lbw.compile import builtins_from
    from lbw.parser import parse
    from lbw.resolve import resolve

    initializations = {}
    runs = []
    original_init, original_analyze = TypeFlow.__init__, TypeFlow.analyze

    def initialize(flow, function, res, summaries, parameters=None):
        initializations[id(flow)] = (function, summaries, parameters)
        original_init(flow, function, res, summaries, parameters)

    def analyze(flow):
        runs.append(initializations[id(flow)])
        return original_analyze(flow)

    monkeypatch.setattr(TypeFlow, '__init__', initialize)
    monkeypatch.setattr(TypeFlow, 'analyze', analyze)
    tree = parse('''
        function make(n) return {x=n} end
        function main()
            local item=make(1)
            return item.x
        end
    ''')
    cart = CartGen(tree, resolve(tree), builtins_from([]), [], 'reuse.lua', True)
    before = len(runs)
    generated = cart.generate('cart_exports')
    assert '_local_' in generated
    final_runs = [(function, parameters) for function, summaries, parameters in runs
                  if summaries is cart.analyses.summaries]
    assert len({(id(function), parameters) for function, parameters in final_runs}) == len(final_runs)
    assert len(runs) == before
