from functools import partial
import re

import pytest

from lbw.cartfold import Folding
from lbw.codegen import CodegenError, ParseError, direct_calls
from lbw.compile import builtins_from, compile_source
from lbw.results import ResultCount
from lbw.valueflow import NUM, STR
from conftest import EVALUATOR

# these look at calls of the cart's own functions, which on constants would be worked out at compile time instead
compile_source = partial(compile_source, folding=Folding.BUILTINS)


def test_constructors_of_constant_numbers_copy_their_fix32_words_from_data(tmp_path, run_cart):
    numbers = ",".join(str(i) for i in range(300))
    src = f'''
    function big() local t = split"{numbers}" return t[300] + #t end
    function small() local t = {{1, 2, 0x0.8, -3}} return t[3] + t[4] + #t end
    function main() printh(big()) printh(small()) return 0 end
    '''
    generated = compile_source(EVALUATOR, src, test_hooks=True)
    assert re.search(r"static const int32_t D\d+\[300\] = \{\(int32_t\)0x00000000, \(int32_t\)0x00010000,", generated)
    assert re.search(r"static const int32_t D\d+\[4\] = \{\(int32_t\)0x00010000, \(int32_t\)0x00020000, "
                     r"\(int32_t\)0x00008000, \(int32_t\)0xfffd0000\}", generated)
    # an array of numbers keeps their words, so the data is copied in as it is
    assert len(re.findall(r"rt_array_(?:begin|new)\(\d+, RT_SLOT_NUMBER, ", generated)) == 2
    assert len(re.findall(r"memcpy\(\w+, D\d+, sizeof\(D\d+\)\);", generated)) == 2
    # past what frame storage holds, the table is the heap's, still written in place
    assert "rt_array_new(300, RT_SLOT_NUMBER, RT_COUNTING_NEVER, &" in generated and "rt_rawset" not in generated
    run = run_cart(src, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ["599", "1.5"]


def test_constructors_of_mixed_constants_copy_their_values_from_data(tmp_path, run_cart):
    src = '''
    function mixed() local t = {1, "a", true, "b", nil} return #t .. t[2] .. t[4] .. tostr(t[3]) end
    function same() local t = {1, "a", true, "b", nil} return #t end
    function stored(x) local t = {1, "a", true, x} return #t end
    function main() printh(mixed()) printh(same()) printh(stored(rnd(1))) return 0 end
    '''
    generated = compile_source(EVALUATOR, src, test_hooks=True)
    # the same constants are one array in the cart's data however many constructors copy them
    assert len(re.findall(r"static const rt_value D\d+\[5\] = \{RT_NUM_BITS\(\(\(int32_t\)0x00010000\)\), RT_CONST_STR\(\d+\), RT_TRUE_V, "
                          r"RT_CONST_STR\(\d+\), RT_NIL_V\};", generated)) == 1
    assert generated.count("memcpy(") == 2
    run = run_cart(src, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ["4abtrue", "4", "4"]


def test_constructors_of_constant_strings_copy_their_handles_from_data(tmp_path, run_cart):
    src = 'function main() local t = split"ab,c,,d" printh(#t .. t[1] .. t[2] .. t[4]) return 0 end'
    generated = compile_source(EVALUATOR, src, test_hooks=True)
    # an array of strings keeps their handles, each a string's index plus one, of pinned ones as they are constants
    assert re.search(r"static const uint16_t D\d+\[4\] = \{\d+, \d+, \d+, \d+\};", generated)
    assert re.search(r"rt_array_begin\(4, RT_SLOT_STRING, RT_COUNTING_NEVER, (?:\w+|\(rt_table_storage\*\)\(L\d+_frame \+ [^,]+\)), RT_FRAME_\w+, &r\[\d+\]\);\n *memcpy\(", generated)
    run = run_cart(src, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ["4abcd"]


def test_constructors_of_constant_strings_and_nils_copy_nil_as_handle_0(tmp_path, run_cart):
    src = 'function main() local t = {"ab", "c", nil, "d", "e"} printh(#t .. t[1] .. tostr(t[3]) .. t[5]) return 0 end'
    generated = compile_source(EVALUATOR, src, test_hooks=True)
    assert re.search(r"static const uint16_t D\d+\[5\] = \{\d+, \d+, 0, \d+, \d+\};", generated)
    run = run_cart(src, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ["5ab[nil]e"]


def test_a_few_constants_are_stored_one_by_one():
    generated = compile_source(EVALUATOR, 'function main() local t = {1, "a", 3} return #t end', test_hooks=True)
    assert "static const rt_value D" not in generated and "memcpy(" not in generated


WORDS_API = """
#define API(X) X(poke4, 0, NONE, NONE)
#define DIRECT(X) X(poke4, p8_poke4_words, NONE, 0, MANY, NUM(0), NUMS(0.5))
"""


@pytest.fixture
def words_api(tmp_path):
    header = tmp_path / "api.h"
    header.write_text(WORDS_API)
    return [(header, "API", "p8_", "DIRECT")]


def test_nums_take_the_arguments_past_the_parameters_as_words(words_api):
    call, = direct_calls(words_api[0][0], "DIRECT")["poke4"]
    assert call.entry.words == 0x8000 and call.most is None
    # a constant fits, read as a number when compiling; an argument of unknown kind or count doesn't
    assert call.fits(ResultCount(3), [NUM, NUM, STR], [True, False, True])
    assert not call.fits(ResultCount(3), [NUM, NUM, STR], [True, False, False])
    assert not call.fits(ResultCount(None), [NUM], [False])


def test_constant_words_are_read_as_the_runtime_reads_them_and_kept_as_data(words_api):
    generated = compile_source(EVALUATOR, '''
    function main()
      poke4(unpack(split"0x5600,1,,0x1.8,abc"))
      poke4(0x5000, nil, "0x10")
      local x = rnd(3)
      poke4(0x5000, x, 2)
      poke4(0x5000, tostr(x))
      return 0
    end
    ''', words_api, test_hooks=True)
    assert re.search(r"static const int32_t D\d+\[4\] = \{\(int32_t\)0x00010000, \(int32_t\)0x00000000, "
                     r"\(int32_t\)0x00018000, \(int32_t\)0x00000000\};", generated)
    # nil is the entry's default; a string spelling a number is that number
    assert re.search(r"static const int32_t D\d+\[2\] = \{\(int32_t\)0x00008000, \(int32_t\)0x00100000\};", generated)
    assert re.search(r"p8_poke4_words\(\w+, \(const int32_t\[\]\)\{\w+, \(int32_t\)0x00020000\}, 2\);", generated)
    # a string the compiler can't read stays with the generic entry
    assert generated.count("p8_poke4_words(") == 3 and "p8_poke4(NULL" in generated


def test_an_entry_taking_words_must_give_a_fixed_number_of_results(tmp_path):
    header = tmp_path / "api.h"
    header.write_text("#define API(X) X(peek, VARIES, NUMBER, NONE)\n"
                      "#define DIRECT(X) X(peek, p8_peek_words, NUMBER, 0, MANY, NUM(0), NUMS(0))\n")
    with pytest.raises(ValueError, match="varying number of results"):
        builtins_from(EVALUATOR, [(header, "API", "p8_", "DIRECT")])


def test_the_carts_strings_are_one_run_of_bytes_its_offsets_can_reach():
    generated = compile_source(EVALUATOR, 'function main() printh("ab" .. "cd") return 0 end', test_hooks=True)
    assert re.search(r'static const char K_BYTES\[\] =\n(    ".*"\n)*    ".*";', generated)
    strings = " ".join(f'printh("{i:05d}{"x" * 9000}")' for i in range(8))
    with pytest.raises(CodegenError, match="more than K_OFFSETS can reach"):
        compile_source(EVALUATOR, f"function main() {strings} return 0 end", test_hooks=True)


COUNTED_API = """
#define API(X) X(spr, 0, NONE, NONE)
#define DIRECT(X) X(spr, p8_spr_values, NONE, 0, MANY, VALUE, VALUE, COUNT)
"""


def test_a_counted_entry_takes_how_many_arguments_the_call_passes(tmp_path):
    header = tmp_path / "api.h"
    header.write_text(COUNTED_API)
    call, = direct_calls(header, "DIRECT")["spr"]
    assert call.entry.counted and len(call.entry.params) == 2
    generated = compile_source(EVALUATOR, '''
    function main()
      spr(1)
      spr(1, nil)
      local t = {}
      for i = 1, rnd(3) do add(t, i) end
      spr(unpack(t))
      return 0
    end
    ''', [(header, "API", "p8_", "DIRECT")], test_hooks=True)
    # a nil the call passes and one it doesn't come the same, told apart by the count, which is the expansion's when
    # the call passes a varying number
    assert re.search(r"p8_spr_values\(\w+, \w+, 1\);", generated)
    assert re.search(r"p8_spr_values\(\w+, \w+, 2\);", generated)
    assert re.search(r"p8_spr_values\(\w+, \w+, [A-Za-z]\w*\);", generated)


def test_a_counted_entry_cant_take_the_argument_array(tmp_path):
    header = tmp_path / "api.h"
    for params in ("ARGS", "NUM(0), NUMS(0)"):
        header.write_text(f"#define DIRECT(X) X(spr, p8_spr_args, NONE, 0, MANY, {params}, COUNT)\n")
        with pytest.raises(ParseError, match="comes with its count"):
            direct_calls(header, "DIRECT")
