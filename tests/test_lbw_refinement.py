from lbw import valueflow
from lbw.codegen import CartGen
from lbw.compile import builtins_from
from lbw.lattice import NUM, Body
from lbw.parser import parse
from lbw.resolve import resolve


def test_count_refinement_does_not_rebuild_cart_bounds(monkeypatch):
    solves, snapshots = [], []
    solve, summarize = valueflow.solve, valueflow.type_summaries

    def solved(*args, **kwargs):
        result = solve(*args, **kwargs)
        solves.append(result)
        return result

    def summarized(*args, **kwargs):
        result = summarize(*args, **kwargs)
        snapshots.append(result.flow)
        return result

    monkeypatch.setattr(valueflow, 'solve', solved)
    monkeypatch.setattr(valueflow, 'type_summaries', summarized)
    tree = parse('''
    function sample(n) return rnd(n) end
    function middle(n) return sample(n) end
    function main() return middle(3) end
    ''')
    cart = CartGen(tree, resolve(tree), builtins_from([]), [], 'refinement.lua', True)
    assert len(solves) == len(snapshots) == 1
    sample = cart.known_globals['sample']
    assert cart.type_summaries.functions[id(sample)].result.types == NUM


def test_refined_entries_do_not_revert_within_a_cart_generation(monkeypatch):
    from lbw.types import FunctionAnalyses

    updates = []
    update = FunctionAnalyses.update

    def updated(registry, generation, summaries):
        updates.append((generation, summaries))
        update(registry, generation, summaries)

    monkeypatch.setattr(FunctionAnalyses, 'update', updated)
    tree = parse('''
    function identity(x) return x end
    function guarded(flag)
        local x=flag and 1 or nil
        if x then return identity(x) end
    end
    function sample(n) return rnd(n) end
    function main() guarded(true) guarded(false) return sample(3) end
    ''')
    cart = CartGen(tree, resolve(tree), builtins_from([]), [], 'refinement.lua', True)
    identity = cart.known_globals['identity']
    observed = {}
    for generation, summaries in updates:
        entry = summaries.functions[id(identity)].parameters(Body.DIRECT)
        if entry is None:
            continue
        previous = observed.get(generation)
        if previous is not None:
            assert all(new & ~old == 0 for new, old in zip(entry.types, previous.types))
        observed[generation] = entry
    assert observed and all(entry.types == (NUM,) for entry in observed.values())
