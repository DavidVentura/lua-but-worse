import re

from lbw import ir, valueflow
from lbw.codegen import CartGen
from lbw.compile import builtins_from
from lbw.parser import parse
from lbw.resolve import resolve
from conftest import EVALUATOR


def lowered(src: str, name: str = "main") -> list:
    tree = parse(src)
    res = resolve(tree)
    cart = CartGen(tree, res, builtins_from(EVALUATOR, []), [], "cart.lua", True)
    info = next(info for info in valueflow._infos(res).values() if info.node is not None and info.node.name == name)
    return [op for block in cart.lowered_functions[id(info)].blocks for op in block.operations]


def builtin_calls(operations) -> list[str]:
    return [op.target.name for op in operations if isinstance(op, ir.Call) and isinstance(op.target, ir.Builtin)]


def direct_calls(operations) -> list[ir.Call]:
    return [op for op in operations if isinstance(op, ir.Call) and isinstance(op.target, ir.Direct)]


def constants(operations) -> dict[ir.Value, object]:
    return {op.result: op.value for op in operations if isinstance(op, ir.Constant)}


def test_split_of_a_constant_string_becomes_a_constructor_of_its_pieces():
    operations = lowered('function main() local t = split"0x10,,abc,1.5" printh(t[1]) return 0 end')
    assert "split" not in builtin_calls(operations)
    allocate = next(op for op in operations if isinstance(op, ir.Allocate))
    assert allocate.positional and allocate.fields == 4
    known = constants(operations)
    stored = [known[op.value] for op in operations if isinstance(op, ir.StoreIndex) and op.owner == allocate.result]
    assert stored == [0x10 << 16, b"", b"abc", 0x18000]


def test_a_folded_call_spreads_its_results_into_the_arguments_of_the_next():
    operations = lowered('''
    function f(a, b, c) return a end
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
    function f(a, b) return a end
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
