import pytest

from lbw import ir
from lbw.codegen import CartGen
from lbw.compile import builtins_from
from lbw.lattice import Body
from lbw.parser import parse
from lbw.resolve import resolve
from lbw.table_facts import TableFacts
from lbw.valueflow import NO_CHAIN, Fn, Primitive, Str, Table
from conftest import EVALUATOR


class Flow:
    def __init__(self, metas, fields):
        self.metas, self.fields = metas, fields

    def metatable(self, site):
        return self.metas.get(site, frozenset())

    def field(self, site, name):
        return self.fields.get((site, name), frozenset())

    def handlers(self, sites, names):
        return frozenset(handler for site in sites for meta in self.metatable(site) if isinstance(meta, Table)
                         for name in names for handler in self.field(meta.site, name.encode('latin1')))


def compiled(source):
    tree = parse(source)
    return CartGen(tree, resolve(tree), builtins_from(EVALUATOR, []), [], 'table_facts.lua', True)


def reads(source):
    cart = compiled(source)
    main = next(info for info in cart.function_infos.values() if info.node is not None and info.node.name == 'main')
    return sum(isinstance(op, ir.LoadIndex) for block in cart.lowered_functions[main.index].blocks
               for op in block.operations)


def chains(source, name='main'):
    """The indexes and method calls of a constant key of the function of that name, by kind and key, with where the
    solve found their chains of __index or __newindex tables take them."""
    cart = compiled(source)
    main = next(info for info in cart.function_infos.values() if info.node is not None and info.node.name == name)
    function = cart.lowered_functions[main.index]
    found = {}
    for op in (op for block in function.blocks for op in block.operations):
        match op:
            case ir.LoadIndex(_, _, key, mode):
                at = ('read' if mode == ir.IndexMode.LUA else 'rawget', function.constants.get(key))
            case ir.StoreIndex(_, key, _, mode):
                at = ('write' if mode == ir.IndexMode.LUA else 'rawset', function.constants.get(key))
            case ir.Call(_, ir.Method(name)):
                at = ('method', name)
            case _:
                continue
        found[at] = cart.flow.access_chain(main.index, Body.GENERIC, op)
    return cart.flow, found


@pytest.mark.parametrize('metatable', [frozenset({Primitive.NIL}), frozenset({Table(2)})])
def test_nil_or_empty_metatable_is_plain(metatable):
    facts = TableFacts(Flow({1: metatable}, {}))
    assert facts.plain(frozenset({Table(1)}), ir.IndexMode.LUA)


def test_index_and_newindex_handlers_are_not_plain():
    flow = Flow({1: frozenset({Primitive.NIL, Table(2)}), 3: frozenset({Table(4)})},
                {(2, b'__index'): frozenset({Table(3)}), (4, b'__newindex'): frozenset({Fn(5)})})
    facts = TableFacts(flow)
    assert not facts.plain(frozenset({Table(1)}), ir.IndexMode.LUA)
    assert facts.plain(frozenset({Table(1)}), ir.IndexMode.RAW)
    assert not facts.plain(frozenset({Table(3)}), ir.IndexMode.LUA)


def test_chained_index_function_is_called():
    _, found = chains('''
    function main()
        local last=setmetatable({}, {__index=function() return 7 end})
        local t=setmetatable({}, {__index=last})
        printh(t.x)
        return 0
    end
    ''')
    assert found['read', b'x'].invokes and len(found['read', b'x'].redirected) == 1


def test_newindex_chain_redirects_and_calls():
    _, found = chains('''
    function main()
        local target=setmetatable({}, {__newindex=function(t, k, v) rawset(t, k, v) end})
        local proxy=setmetatable({}, {__newindex=target})
        proxy.x=2
        local other=setmetatable({}, {__index=function() return 1 end})
        other.y=3
        return 0
    end
    ''')
    assert found['write', b'x'].invokes and len(found['write', b'x'].redirected) == 1
    assert found['write', b'y'] == NO_CHAIN


