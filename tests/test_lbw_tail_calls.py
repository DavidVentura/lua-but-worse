"""`return f(...)` where f is the function it's in: Lua's tail call takes no stack, so the function starts again."""
from lbw import ast
from lbw.parser import parse
from lbw.resolve import resolve


def lines(source, directory, run_cart):
    run = run_cart(source, directory)
    assert run.returncode == 0, run.stdout + run.stderr
    return run.stdout.splitlines()


def test_a_return_calling_the_name_a_function_was_defined_under_is_a_self_tail_call():
    tree = parse('''
    function g(i) if i > 0 then return g(i - 1) end return h(i) end
    local function l(i) return l(i) end
    function v(...) return v(...) end
    local function p(i) return (p(i)) end
    ''')
    res = resolve(tree)
    returns = {fn.name: [n for n in ast.own_nodes(fn.body) if isinstance(n, ast.Return)]
               for fn in ast.nodes(tree) if isinstance(fn, ast.Function)}
    found = {name: [id(r) in res.self_tail_calls for r in rs] for name, rs in returns.items()}
    # h isn't g, a vararg function's extra arguments would need keeping, and parentheses keep one result
    assert found == {'g': [True, False], 'l': [True], 'v': [False], 'p': [False]}
    [g] = [info for info in res.functions.values() if info.node.name == 'g']
    assert all(param.reassigned for param in g.params)


def test_self_tail_calls_run_in_constant_stack(tmp_path, run_cart):
    # 300000 steps, far deeper than the test's stack would take as real calls
    source = '''
    function count(laps, i)
        if laps == 10 then return laps * 100 + i end
        if i == 30000 then return count(laps + 1, 0) end
        return count(laps, i + 1)
    end
    local function down(laps, i)
        if laps == 0 then return i end
        if i == 0 then return down(laps - 1, 30000) end
        return down(laps, i - 1)
    end
    function tokenise(s)
        local t = ""
        function scan(i)
            local c = s[i]
            if c == nil then return end
            t = t .. c
            return scan(i + 1)
        end
        scan(1)
        return t
    end
    function main()
        printh(count(0, 0))
        printh(down(10, 0))
        printh(tokenise("hello"))
        return 0
    end
    '''
    assert lines(source, tmp_path, run_cart) == ['1000', '30000', 'hello']


def test_the_parameters_are_new_variables_given_the_arguments_of_the_call(tmp_path, run_cart):
    source = '''
    local seen = {}
    function walk(a, b, c)
        add(seen, function() return tostr(a)..","..tostr(b)..","..tostr(c) end)
        if a == 0 then return end
        return walk(b, a - 1)
    end
    function main()
        walk(2, 5, "x")
        for f in all(seen) do printh(f()) end
        return 0
    end
    '''
    # b and a swap places at once, c is nil once not passed, and each run's closure keeps its own parameters
    assert lines(source, tmp_path, run_cart) == ['2,5,x', '5,1,[nil]', '1,4,[nil]', '4,0,[nil]', '0,3,[nil]']


def test_a_call_through_the_name_after_it_was_given_another_function_calls_that(tmp_path, run_cart):
    source = '''
    function step(i)
        if i == 2 then step = function(j) return "other "..j end end
        if i > 3 then return "done" end
        return step(i + 1)
    end
    function main()
        printh(step(1))
        return 0
    end
    '''
    assert lines(source, tmp_path, run_cart) == ['other 3']


def test_a_function_that_yields_starts_again_in_its_own_frame(tmp_path, run_cart):
    source = '''
    function tick(i)
        yield(i)
        if i == 3 then return "end" end
        return tick(i + 1)
    end
    function main()
        local c = cocreate(function() return tick(1) end)
        for _ = 1, 4 do
            local _, v = coresume(c)
            printh(v)
        end
        return 0
    end
    '''
    assert lines(source, tmp_path, run_cart) == ['1', '2', '3', 'end']


def test_a_coroutine_whose_functions_hand_on_to_each_other_keeps_one_frame_for_them(tmp_path, run_cart):
    # a game's modes, each yielding a frame then handing on to the next by a tail call: 200000 times, each frame
    # kept would have resuming walk them all and run the stack out
    source = '''
    local modes, laps, steps = {}, 0, 0
    function modes.a(m)
        yield()
        steps += 1
        if steps == 10000 then laps += 1 steps = 0 end
        if laps == 20 then return "done" end
        return modes.b(m)
    end
    function modes.b(m) yield() return m:a() end
    function main()
        local c = cocreate(function() return modes:a() end)
        local ok, v
        repeat ok, v = coresume(c) until v != nil or not ok
        printh(v)
        return 0
    end
    '''
    assert lines(source, tmp_path, run_cart) == ['done']


def test_a_call_that_gives_nothing_before_the_end_hands_on_as_a_tail_call_would(tmp_path, run_cart):
    # the modes call each other as statements, the function ending straight after, and the call that gives a
    # value before an end keeps to Lua's rule that only `return f()` passes it on
    source = '''
    local modes, laps, steps = {}, 0, 0
    function modes.a(m)
        yield()
        steps += 1
        if steps == 10000 then laps += 1 steps = 0 end
        if laps == 20 then return end
        modes.b(m)
    end
    function modes.b(m) yield() m:a() end
    function gives() yield() return 5 end
    function drops() gives() end
    function main()
        local c = cocreate(function() modes:a() end)
        repeat until not coresume(c) or costatus(c) == "dead"
        printh(laps)
        local d = cocreate(function() return drops() end)
        coresume(d)
        printh(select("#", coresume(d)))
        return 0
    end
    '''
    assert lines(source, tmp_path, run_cart) == ['20', '1']


def test_modes_that_never_return_hand_on_as_tail_calls(tmp_path, run_cart):
    # nothing ever returns, so each call is the last thing its function does
    source = '''
    local laps, steps = 0, 0
    function title(m) yield() steps += 1 if steps >= 10000 then laps += 1 steps = 0 end push(play) end
    function play(m) yield() steps += 1 push(title) end
    function push(mode) mode = {controller = mode} return mode:controller() end
    function main()
        local c = cocreate(function() push(title) end)
        while laps < 20 do assert(coresume(c)) end
        printh(laps)
        return 0
    end
    '''
    assert lines(source, tmp_path, run_cart) == ['20']
