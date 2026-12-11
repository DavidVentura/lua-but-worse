import re

from lbw import ir, valueflow
from lbw.codegen import CartGen, folding_cart
from lbw.compile import builtins_from, compile_source
from lbw.parser import parse
from lbw.resolve import GlobalRef, resolve
from conftest import EVALUATOR, Runner
from test_lbw_call_coverage import CONSOLE


def lowered(src: str, name: str = "main", apis=()) -> list:
    tree = parse(src)
    res = resolve(tree)
    cart = CartGen(tree, res, builtins_from(EVALUATOR, list(apis)), [], "cart.lua", True)
    info = next(info for info in valueflow._infos(res).values() if info.node is not None and info.node.name == name)
    return [op for block in cart.lowered_functions[info.index].blocks for op in block.operations]


def builtin_calls(operations) -> list[str]:
    return [op.target.name for op in operations if isinstance(op, ir.Call) and isinstance(op.target, ir.Builtin)]


def direct_calls(operations) -> list[ir.Call]:
    return [op for op in operations if isinstance(op, ir.Call) and isinstance(op.target, ir.Direct)]


def constants(operations) -> dict[ir.Value, object]:
    return {op.result: op.value for op in operations if isinstance(op, ir.Constant)}


def test_split_of_a_constant_string_becomes_a_constructor_of_its_pieces():
    operations = lowered('function main() local t = split"0x10,,abc,1.5" printh(t[1]) printh(#t) return 0 end')
    assert "split" not in builtin_calls(operations)
    allocate = next(op for op in operations if isinstance(op, ir.Allocate))
    assert allocate.positional and allocate.fields == 4
    # one operation holding the pieces, with no store or constant of its own for each
    assert isinstance(allocate, ir.FoldedAllocate)
    assert allocate.contents.array == (0x10 << 16, b"", b"abc", 0x18000) and not allocate.contents.hash
    assert not any(isinstance(op, ir.StoreIndex) for op in operations)


def test_a_folded_call_spreads_its_results_into_the_arguments_of_the_next():
    operations = lowered('''
    function f(a, b, c) printh(a) end
    function main() f(unpack(split"1,a,0x2")) return 0 end
    ''')
    assert builtin_calls(operations) == []
    call, = direct_calls(operations)
    known = constants(operations)
    assert call.arguments.tail is None
    assert [known[v] for v in call.arguments.prefix] == [1 << 16, b"a", 2 << 16]
    # the table split made is only unpack's: nothing makes it
    assert not any(isinstance(op, ir.Allocate) for op in operations)


def test_calls_fold_inside_out_and_through_locals_assigned_once():
    operations = lowered('''
    function f(a, b) printh(a) end
    function main()
      local s = sub("hello", tonum"2")
      local n = ord(s, 2)
      f(tostr(flr(n / 2)), chr(n))
      return 0
    end
    ''')
    assert builtin_calls(operations) == []
    call, = direct_calls(operations)
    known = constants(operations)
    assert [known[v] for v in call.arguments.prefix] == [b"54", b"l"]


def test_a_reassigned_local_is_not_folded_through():
    operations = lowered('''
    function main()
      local s = "a,b"
      if rnd() > 0.5 then s = "c" end
      printh(#split(s))
      return 0
    end
    ''')
    assert "split" in builtin_calls(operations)


def test_calls_that_error_or_reach_outside_the_runtime_are_left_to_run():
    operations = lowered('function main() printh(rawlen(5)) printh(rnd(4)) printh(tostr(rnd())) return 0 end')
    assert builtin_calls(operations) == ["rawlen", "printh", "rnd", "printh", "rnd", "tostr", "printh"]


