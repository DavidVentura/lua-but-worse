from dataclasses import replace

import pytest

from lbw import ir
from lbw.effect_facts import Effects
from lbw.lattice import ANY_SHAPE, BOOL, NIL, NUM, STR, Body, Contents, FunctionRecord, Parameters, TypeSummaries
from lbw.resolve import FunctionInfo, GlobalRef, LocalRef, Resolution, Var
from lbw.results import ResultCount
from lbw.typeflow import TypeFlow
from lbw.types import FunctionAnalyses
from lbw.valueflow import CartNames, Fn, ValueFlow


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
    analyses = FunctionAnalyses(resolution)
    generation = object()
    analyses.update(generation, summaries)
    runs = []
    original = TypeFlow.analyze

    def counted(flow):
        runs.append(flow.function)
        return original(flow)

    monkeypatch.setattr(TypeFlow, 'analyze', counted)
    return function, summaries, analyses, generation, runs, argument, global_value


def test_unrelated_function_facts_reuse_immutable_result(inputs):
    from lbw.effects import EffectSummaries

    function, summaries, analyses, generation, runs, argument, _ = inputs
    params = Parameters((NUM,), (ANY_SHAPE,))
    first = analyses.analyze(function, params)
    analyses.update(generation, replace(summaries, functions={123: FunctionRecord(direct=Parameters((STR,), (ANY_SHAPE,))),
                                                               456: FunctionRecord(result=Contents(STR))},
                                        effect_scans=EffectSummaries()))
    assert analyses.analyze(function, params, Body.DIRECT) is first
    assert first.get(argument) == NUM
    with pytest.raises(TypeError):
        first.values[argument] = STR
    assert len(runs) == 1


def test_cart_generation_and_ir_revision_invalidate(inputs):
    function, summaries, analyses, _, runs, _, global_value = inputs
    assert analyses.analyze(function, None).get(global_value) == NUM
    analyses.update(object(), replace(summaries, globals={'shared': STR}))
    assert analyses.analyze(function, None).get(global_value) == STR
    assert analyses.analyze(replace(function), None).get(global_value) == STR
    assert len(runs) == 3


def test_two_recent_inputs_per_entry_and_cross_role_reuse(inputs):
    function, _, analyses, _, runs, argument, _ = inputs
    number, string, boolean = (Parameters((kind,), (ANY_SHAPE,)) for kind in (NUM, STR, BOOL))
    first = analyses.analyze(function, number)
    assert analyses.analyze(function, number, Body.DIRECT) is first
    assert analyses.analyze(function, string).get(argument) == STR
    assert analyses.analyze(function, boolean).get(argument) == BOOL
    assert analyses.analyze(function, number, Body.DIRECT) is first
    assert len(runs) == 3
    analyses.analyze(function, Parameters((NIL,), (ANY_SHAPE,)))
    analyses.analyze(function, string)
    assert len(runs) == 5
    assert analyses.misses['eviction'] >= 1
    assert analyses.misses['eviction_miss'] == 1


def test_semantic_direct_results_and_indirect_call_effects_invalidate(inputs):
    function, summaries, analyses, generation, runs, _, _ = inputs
    indirect_result, direct_result = ir.Value(3), ir.Value(4)
    indirect = ir.Call(indirect_result, ir.Indirect(ir.Value(1)), ir.Arguments(()), None)
    direct = ir.Call(direct_result, ir.Direct(456), ir.Arguments(()), None)
    body = replace(function.blocks[0], operations=function.blocks[0].operations + (indirect, direct))
    function = replace(function, blocks=(body,))

    class Calls:
        def __init__(self, effect):
            self.effect = effect

        def call(self, fid, op, records):
            return self.effect if op is indirect else Effects()

    base = replace(summaries, functions={456: FunctionRecord(result=Contents(NUM))}, effect_scans=Calls(Effects()))
    analyses.update(generation, base)
    first = analyses.analyze(function, None)
    analyses.update(generation, replace(base, effect_scans=Calls(Effects())))
    assert analyses.analyze(function, None) is first
    analyses.update(generation, replace(base, functions={456: FunctionRecord(result=Contents(STR))}))
    assert analyses.analyze(function, None) is not first
    analyses.update(generation, replace(base, effect_scans=Calls(Effects(callbacks=True))))
    assert analyses.analyze(function, None) is not first
    assert len(runs) == 3


