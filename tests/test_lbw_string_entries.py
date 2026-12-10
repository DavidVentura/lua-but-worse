import pytest

from lbw.compile import compile_source
from conftest import EVALUATOR


def first_and_all(call: str, inputs: str) -> str:
    """A cart printing the first result of `call` taken alone, through the builtin's single-result entry, then
    every result it gives, through the generic one, with its arguments read from a table so none is a constant."""
    return '''
    function show(...)
        local out=tostr(select("#",...))
        for i=1,select("#",...) do out=out..","..tostr((select(i,...))) end
        printh(out)
    end
    function main()
        local args={''' + inputs + '''}
        for round=1,2 do
            -- by keys the compiler doesn't know, as it knows every constant key of a table nothing else writes
            local at=round-round
            local s,i,n=args[at+1],args[at+2],args[at+3]
            local first=''' + call + '''
            printh(tostr(first))
            show(''' + call + ''')
            args[4]=round
        end
        return 0
    end
    '''


def run_lines(source, tmp_path, run_cart):
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    return run.stdout.splitlines()[:2]


# a position and count added to 0 are numbers to the compiler, as the ord entry takes them
@pytest.mark.parametrize('call,inputs,expected', [
    ('ord(s,i+0)', '"hello",2', ['101', '1,101']),
    ('ord(s)', '"hello"', ['104', '1,104']),
    ('ord(s,i+0)', '"hello",9', ['[nil]', '1,[nil]']),
    ('ord(s,i+0)', '"hello",0', ['[nil]', '1,[nil]']),
    ('ord(s,i+0)', '"hello",2.75', ['101', '1,101']),
    ('ord(s,i+0)', '123,2', ['50', '1,50']),
    ('ord(s,i+0,n+0)', '"hello",2,3', ['101', '3,101,108,108']),
    ('ord(s,i+0,n+0)', '"hi",1,0', ['[nil]', '0']),
    ('ord(s,i+0,n+0)', '"hi",2,2', ['105', '2,105,[nil]']),
    ('ord(s,i+0)', '{},1', ['[nil]', '1,[nil]']),
])
def test_ord_first_result_is_the_generic_ones(call, inputs, expected, tmp_path, run_cart):
    source = first_and_all(call, inputs)
    assert 'rt_std_ord(' in compile_source(EVALUATOR, source, test_hooks=True)
    assert run_lines(source, tmp_path, run_cart) == expected


@pytest.mark.parametrize('call,inputs,expected', [
    ('sub(s,i,n)', '"hello",2,3', ['el', '1,el']),
    ('sub(s,i)', '"hello",-2', ['lo', '1,lo']),
    ('sub(s)', '"hello"', ['hello', '1,hello']),
    ('sub(s,i,n)', '"hello",4,2', ['', '1,']),
    ('sub(s,i,n)', '"hello",2,"3"', ['ello', '1,ello']),
    ('sub(s,i,n)', '"hello","2",3', ['el', '1,el']),
    ('sub(s,i,n)', '12345,2,3', ['23', '1,23']),
    ('sub(s,i)', '{},2', ['[nil]', '0']),
    ('sub(s,i,i)', '"hello",3', ['l', '1,l']),
])
def test_sub_first_result_is_the_generic_ones(call, inputs, expected, tmp_path, run_cart):
    source = first_and_all(call, inputs)
    assert 'rt_std_sub(' in compile_source(EVALUATOR, source, test_hooks=True)
    assert run_lines(source, tmp_path, run_cart) == expected


def test_chr_of_one_code_and_of_several(tmp_path, run_cart):
    source = '''
    function main()
        local codes={72,105,"33"}
        -- a write at a key not known leaves no position a constant
        codes[flr(rnd())+1]=codes[1]
        printh(chr(codes[1])..chr(codes[2])..chr(codes[3]))
        printh(chr(codes[1],codes[2],codes[3]))
        printh(tostr(chr(codes[1])==chr(72)))
        return 0
    end
    '''
    assert 'rt_std_chr(' in compile_source(EVALUATOR, source, test_hooks=True)
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['Hi!', 'Hi!', 'true']


def test_characters_taken_apart_and_joined_again(tmp_path, run_cart):
    # one-character strings come from a table the runtime keeps of them; strings built of them must still intern
    # to the same handles as constants spelling the same text
    source = '''
    function main()
        local text="pico-8 rocks"
        local parts={}
        for i=1,#text do add(parts,sub(text,i,i)) end
        local joined=""
        for p in all(parts) do joined=joined..p end
        printh(joined)
        printh(tostr(joined==text)..tostr(parts[1]=="p")..tostr(chr(ord(text,5))=="-"))
        local counts={}
        for p in all(parts) do counts[p]=(counts[p] or 0)+1 end
        printh(counts["o"]..counts[" "])
        return 0
    end
    '''
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['pico-8 rocks', 'truetruetrue', '21']
