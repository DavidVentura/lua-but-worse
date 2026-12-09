import re

import pytest

from lbw.c import KindChecks
from lbw.compile import compile_source
from conftest import EVALUATOR
from test_lbw_dispatch import function_body

MODES = pytest.mark.parametrize("kind_checks", [KindChecks.CHECKED, KindChecks.TRUSTED], ids=["checked", "trusted"])

MEMORY_API = """
#define API(X) X(poke, 0, NONE, NONE) X(peek, 1, NUMBER, NONE)
#define DIRECT(X)
"""

MEMORY = """
static uint8_t memory[0x100];
uint8_t rt_peek(uint16_t addr) { return memory[addr & 0xff]; }
void p8_poke(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    (void)out; (void)nout;
    uint16_t addr = (uint16_t)(args[0].num.bits >> 16);
    for (uint16_t i = 1; i < nargs; i++) memory[(addr + i - 1) & 0xff] = (uint8_t)(args[i].num.bits >> 16);
}
void p8_peek(rt_value* out, uint8_t nout, const rt_value* args, uint16_t nargs) {
    (void)nargs;
    if (nout > 0) out[0] = RT_INT(memory[(args[0].num.bits >> 16) & 0xff]);
}
int main(void) { cart_exports()->run_main(); return 0; }
"""


@MODES
def test_results_of_a_known_count_move_into_poke_and_a_constructor(tmp_path, runtime, kind_checks):
    # each consumer takes the results as one array: neither copies them out of slots nor releases each after
    source = """
    function three(a) return a, a + 1, a + 2 end
    function named(s) return s .. "a", s .. "b" end
    function main()
        local x = flr(rnd(1)) + 1
        poke(0x10, three(x))
        __internal_debug_assert_eq(peek(0x10) * 100 + peek(0x11) * 10 + peek(0x12), 123)
        local t = {9, three(x)}
        __internal_debug_assert_eq(#t, 4)
        __internal_debug_assert_eq(t[1] * 1000 + t[2] * 100 + t[3] * 10 + t[4], 9123)
        local s = {named(tostr(x))}
        __internal_debug_assert_eq(s[1] .. s[2], "1a1b")
        printh("ok")
        return 0
    end
    main()
    """
    header = tmp_path / "api.h"
    header.write_text(MEMORY_API)
    generated = compile_source(EVALUATOR, source, [(header, "API", "p8_", "DIRECT")], kind_checks=kind_checks)
    main = function_body(generated, "main")
    assert len(re.findall(r"f\d+_(?:three|named)\(NULL, NULL, RT_MULTRET, ", main)) == 3
    assert re.search(r"p8_poke\(NULL, 0, (L\d+_x), (L\d+_n)\);\n *rt_expand_end\(\1, \w+, 1, \2\);", main)
    assert len(re.findall(r"rt_table_setlist\((.*)\n *rt_expand_end\(", main)) == 2
    assert not re.search(r"rt_rawset\([^,]+, RT_INT\(", main) and not re.search(r"rt_release\(&r\[\d+\]\);\n *rt_release\(&r\[", main)
    cart = tmp_path / "cart.c"
    cart.write_text(generated + MEMORY)
    run = runtime.run(runtime.build([cart], tmp_path / "cart"))
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ["ok"]


def test_a_known_count_of_results_returned_whole_goes_straight_to_the_caller():
    generated = compile_source(EVALUATOR, """
    function three(a) return a, a + 1, a + 2 end
    function pass(a) return three(a) end
    function main() local a, b, c = pass(rnd(1)) return c end
    """, test_hooks=True)
    passed = function_body(generated, "pass")
    assert re.search(r"f\d+_three\(NULL, out, nout, ", passed)
    assert "rt_return(" not in passed and "rt_release(" not in passed
