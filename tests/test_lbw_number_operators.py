from conftest import EVALUATOR
from lbw.compile import compile_source

# five is a number the compiler can't work out, so nothing here is folded away
SOURCE = '''
function bits(a, b)
    printh(a & b) printh(a | b) printh(a ^^ b) printh(a << b)
    printh(a >> b) printh(a >>> b) printh(a <<> b) printh(a >>< b)
end
function divide(a, b)
    printh(a / 16) printh(a \\ 8) printh(a % 32) printh(a / 0)
    printh(a / b) printh(a \\ b) printh(a % b)
end
function main()
    local five = flr(rnd(1)) + 5
    bits(five, 3)
    bits(-five, 3)
    divide(five * 20, five + 2)
    divide(-five * 20, five + 2)
    local six = sub("6" .. five, 1, 1)
    printh(six & 3)
    return 0
end
'''


def function_body(c: str, name: str) -> str:
    body = c[c.index(f'// {name} '):]
    return body[:body.index('\n}\n')]


def test_operators_on_numbers_are_written_out():
    c = compile_source(EVALUATOR, SOURCE, test_hooks=True)
    bits = function_body(c, 'bits')
    for operation in ('band', 'bor', 'bxor', 'shl', 'shr', 'lshr', 'rotl', 'rotr'):
        assert f'fix32_{operation}(fix32_from_bits(' in bits
    assert 'rt_tonumber_arith(' not in bits and 'rt_arith_num(' not in bits
    divide = function_body(c, 'divide')
    for operation in ('div', 'fdiv', 'mod'):
        assert f'fix32_{operation}(fix32_from_bits(' in divide
    assert divide.count('rt_ndiv(') == 1 and divide.count('rt_nidiv(') == 1 and divide.count('rt_nmod(') == 1


def test_bitwise_operand_that_may_be_a_string_is_coerced():
    c = compile_source(EVALUATOR, SOURCE, test_hooks=True)
    assert 'rt_tonumber_arith(' in function_body(c, 'main')


def test_number_operators_give_pico8_results(tmp_path, run_cart):
    run = run_cart(SOURCE, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == [
        '1', '7', '6', '40', '0.625', '0.625', '40', '0.625',
        '3', '-5', '-8', '-40', '-0.625', '8191.375', '-39.9999', '8191.375',
        '6.25', '12', '4', '32768', '14.2857', '14', '2',
        '-6.25', '-13', '28', '-32768', '-14.2857', '-15', '5',
        '2',
    ]
