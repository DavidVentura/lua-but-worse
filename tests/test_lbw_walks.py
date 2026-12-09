from conftest import emitted_function
from lbw.walks import WalkStep, walk_steps


def steps(source, name):
    emitter = emitted_function(source, name)
    return list(walk_steps(emitter.function, emitter.flow, emitter.cart.borrowed_loops).values())


def test_a_pairs_loop_whose_body_only_reads_lends_what_it_gives():
    source = '''
    function total(t) local s=0 for k,v in pairs(t) do s+=v end return s end
    function main() return total({a=1,b=2}) end
    '''
    assert steps(source, "total") == [WalkStep.LENT]


def test_a_pairs_loop_whose_body_writes_its_table_counts_what_it_gives():
    source = '''
    function clear(t) for k,v in pairs(t) do t[k]=nil end end
    function main() local t={a=1,b=2} clear(t) return t end
    '''
    assert steps(source, "clear") == [WalkStep.COUNTED]


def test_an_ipairs_loop_walks_its_table_itself():
    source = '''
    function total(t) local s=0 for i,v in ipairs(t) do s+=v end return s end
    function main() return total({1,2,3}) end
    '''
    assert len(steps(source, "total")) == 1


def test_a_loop_over_a_table_with_pairs_of_its_own_calls_what_pairs_gave():
    source = '''
    function total(t) local s=0 for k,v in pairs(t) do s+=v end return s end
    function main()
        local t=setmetatable({}, {__pairs=function(t) return next, {a=1}, nil end})
        return total(t)
    end
    '''
    assert steps(source, "total") == []


def test_all_loops_are_not_walks():
    source = '''
    function total(t) local s=0 for v in all(t) do s+=v end return s end
    function main() return total({1,2,3}) end
    '''
    assert steps(source, "total") == []
