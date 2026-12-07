import re

import pytest

from lbw.c import KindChecks
from lbw.compile import compile_source
from conftest import EVALUATOR
from test_lbw_lending import function_body

MODES = pytest.mark.parametrize("kind_checks", [KindChecks.CHECKED, KindChecks.TRUSTED], ids=["checked", "trusted"])

# a call of a cart function straight through its native entry
DIRECT = re.compile(r"f\d+_anon_[a-z]+\(")
# a reference taken of a value read from a table's field, for the operator it's passed to
RETAINED = re.compile(r"rt_init(_ref)?\(&r\[\d+\], rt_\w+_at\(")


def check(source, tmp_path, run_cart, kind_checks, expected):
    run = run_cart(source, tmp_path, kind_checks=kind_checks)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == expected


@MODES
def test_orderings_call_their_metamethod_with_greater_than_swapping_the_operands(tmp_path, run_cart, kind_checks):
    source = '''
    tbox = {
        __lt = function(a, b) return a.w < b.w end,
        __le = function(a, b) return a.w <= b.w end,
    }
    function box(w) return setmetatable({w = w}, tbox) end
    function order(a, b)
        return tostr(a < b) .. " " .. tostr(a > b) .. " " .. tostr(a <= b) .. " " .. tostr(a >= b)
    end
    function main()
        local n = flr(rnd(1))
        printh(order(box(n + 1), box(n + 2)))
        printh(order(box(n + 2), box(n + 2)))
        return 0
    end
    '''
    order = function_body(compile_source(EVALUATOR, source, test_hooks=True), "order")
    assert not re.search(r"rt_(lt|le)(_fast)?\(", order)
    assert len(DIRECT.findall(order)) == 4
    check(source, tmp_path, run_cart, kind_checks, ["true false true false", "false false true true"])


@MODES
def test_equality_calls_its_metamethod_only_for_two_tables_that_are_not_one(tmp_path, run_cart, kind_checks):
    source = '''
    asked = 0
    tbox = {__eq = function(a, b) asked += 1 return a.w == b.w end}
    function box(w) return setmetatable({w = w}, tbox) end
    function same(a, b) return tostr(a == b) .. " " .. tostr(a != b) end
    function main()
        local n = flr(rnd(1))
        local a = box(n + 1)
        printh(same(a, a) .. " " .. asked)
        printh(same(a, box(n + 1)) .. " " .. asked)
        printh(same(a, box(n + 3)) .. " " .. asked)
        return 0
    end
    '''
    same = function_body(compile_source(EVALUATOR, source, test_hooks=True), "same")
    assert "rt_std_rawequal(" in same
    assert len(DIRECT.findall(same)) == 2
    check(source, tmp_path, run_cart, kind_checks, ["true false 0", "true false 2", "false true 4"])


@MODES
def test_length_and_concatenation_call_their_metamethods(tmp_path, run_cart, kind_checks):
    source = '''
    tbox = {
        __len = function(a) return a.w * 2 end,
        __concat = function(a, b) return a.w .. "+" .. b end,
    }
    function box(w) return setmetatable({w = w}, tbox) end
    function show(a) return #a .. " " .. (a .. "x") end
    function main()
        printh(show(box(flr(rnd(1)) + 3)))
        return 0
    end
    '''
    show = function_body(compile_source(EVALUATOR, source, test_hooks=True), "show")
    assert "rt_len(" not in show
    assert len(DIRECT.findall(show)) == 2
    check(source, tmp_path, run_cart, kind_checks, ["6 3+x"])


@MODES
def test_unary_minus_passes_its_metamethod_the_operand_twice(tmp_path, run_cart, kind_checks):
    source = '''
    tbox = {__unm = function(a, b) return a.w + b.w end}
    function box(w) return setmetatable({w = w}, tbox) end
    function negate(a) return -a end
    function main()
        printh(negate(box(flr(rnd(1)) + 3)))
        return 0
    end
    '''
    negate = function_body(compile_source(EVALUATOR, source, test_hooks=True), "negate")
    assert "rt_unm(" not in negate
    assert len(DIRECT.findall(negate)) == 1
    check(source, tmp_path, run_cart, kind_checks, ["6"])


@MODES
def test_a_number_joined_before_a_table_is_passed_to_its_metamethod_as_a_number(tmp_path, run_cart, kind_checks):
    source = '''
    tbox = {__concat = function(a, b) return type(a) .. ":" .. a end}
    function box(w) return setmetatable({w = w}, tbox) end
    function join(n, a) return n .. a end
    function main()
        printh(join(flr(rnd(1)) + 7, box(1)))
        printh(join("s", box(1)))
        return 0
    end
    '''
    join = function_body(compile_source(EVALUATOR, source, test_hooks=True), "join")
    assert DIRECT.search(join)
    check(source, tmp_path, run_cart, kind_checks, ["number:7", "string:s"])


OPERANDS = '''
seen = {n = 0}
tv = {__add = function(a, b) %s return a.n + b.n end}
function make(n) return setmetatable({n = n}, tv) end
function main()
    local k = flr(rnd(1))
    holder = {p = make(k + 1), q = make(k + 2)}
    local o = holder
    printh(o.p + o.q)
    printh(o.p.n)
    return 0
end
'''


@MODES
def test_an_operand_whose_field_the_metamethod_leaves_alone_is_lent(tmp_path, run_cart, kind_checks):
    source = OPERANDS % "seen.n += 1"
    main = function_body(compile_source(EVALUATOR, source, test_hooks=True), "main")
    assert DIRECT.search(main)
    assert not RETAINED.search(main)
    check(source, tmp_path, run_cart, kind_checks, ["3", "1"])


@MODES
def test_an_operand_whose_field_the_metamethod_overwrites_is_retained(tmp_path, run_cart, kind_checks):
    source = OPERANDS % "holder.p = make(9)"
    main = function_body(compile_source(EVALUATOR, source, test_hooks=True), "main")
    assert DIRECT.search(main)
    assert RETAINED.search(main)
    check(source, tmp_path, run_cart, kind_checks, ["3", "9"])