def test_folded_calls_give_what_the_same_calls_give_when_the_cart_runs(tmp_path, run_cart):
    expressions = ['tostr(1.5)', 'tostr(-0x0.0001, 1)', 'tonum("0x1f.8")', 'tonum("12abc")', 'sub("hello", -3)',
                   'chr(65, 66)', 'ord("AB", 2)', 'sqrt(2)', 'sin(0.1)', 'atan2(1, 2)', 'band(0xf0, 0x3c)',
                   'lshr(-1, 4)', 'rotl(1, 33)', 'mid(5, 1, 3)', 'select(2, "a", "b", "c")', 'select("#", 1, nil)',
                   'unpack(split("3,4,x"))', 'count_of(split("a,,b", ","))', 'unpack(split("a b", " ", false))',
                   'rawget(split"5,6", 2)', 'next(split"7")', 'unpack(split("ab", ""))', 'pack(1, nil, "z").n']
    # each expression once on constants, which fold, and once on the same values read from a table at runtime
    folded = "\n".join(f"show({e})" for e in expressions)
    src = '''
    function count_of(t) return #t end
    function show(...)
      local parts = {}
      for i = 1, select("#", ...) do parts[i] = tostr((select(i, ...))) end
      printh(#parts .. ":" .. (parts[1] or "") .. "," .. (parts[2] or "") .. "," .. (parts[3] or ""))
    end
    function main()
    ''' + folded + '\nprinth("--")\n' + runtime_values(expressions) + '\nreturn 0\nend\n'
    run = run_cart(src, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    output = run.stdout.splitlines()
    divider = output.index("--")
    assert output[:divider] == output[divider + 1:]
    assert divider == len(expressions)


def runtime_values(expressions: list[str]) -> str:
    # the builtins are reached through a table, so no call is on constants the compiler sees
    return ("local b = {tostr=tostr, tonum=tonum, sub=sub, chr=chr, ord=ord, sqrt=sqrt, sin=sin, atan2=atan2, "
            "band=band, lshr=lshr, rotl=rotl, mid=mid, select=select, unpack=unpack, split=split, rawget=rawget, "
            "next=next, pack=pack}\n"
            + "\n".join(f"show({through(e)})" for e in expressions))


def through(expression: str) -> str:
    return re.sub(r"\b(tostr|tonum|sub|chr|ord|sqrt|sin|atan2|band|lshr|rotl|mid|select|unpack|split|rawget|next|pack)\b",
                  r"b.\1", expression)


def test_a_cart_function_on_constants_folds_into_a_constructor_of_its_result():
    operations = lowered('''
    function parse(s)
      local t = {}
      for v in all(split(s)) do add(t, tonum(v) or v) end
      return t
    end
    function main() local t = parse"1,a,0x2" printh(t[2]) printh(#t) return 0 end
    ''')
    assert direct_calls(operations) == []
    allocate = next(op for op in operations if isinstance(op, ir.Allocate))
    assert isinstance(allocate, ir.FoldedAllocate)
    assert allocate.contents.array == (1 << 16, b"a", 2 << 16)


def test_tables_within_a_folded_result_are_constructors_of_their_own_sites():
    operations = lowered('''
    function rows(s)
      local t = {}
      for row in all(split(s, "|")) do add(t, {name = row, size = #row}) end
      return t
    end
    function main() local t = rows"ab|cde" printh(t[2].size) printh(#t) return 0 end
    ''')
    assert direct_calls(operations) == []
    allocates = [op for op in operations if isinstance(op, ir.Allocate)]
    assert len(allocates) == 3
    assert len({op.source.expression for op in allocates}) == 3
    assert sorted(op.keys for op in allocates if op.keys) == [(b"name", b"size")] * 2


def test_functions_that_depend_on_more_than_their_arguments_are_called():
    operations = lowered('''
    log = {}
    function from_global(x) return x * scale end
    function _update() scale = 3 end
    function writes_global(x) last = x return x end
    function writes_table(x) add(log, x) return x end
    function random(x) return x + rnd(1) end
    function console(x) return x + btn(0) end
    function calls_impure(x) return random(x) end
    function main()
      printh(from_global(1) + writes_global(1) + writes_table(1) + random(1) + calls_impure(1))
      printh(console(1))
      return 0
    end
    ''')
    assert len(direct_calls(operations)) == 6


def test_a_function_reading_a_local_of_the_chunk_is_called():
    operations = lowered('''
    local base = 10
    function offset(x) return x + base end
    function main() printh(offset(1)) return 0 end
    ''')
    assert len(direct_calls(operations)) == 1


def test_recursion_and_local_closures_fold():
    operations = lowered('''
    function depth(s, i)
      local n, best = 0, 0
      local function step(c) if c == "(" then n += 1 elseif c == ")" then n -= 1 end best = max(best, n) end
      for j = 1, #s do step(sub(s, j, j)) end
      if i > 0 then return depth(s .. "()", i - 1) end
      return best
    end
    function main() printh(depth("(())", 2)) return 0 end
    ''')
    assert direct_calls(operations) == []
    assert 2 << 16 in constants(operations).values()


def test_a_call_that_errors_or_never_ends_is_left_to_the_cart():
    operations = lowered('''
    function fails(x) return x.y end
    function forever(x) while true do x += 1 end end
    function main() if rnd(1) > 0.5 then printh(fails(1)) else printh(forever(1)) end return 0 end
    ''')
    assert len(direct_calls(operations)) == 2


def test_a_function_given_a_table_is_called():
    operations = lowered('''
    function first(t) return t[1] end
    function main() printh(first(split"1,2")) return 0 end
    ''')
    assert len(direct_calls(operations)) == 1


def test_a_function_showing_an_address_is_called():
    operations = lowered('''
    function name(x) return tostring({}) .. x end
    function main() printh(name"a") return 0 end
    ''')
    assert len(direct_calls(operations)) == 1


def test_functions_failing_on_scalars_give_a_cart_to_fold_with():
    # called with scalars, below never reaches the tables the generic body has frame storage for
    folding_cart(parse('''
    function vec(x, y) return {x=x, y=y} end
    function below(p, a, b)
     local v1 = vec(b.x - a.x, b.y - a.y)
     local v2 = vec(p.x - a.x, p.y - a.y)
     return v1.x * v2.y - v1.y * v2.x > 0
    end
    function inside(p, obj)
     local pnts = {}
     for pnt in all(obj.collider) do add(pnts, {x=pnt.x, y=pnt.y}) end
     for i = 1, #pnts do
      if not below(p, pnts[i], pnts[i % #pnts + 1]) then return false end
     end
     return true
    end
    '''), builtins_from(EVALUATOR, []), frozenset(), ())


def test_calls_on_false_and_on_zero_are_folded_apart(tmp_path, run_cart):
    run = run_cart('''
    function vector(x, y) return {x=x, y=y} end
    function main()
      local flags, origin = vector(false, false), vector(0, 0)
      printh(tostr(flags.x) .. " " .. tostr(origin.x + 1))
      return 0
    end
    ''', tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ["false 1"]



def test_a_call_making_console_calls_folds_into_the_calls_it_made_in_order():
    operations = lowered('''
    function frame(c) cls(c) pal(c, 0) rectfill(0, 0, 8, 8, c) poke(0x5f2c, 3) end
    function main() frame(3) printh("x") return 0 end
    ''', apis=[CONSOLE])
    assert direct_calls(operations) == []
    assert builtin_calls(operations) == ["cls", "pal", "rectfill", "poke", "printh"]


# a cart that names its console calls in strings, kept in a global the start of the cart gives for good
NAMED_CALLS = '''
function parse(s)
  local rows, row = {}, {}
  for v in all(split(s)) do
    if v == "|" then add(rows, row) row = {} else add(row, tonum(v) or v) end
  end
  return rows
end
names = split"cls,pal,palt,rectfill,sfx,btn"
function perform(s)
  for call in all(parse(s)) do _ENV[names[call[1]]](unpack(call, 2)) end
end
'''


def test_calls_naming_setters_through_an_invariant_global_fold():
    operations = lowered(NAMED_CALLS + '''
    function main() perform"2,14,15,|,3,0,|" printh(names[1]) return 0 end
    ''', apis=[CONSOLE])
    assert direct_calls(operations) == []
    assert builtin_calls(operations) == ["pal", "palt", "printh"]


def test_a_call_making_sound_reading_the_console_or_using_what_it_gives_is_left_to_the_cart():
    operations = lowered(NAMED_CALLS + '''
    function previous(c) return color(c) end
    function pressed(b) if btn(b) then return 1 end return 0 end
    function main() perform"5,1,|" perform"6,0,|" printh(previous(3) + pressed(0)) perform"1,|,4,0,0,1,1,7,|" return 0 end
    ''', apis=[CONSOLE])
    assert len(direct_calls(operations)) == 4
    assert builtin_calls(operations) == ["printh", "cls", "rectfill"]


def test_a_global_assigned_again_or_changed_is_read_when_the_cart_runs():
    operations = lowered('''
    k = 2
    t = split"1,2"
    function scaled(x) return x * k end
    function at(i) return t[i] end
    function _update() k = 3 add(t, 3) end
    function main() printh(scaled(1)) printh(at(1)) return 0 end
    ''')
    assert len(direct_calls(operations)) == 2


def test_a_global_assigned_after_a_call_of_a_cart_function_is_read_when_the_cart_runs():
    operations = lowered('''
    function start() printh("start") end
    start()
    k = 2
    function scaled(x) return x * k end
    function main() printh(scaled(1)) return 0 end
    ''')
    assert len(direct_calls(operations)) == 1


# a cart loading its data at the start: rows of strings become objects, each also named in a table held only by
# glob, and found again there by the rows of the next table
LOADING = '''
glob = {}
function data(s, kind)
  local rows, props = {}, nil
  for line in all(split(s, "/")) do
    local values = split(line)
    if props == nil then
      props = values
    else
      local o = {}
      for i = 1, #values do
        local v = values[i]
        o[props[i]] = glob[v] or v
      end
      rows[o.name] = o
      add(rows, o)
      if kind then glob[kind .. "." .. o.name] = o end
    end
  end
  return rows
end
function loaddata()
  models = data("name,size/cessna,3/pitts,2", "mdl")
  planes = data("name,mdl,stars/c,mdl.cessna,0/p,mdl.pitts,15")
  cls(1)
end
'''


def test_a_call_at_the_start_of_init_folds_into_what_it_left_with_tables_held_in_several_places_built_once(tmp_path, run_cart):
    src = LOADING + '''
    function _init() loaddata() end
    function main()
      printh(tostr(planes.c.mdl == models.cessna) .. " " .. tostr(glob["mdl.pitts"] == models[2]))
      printh(planes.p.mdl.size + planes[2].stars .. " " .. #planes .. " " .. #models)
      return 0
    end
    '''
    operations = lowered(src, "_init", apis=[CONSOLE])
    assert direct_calls(operations) == []
    assert builtin_calls(operations) == ["cls"]
    stored = {op.binding.name for op in operations if isinstance(op, ir.Store) and isinstance(op.binding, GlobalRef)}
    assert stored == {"glob", "models", "planes"}
    run = run_cart(src.replace("cls(1)", ""), tmp_path, Runner.INIT)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ["true true", "17 2 2"]


def test_a_call_at_the_start_reading_what_other_code_may_have_changed_is_left_to_the_cart(tmp_path, run_cart):
    src = '''
    function link() inner = {n = 1} outer = {inner = inner} end
    function nudge() outer.inner.n += flr(rnd(1)) + 1 end
    function tally() total = inner.n * 10 end
    function _init() link() nudge() tally() end
    function main() printh(total) return 0 end
    '''
    operations = lowered(src, "_init")
    # nudge changes the table inner holds too: what tally reads is only known when the cart runs
    assert len(direct_calls(operations)) == 2
    stored = {op.binding.name for op in operations if isinstance(op, ir.Store) and isinstance(op.binding, GlobalRef)}
    assert stored == {"inner", "outer"}
    run = run_cart(src, tmp_path, Runner.INIT)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ["20"]


def test_calls_at_the_start_fold_only_where_init_runs_once_from_top_to_bottom():
    loading = LOADING.replace("cls(1)", "")
    calling_init_again = loading + 'function _init() loaddata() end\nfunction _update() _init() end'
    naming_env = loading + 'function _init() loaddata() end\nfunction _update() _ENV["_init"]() end'
    in_a_loop = loading + 'function _init() for i = 1, 2 do loaddata() end end'
    going_back = loading + 'function _init() ::again:: loaddata() if #planes < 2 then goto again end end'
    for src in (calling_init_again, naming_env, in_a_loop, going_back):
        assert len(direct_calls(lowered(src, "_init"))) == 1, src


def test_a_call_at_the_start_reading_the_console_or_assigning_a_function_is_left_to_the_cart():
    src = '''
    function pressed() held = btn(0) end
    function define() handler = function() return 1 end end
    function _init() pressed() define() end
    '''
    assert len(direct_calls(lowered(src, "_init", apis=[CONSOLE]))) == 2


def test_the_tables_a_call_at_the_start_left_are_built_from_data_as_the_cart_lays_them_out(tmp_path, run_cart):
    src = '''
    base = {n = 7}
    function loaddata()
      local shared = {name = "s", n = 2}
      kinds = {
        {name = "a", n = 1, maybe = 3, flag = true, nested = shared, mixed = 1, held = base},
        {name = "b", n = 2.5, flag = false, nested = {name = "c", n = 3}, mixed = "x"},
      }
      rows = {shared, shared, {name = "d", n = 4}}
      nums = {1, -2, 3.25, 32767, -32768, -0.5}
      words = {"p", "q"}
      truths = {true, false, true}
      mixed = {1, "two", shared, true}
      dict = {10, 20, 30, name = "dict", [0] = -1, [-3] = 0.5, [2.5] = shared, [true] = "yes"}
      nested = {{1, 2}, {3, 4}, inner = {5}}
    end
    function _init() loaddata() end
    function main()
      local a, b = kinds[1], kinds[2]
      printh(a.name .. a.n .. a.maybe .. tostr(a.flag) .. a.nested.name .. a.mixed .. a.held.n)
      printh(b.name .. b.n .. tostr(b.maybe) .. tostr(b.flag) .. b.nested.name .. b.mixed)
      printh(tostr(rows[1] == rows[2]) .. tostr(rows[1] == a.nested) .. tostr(mixed[3] == rows[1])
             .. tostr(dict[2.5] == rows[1]) .. tostr(a.held == base))
      printh(#rows .. #nums .. #words .. #truths .. #mixed .. #dict .. #nested)
      printh(nums[1] .. nums[2] .. nums[3] .. nums[4] .. nums[5] .. nums[6] .. words[1] .. words[2]
             .. tostr(truths[2]) .. mixed[2] .. tostr(mixed[4]))
      printh(dict[1] + dict[2] + dict[3] .. dict.name .. dict[0] .. dict[-3] .. dict[true] .. nested[2][1]
             .. nested.inner[1])
      -- what the dropped tables held lives on where something else holds it
      kinds, rows, mixed, dict = nil, nil, nil, nil
      base.n += 1
      printh(base.n .. nested[1][2])
      return 0
    end
    '''
    c = compile_source(EVALUATOR, src, test_hooks=True)
    init = c[c.index("_init_direct(void) {"):]
    init = init[:init.index("\n}\n")]
    assert init.count("rt_tables_from_data(") == 1
    assert "rt_rawset" not in init and "rt_shape_" not in init and "rt_array_begin" not in init and "rt_array_new" not in init
    run = run_cart(src, tmp_path, Runner.INIT)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ["a13trues17", "b2.5[nil]falsecx", "truetruetruetruetrue", "3623432",
                                       "1-23.2532767-32768-0.5pqfalsetwotrue", "60dict-10.5yes35", "82"]


def test_tables_a_folded_call_gives_where_the_main_chunk_runs_once_are_built_from_data(tmp_path, run_cart):
    src = '''
    function grid(n)
      local rows = {}
      for y = 1, n do
        local row = {}
        for x = 1, n do add(row, {x = x, y = y}) end
        add(rows, row)
      end
      return rows
    end
    cells = grid(3)
    function main()
      for i = 1, 2 do local again = grid(2) printh(again[2][1].y) end
      printh(#cells .. cells[2][3].x .. cells[3][1].y)
      return 0
    end
    '''
    c = compile_source(EVALUATOR, src, test_hooks=True)
    chunk = c[c.index("static void cart_main(rt_closure* self, rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {"):]
    assert chunk[:chunk.index("\n}\n")].count("rt_tables_from_data(") == 1
    # a folded call that may run again builds its tables as code, as fast as it can
    assert c.count("rt_tables_from_data(") == 1
    run = run_cart(src, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ["2", "2", "333"]


def test_folded_tables_built_from_data_take_the_frame_storage_the_analysis_gave_them(tmp_path, run_cart):
    src = '''
    function grid(n)
      local rows = {}
      for y = 1, n do
        local row = {}
        for x = 1, n do add(row, {x = x, y = y}) end
        add(rows, row)
      end
      return rows
    end
    local g = grid(2)
    printh(g[2][1].y + #g .. g[1][2].x)
    function main() return 0 end
    '''
    c = compile_source(EVALUATOR, src, test_hooks=True)
    assert re.search(r"rt_tables_from_data\(D\d+, L\d+_s, NULL, ", c)
    run = run_cart(src, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ["42"]


def test_a_key_written_after_a_folded_table_built_from_data_and_before_anything_reads_it_keeps_its_number(tmp_path, run_cart):
    src = '''
    function makespr() return {x = 2, y = 0} end
    function _init()
      plr = makespr()
      plr.spd = 1.25
    end
    function main()
      printh(plr.spd + plr.x)
      plr.spd += 1
      printh(plr.spd)
      return 0
    end
    '''
    c = compile_source(EVALUATOR, src, test_hooks=True)
    assert "rt_tables_from_data(" in c
    run = run_cart(src, tmp_path, Runner.INIT)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ["3.25", "2.25"]


def test_the_tables_of_builtin_calls_are_sites_apart_from_the_constructors_folded_inside_others(monkeypatch):
    # both are numbered below the global table, and a builtin's tables sharing a folded constructor's number would
    # take on what that constructor's tables hold
    solvers = []
    init = valueflow._Solver.__init__

    def capture(self, *arguments):
        solvers.append(self)
        init(self, *arguments)
    monkeypatch.setattr(valueflow._Solver, "__init__", capture)
    # the test looks at the solver once solved, which empties it
    monkeypatch.setattr(valueflow._Solver, "release", lambda self: None)
    src = '''
    function loaddata() rows = {{1, 2}, {3, 4, 5}, {"a"}} end
    function _init() loaddata() end
    function main()
      local pieces = split(tostr(rnd(10)) .. ",x")
      printh(#rows[1] .. #pieces .. pieces[2])
      return 0
    end
    '''
    compile_source(EVALUATOR, src, test_hooks=True)
    solver = solvers[-1]
    constructors = {op.source.expression for lowered in solver.functions.values() for block in lowered.blocks
                    for op in block.operations if isinstance(op, ir.Allocate)}
    assert any(site < 0 for site in constructors)
    assert solver.builtin_sites
    assert not constructors & set(solver.builtin_sites.values())


def test_a_call_at_the_start_reads_the_tables_it_is_given_as_the_folding_cart_laid_them_out(tmp_path, run_cart):
    # the folding cart keeps names' elements as string handles and steps' as numbers, and props has a hash part:
    # given tables laid out otherwise would be read as garbage
    src = '''
    names = {"easy", "normal", "hard", "impossible"}
    steps = {3, 1.5, -2, 0.25}
    props = {x = 4, label = "hi", 7}
    pick = 1
    function title()
      local s = ""
      for i = 1, #names do
        if names[i] == names[pick + 1] then s = s .. "*" end
        s = s .. names[i] .. ","
      end
      shown = s .. steps[2] * steps[4] .. steps[3] .. props.x .. props.label .. props[1]
    end
    function _init() title() end
    function main()
      printh(shown)
      title()
      printh(shown)
      return 0
    end
    '''
    assert direct_calls(lowered(src, "_init")) == []
    run = run_cart(src, tmp_path, Runner.INIT)
    assert run.returncode == 0, run.stdout + run.stderr
    folded, ran = run.stdout.splitlines()
    assert folded == ran == "easy,*normal,hard,impossible,0.375-24hi7"


def test_seeds_given_by_calls_folded_alike_are_tables_apart_as_when_the_cart_runs(tmp_path, run_cart):
    # make() folds once for both seeds: a and b sharing what it gave would be one table, and c the one a holds
    src = '''
    function make() return {n = 1} end
    a = make()
    b = make()
    function pick() c = b end
    function _init() pick() end
    function main()
      c.n = 5
      printh(a.n .. b.n .. tostr(c == b) .. tostr(c == a))
      return 0
    end
    '''
    assert direct_calls(lowered(src, "_init")) == []
    run = run_cart(src, tmp_path, Runner.INIT)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout == "15truefalse\n"
