"""The strongly connected components of the call graph (lbw/calls.py), which the storage and table write analyses
settle one at a time, each after those it calls."""
from lbw.calls import Component, call_components


def test_components_come_after_the_ones_they_call_and_tell_recursion_apart():
    # 1 calls 2 and 3; 2 and 3 call each other; 3 calls 4; 5 calls itself; 6 calls something outside the functions
    functions = {index: None for index in (1, 2, 3, 4, 5, 6)}
    calls = {1: [2, 3], 2: [3], 3: [2, 4], 5: [5], 6: [99]}
    found = call_components(functions, calls)
    assert sorted(found, key=lambda c: c.members) == [Component((1,), False), Component((2, 3), True),
                                                      Component((4,), False), Component((5,), True),
                                                      Component((6,), False)]
    position = {member: index for index, component in enumerate(found) for member in component.members}
    for caller, callees in calls.items():
        for callee in callees:
            if callee in functions and position[callee] != position[caller]:
                assert position[callee] < position[caller]


def test_members_keep_the_order_of_the_functions():
    functions = {index: None for index in (7, 3, 5)}
    assert call_components(functions, {7: [3], 3: [5], 5: [7]}) == [Component((7, 3, 5), True)]