def test_present_key_skips_index_and_newindex():
    source = '''
    function show(t)
        printh(t.x)
        printh(t.y)
        t.x=3
        t.z=4
    end
    function main()
        local t=setmetatable({x=1}, {__index=function() return 2 end, __newindex=function() end})
        show(t)
        CLEAR
        return 0
    end
    '''
    _, found = chains(source.replace('CLEAR', ''), 'show')
    assert not found['read', b'x'].invokes and not found['write', b'x'].invokes
    assert found['read', b'y'].invokes and found['write', b'z'].invokes
    _, cleared = chains(source.replace('CLEAR', 'rawset(t, "x", nil) show(t)'), 'show')
    assert cleared['read', b'x'].invokes


def test_method_call_reads_its_method_along_the_chain():
    _, found = chains('''
    function main()
        local class={}
        class.__index=class
        function class:speak() return 1 end
        local fallback=setmetatable({}, {__index=function() return function() return 2 end end})
        local o=setmetatable({}, class)
        local p=setmetatable({}, {__index=fallback})
        printh(o:speak())
        printh(p:talk())
        return 0
    end
    ''')
    assert not found['method', b'speak'].invokes and len(found['method', b'speak'].redirected) == 1
    assert found['method', b'talk'].invokes


def test_index_chain_coming_back_round():
    flow, found = chains('''
    function main()
        local a={}
        local b=setmetatable({}, {__index=a})
        setmetatable(a, {__index=b})
        local c=setmetatable({}, {__index=a})
        local ended=setmetatable({}, {__index=setmetatable({}, {__index=function() return rnd() end})})
        printh(c.x)
        printh(ended.y)
        return 0
    end
    ''')
    assert flow.chain_cycles(found['read', b'x'])
    assert not flow.chain_cycles(found['read', b'y'])


def test_string_access_is_never_plain():
    facts = TableFacts(Flow({}, {}))
    assert not facts.plain(frozenset({Table(1), Str(b'abc')}), ir.IndexMode.LUA)
    assert not facts.plain(frozenset({Primitive.STRING}), ir.IndexMode.RAW)


@pytest.mark.parametrize('meta', ['nil', '{}'])
def test_forward_with_nil_or_empty_metatable(meta):
    assert reads(f'function main() local t=setmetatable({{x=1}}, {meta}) printh(t.x+t.x) return 0 end') == 0


def test_raw_read_does_not_reuse_lua_index_result(tmp_path, run_cart):
    source = '''
    function main()
        local t=setmetatable({}, {__index={x=7}})
        printh(t.x)
        printh(rawget(t, "x"))
        return 0
    end
    '''
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['7', '[nil]']


def test_later_metatable_write_prevents_forwarding(tmp_path, run_cart):
    source = '''
    function main()
        local meta={}
        local t=setmetatable({}, meta)
        printh(t.x)
        meta.__index=function() return 7 end
        printh(t.x)
        return 0
    end
    '''
    assert reads(source) == 2
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['[nil]', '7']


@pytest.mark.parametrize('body', [
    '''local proxy=setmetatable({}, {__newindex=target}) proxy.x=2''',
    '''set(target)''',
    '''same_site(target)''',
])
def test_redirected_write_invalidates_target(body, tmp_path, run_cart):
    source = f'''
    function make() return {{}} end
    function set(target)
        local proxy=setmetatable({{}}, {{__newindex=target}})
        proxy.x=2
    end
    function same_site(target)
        local proxy=make()
        setmetatable(proxy, {{__newindex=target}})
        proxy.x=2
    end
    function main()
        local target=make()
        target.x=1
        local before=target.x
        {body}
        printh(before)
        printh(target.x)
        return 0
    end
    '''
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['1', '2']


def test_index_chain_callback_invalidates_bindings(tmp_path, run_cart):
    source = '''
    value=1
    local redirected=setmetatable({}, {__index=function() value="changed" return 0 end})
    local t=setmetatable({}, {__index=redirected})
    function main()
        local before=value
        local ignored=t.x
        printh(value)
        return 0
    end
    '''
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['changed']


def test_redirected_element_preserves_its_type(tmp_path, run_cart):
    source = '''
    function main()
        local target={"word"}
        local t=setmetatable({}, {__index=target})
        local x=t[1]
        printh(x.."!")
        return 0
    end
    '''
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ['word!']
