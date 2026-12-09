from decimal import Decimal
from pathlib import Path

import pytest

from lbw.api import Identifier, Invocation, Number, ParseError, read_macro
from lbw.results import ResultCount, VARYING
from lbw.codegen import api_functions, builtin_names, direct_calls
from lbw.builtin_facts import Builtin, Calls, Retains
from lbw.lattice import BOOL, NIL, NONE, NUM, STR, TAB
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
    path.write_text('#define API(X) X(foo, 1, NUMBER|BOOLEAN, NONE) X(bar, 0, NONE, NONE) X(baz, VARIES, NUMBER, NONE)\n')
    found = api_functions(path, 'API')
    assert (found['foo'].results, found['foo'].type) == (ResultCount(1), NUM | BOOL)
    assert (found['bar'].results, found['bar'].type) == (ResultCount(0), NONE)
    # past the values a call gives is nil
    assert (found['baz'].results, found['baz'].type) == (VARYING, NUM | NIL)


def test_api_functions_can_give_nil(tmp_path):
    path = tmp_path / 'api.h'
    path.write_text('#define API(X) X(foo, 1, STRING|NIL, NONE)\n')
    assert api_functions(path, 'API')['foo'].type == STR | NIL


def test_api_functions_take_every_fact_from_the_header(tmp_path):
    path = tmp_path / 'api.h'
    path.write_text('#define API(X) X(plain, 0, NONE, NONE) X(busy, 1, TABLE, RETAINS|READS|CALLS|SUSPENDS|ALLOCATES)\n')
    found = api_functions(path, 'API')
    assert found['plain'] == Builtin(
        results=ResultCount(0), type=NONE, retains=Retains.NOTHING, reads=False, writes=False, array_writes=False,
        allocates=False, external=True, suspends=False, calls=Calls.NEVER, numeric=None, fails=True)
    assert found['busy'] == Builtin(
        results=ResultCount(1), type=TAB, retains=Retains.EVERYTHING, reads=True, writes=False, array_writes=False,
        allocates=True, external=True, suspends=True, calls=Calls.ALWAYS, numeric=None, fails=True)


def test_console_api_facts_are_the_headers(tmp_path):
    header = Path(__file__).resolve().parents[2] / 'src' / 'console_api.h'
    found = api_functions(header, 'CONSOLE_API')
    assert (found['flip'].calls, found['flip'].suspends) == (Calls.ALWAYS, True)
    assert found['menuitem'].retains == Retains.EVERYTHING
    assert found['pal'].reads
    assert (found['spr'].retains, found['spr'].calls) == (Retains.NOTHING, Calls.NEVER)
    # a header that says otherwise is what the compiler then believes
    text = header.read_text().replace('X(spr, 0, NONE, NONE)', 'X(spr, 0, NONE, RETAINS|CALLS)')
    path = tmp_path / 'console_api.h'
    path.write_text(text)
    changed = api_functions(path, 'CONSOLE_API')['spr']
    assert (changed.retains, changed.calls) == (Retains.EVERYTHING, Calls.ALWAYS)


def test_results_can_depend_on_how_many_arguments_a_call_passes(tmp_path):
    path = tmp_path / 'api.h'
    path.write_text('#define API(X) X(foo, BY_COUNT(0, 2, 1), NUMBER, NONE) X(bar, BY_COUNT(1), NUMBER, NONE)\n')
    found = api_functions(path, 'API')
    counts = [found['foo'].results_for(ResultCount(n), n) for n in range(4)]
    assert counts == [ResultCount(0), ResultCount(2), ResultCount(1), ResultCount(1)]
    # a call whose count is unknown can give any of those for as many as it passes at least
    assert found['foo'].results_for(VARYING, 0) == VARYING
    assert found['foo'].results_for(VARYING, 2) == ResultCount(1)
    assert found['foo'].type == NUM
    assert found['bar'].results_for(VARYING, 0) == ResultCount(1)
    assert found['bar'].type == NUM


@pytest.mark.parametrize('entry', ['foo', 'foo, 1', 'foo, 1, NONE', 'foo, 0, THING', 'foo, 1, NUMBER|',
                                   'foo, 0, NONE', 'foo, 1, NUMBER, THING', 'foo, 1, NUMBER, CALLS|CALLS',
                                   'foo, 1, NUMBER, NONE, NONE', 'foo, BY_COUNT(), NUMBER, NONE',
                                   'foo, BY_COUNT(1, 0), NONE, NONE'])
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
