from decimal import Decimal

import pytest

from lbw.api import Identifier, Invocation, Number, ParseError, read_macro
from lbw.results import ResultCount, VARYING
from lbw.codegen import api_functions, builtin_names, direct_calls
from lbw.lattice import BOOL, NIL, NONE, NUM
from lbw.fix32 import literal


def test_api_macro_parser_handles_comments_and_nested_parameters(tmp_path):
    path = tmp_path / 'api.h'
    path.write_text('''
    // X(ignored)
    #define API(X) \\
        X(foo, foo_impl, NUMBER, 0, MANY, NUM(-0.5)) /* X(ignored) */ \\
        X(bar, bar_impl, SCALAR, 1, 2, VALUE, NUM(1))
    ''')
    entries = read_macro(path, 'API')
    assert entries[0].arguments[-1] == Invocation('NUM', (Number(Decimal('-0.5')),))
    calls = direct_calls(path, 'API')
    assert calls['foo'][0].entry.defaults == (-32768,)
    assert calls['bar'][0].entry.defaults == (65536,)


def test_direct_api_defaults_read_like_pico8_literals(tmp_path):
    path = tmp_path / 'api.h'
    path.write_text('#define API(X) X(foo, foo_impl, NONE, 0, 2, NUM(0.1), NUM(-0.1))\n')
    assert direct_calls(path, 'API')['foo'][0].entry.defaults == (literal('0.1').bits, -literal('0.1').bits)


@pytest.mark.parametrize('body', [
    'X(foo) unexpected',
    'X(foo',
    'X(foo,)',
    'X(,foo)',
    'X(NUM(1,))',
])
def test_api_parser_rejects_entire_malformed_macro(body, tmp_path):
    path = tmp_path / 'api.h'
    path.write_text('#define API(X) ' + body + '\n')
    with pytest.raises(ParseError):
        read_macro(path, 'API')


def test_api_export_parser_validates_entry_shape(tmp_path):
    path = tmp_path / 'api.h'
    path.write_text('#define API(X) X(foo) X(bar)\n')
    assert builtin_names(path, 'API') == ['foo', 'bar']
    assert read_macro(path, 'API')[0].arguments == (Identifier('foo'),)
    path.write_text('#define API(X) X(foo,bar)\n')
    with pytest.raises(ParseError):
        builtin_names(path, 'API')


def test_api_functions_declare_what_they_give(tmp_path):
    path = tmp_path / 'api.h'
    path.write_text('#define API(X) X(foo, 1, NUMBER|BOOLEAN) X(bar, 0, NONE) X(baz, VARIES, NUMBER)\n')
    found = api_functions(path, 'API')
    assert (found['foo'].results, found['foo'].type) == (ResultCount(1), NUM | BOOL)
    assert (found['bar'].results, found['bar'].type) == (ResultCount(0), NONE)
    # past the values a call gives is nil
    assert (found['baz'].results, found['baz'].type) == (VARYING, NUM | NIL)


@pytest.mark.parametrize('entry', ['foo', 'foo, 1', 'foo, 1, NONE', 'foo, 0, THING', 'foo, 1, NUMBER|'])
def test_api_functions_must_say_what_they_give(tmp_path, entry):
    path = tmp_path / 'api.h'
    path.write_text(f'#define API(X) X({entry})\n')
    with pytest.raises(ParseError):
        api_functions(path, 'API')


def test_api_line_splicing_precedes_comment_lexing(tmp_path):
    path = tmp_path / 'api.h'
    path.write_text('#define API(X) X(foo) /* comment \\\n    continued */ \\\n    X(bar)\n')
    assert builtin_names(path, 'API') == ['foo', 'bar']


@pytest.mark.parametrize('entry', [
    'foo, fn, NUMBER, 0, MANY, NUM(nope)',
    'foo, fn, NUMBER, 0, MANY, NUM(1), VALUE',
    'foo, fn, NUMBER, 0, MANY, NUM(40000)',
    'foo, fn, NUMBER, 3, 1',
    'foo, fn, NUMBER, -1, MANY',
])
def test_direct_api_rejects_invalid_domain_arguments(entry, tmp_path):
    path = tmp_path / 'api.h'
    path.write_text('#define API(X) X(' + entry + ')\n')
    with pytest.raises(ValueError):
        direct_calls(path, 'API')