def test_only_own_call_count_invalidates(inputs):
    function, summaries, analyses, generation, runs, _, _ = inputs
    result = ir.Value(3)
    call = ir.Call(result, ir.Direct(456), ir.Arguments(()), ir.Source(100, ()))
    body = replace(function.blocks[0], operations=function.blocks[0].operations + (call,))
    function = replace(function, blocks=(body,), calls={100: ir.Invocation(result, call.target, call.arguments)})
    first = analyses.analyze(function, None)
    analyses.update(generation, replace(summaries, functions={999: FunctionRecord(counts=((999, ResultCount(2)),))}))
    assert analyses.analyze(function, None) is first
    analyses.update(generation, replace(summaries, functions={function.index: FunctionRecord(counts=((100, ResultCount(0)),))}))
    zero = analyses.analyze(function, None)
    assert zero is not first
    assert zero.count(result) == ResultCount(0)
    analyses.update(generation, summaries)
    assert analyses.analyze(function, None) is first
    assert len(runs) == 2


def test_resolved_indirect_callee_export_is_an_input(inputs):
    function, summaries, analyses, generation, runs, _, _ = inputs
    result = ir.Value(3)
    call = ir.Call(result, ir.Indirect(ir.Value(1)), ir.Arguments(()), ir.Source(100, ()))
    body = replace(function.blocks[0], operations=function.blocks[0].operations + (call,))
    function = replace(function, blocks=(body,))
    flow = ValueFlow({('v', function.index, ir.Value(1)): 1}, [Fn(456)], frozenset(), {},
                     frozenset(), frozenset(), CartNames(frozenset(), False), frozenset(), frozenset(), {}, {})
    base = replace(summaries, flow=flow, functions={456: FunctionRecord(result=Contents(NUM))})
    analyses.update(generation, base)
    first = analyses.analyze(function, None)
    analyses.update(generation, replace(base, functions={456: FunctionRecord(result=Contents(STR))}))
    assert analyses.analyze(function, None) is not first
    assert len(runs) == 2


def test_only_consumed_binding_effects_invalidate(inputs):
    function, summaries, analyses, generation, runs, _, _ = inputs
    call = ir.Call(ir.Value(3), ir.Indirect(ir.Value(1)), ir.Arguments(()), ir.Source(100, ()))
    body = replace(function.blocks[0], operations=function.blocks[0].operations + (call,))
    function = replace(function, blocks=(body,))

    class Calls:
        def __init__(self, writes):
            self.writes = writes

        def call(self, fid, op, records):
            return Effects(global_writes=self.writes)

    base = replace(summaries, effect_scans=Calls(frozenset()))
    analyses.update(generation, base)
    first = analyses.analyze(function, None)
    analyses.update(generation, replace(base, effect_scans=Calls(frozenset({GlobalRef('other')}))))
    assert analyses.analyze(function, None) is first
    analyses.update(generation, replace(base, effect_scans=Calls(frozenset({GlobalRef('shared')}))))
    assert analyses.analyze(function, None) is not first
    assert len(runs) == 2


def test_compilation_reuses_storage_and_emission_analyses(monkeypatch):
    from lbw.codegen import CartGen
    from lbw.compile import builtins_from
    from lbw.parser import parse
    from lbw.resolve import resolve

    runs = []
    original = TypeFlow.analyze

    def analyze(flow):
        runs.append(flow.function)
        return original(flow)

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
    assert len(runs) == before
