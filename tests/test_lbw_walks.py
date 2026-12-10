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


def plans(source, name):
    from lbw.walks import iterator_plans
    emitter = emitted_function(source, name)
    walks = walk_steps(emitter.function, emitter.flow, emitter.cart.borrowed_loops)
    return list(iterator_plans(emitter.function, emitter.flow, walks, emitter.cart.borrowed_loops, emitter.locals,
                               emitter.definitions, emitter.cart.elements_read).values())


def test_an_all_loop_over_tables_whose_body_only_reads_lends_each_element():
    from lbw.walks import AllWalk, Walked
    source = '''
    function total(t) local s=0 for v in all(t) do s+=v.n end return s end
    function main() return total({{n=1},{n=2}}) end
    '''
    plan, = plans(source, "total")
    assert isinstance(plan, AllWalk) and plan.walked == Walked.TABLES and plan.borrowed and not plan.keeps_last


def test_an_all_loop_whose_body_changes_its_table_keeps_the_element_it_gave():
    from lbw.walks import AllWalk
    source = '''
    function drop(t) for v in all(t) do del(t, v) end end
    function main() local t={{n=1},{n=2}} drop(t) return #t end
    '''
    plan, = plans(source, "drop")
    assert isinstance(plan, AllWalk) and not plan.borrowed and plan.keeps_last


def test_an_all_loop_over_strings_keeps_nothing():
    from lbw.walks import AllWalk, Walked
    source = '''
    function count(s) local n=0 for c in all(s) do n+=1 end return n end
    function main() return count(sub("abc", flr(rnd(2)))) end
    '''
    plan, = plans(source, "count")
    assert isinstance(plan, AllWalk) and plan.walked == Walked.STRINGS and not plan.keeps_last and plan.elements is None


def test_a_counted_pairs_walk_keeps_its_key_and_an_ipairs_walk_its_cursor_alone():
    from lbw.walks import TableWalk
    source = '''
    function clear(t) for k,v in pairs(t) do t[k]=nil end for i,v in ipairs(t) do t[i]=nil end end
    function main() local t={a=1,b=2} clear(t) return t end
    '''
    found = plans(source, "clear")
    assert sorted((p.step, p.keeps_last) for p in found if isinstance(p, TableWalk)) \
        == [(WalkStep.COUNTED, False), (WalkStep.COUNTED, True)]


def test_a_loop_over_a_table_with_pairs_of_its_own_calls_it():
    from lbw.walks import CalledWalk
    source = '''
    function total(t) local s=0 for k,v in pairs(t) do s+=v end return s end
    function main()
        local t=setmetatable({}, {__pairs=function(t) return next, {a=1}, nil end})
        return total(t)
    end
    '''
    assert plans(source, "total") == [CalledWalk()]
