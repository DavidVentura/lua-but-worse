import pytest

from lbw import ir
from lbw.codegen import CartGen
from lbw.compile import builtins_from
from lbw.lattice import Shapes
from lbw.parser import parse
from lbw.resolve import resolve
from lbw.table_facts import Access, TableFacts
from lbw.valueflow import Fn, Primitive, Str, Table
from conftest import EVALUATOR


class Flow:
    def __init__(self, metas, fields):
        self.metas, self.fields = metas, fields
        self.constructed = {}

    def metatable(self, site):
        return self.metas.get(site, frozenset())

    def field(self, site, name):
        return self.fields.get((site, name), frozenset())

    def string_writes(self, site):
        return frozenset()

    def handlers(self, sites, names):
        return frozenset(handler for site in sites for meta in self.metatable(site) if isinstance(meta, Table)
                         for name in names for handler in self.field(meta.site, name.encode('latin1')))


def reads(source):
    tree = parse(source)
    cart = CartGen(tree, resolve(tree), builtins_from(EVALUATOR, []), [], 'table_facts.lua', True)
    main = next(info for info in cart.function_infos.values() if info.node is not None and info.node.name == 'main')
    return sum(isinstance(op, ir.LoadIndex) for block in cart.lowered_functions[main.index].blocks
               for op in block.operations)


@pytest.mark.parametrize('metatable', [frozenset({Primitive.NIL}), frozenset({Table(2)})])
def test_nil_or_empty_metatable_is_plain(metatable):
    facts = TableFacts(Flow({1: metatable}, {}))
    assert facts.plain(frozenset({Table(1)}), ir.IndexMode.LUA)
    assert not facts.index_invokes(Shapes(frozenset({1})), ir.IndexMode.LUA)


def test_mixed_metatables_and_chained_index():
    flow = Flow({1: frozenset({Primitive.NIL, Table(2)}), 3: frozenset({Table(4)})},
                {(2, b'__index'): frozenset({Table(3)}), (4, b'__index'): frozenset({Fn(5)})})
    facts = TableFacts(flow)
    shapes = Shapes(frozenset({1}))
    assert not facts.plain(frozenset({Table(1)}), ir.IndexMode.LUA)
    assert facts.index_invokes(shapes, ir.IndexMode.LUA, b'x')
    assert not facts.index_invokes(shapes, ir.IndexMode.RAW, b'x')


def test_newindex_chain_and_unrelated_table():
    flow = Flow({1: frozenset({Table(2)}), 3: frozenset({Table(4)}), 6: frozenset({Table(7)})},
                {(2, b'__newindex'): frozenset({Table(3)}), (4, b'__newindex'): frozenset({Fn(5)}),
                 (7, b'__index'): frozenset({Fn(8)})})
    facts = TableFacts(flow)
    assert facts.index_invokes(Shapes(frozenset({1})), ir.IndexMode.LUA, access=Access.WRITE)
    assert not facts.index_invokes(Shapes(frozenset({1})), ir.IndexMode.LUA)
    assert not facts.plain(frozenset({Table(1)}), ir.IndexMode.LUA)
    assert facts.plain(frozenset({Table(1)}), ir.IndexMode.RAW)
    write = facts.indexing(Shapes(frozenset({1})), ir.IndexMode.LUA, b'x', Access.WRITE)
    assert write.destinations == Shapes(frozenset({1, 3}))
    assert write.redirected == Shapes(frozenset({3}))
    assert write.invokes


def test_write_redirection_through_same_site_and_unknown_shape():
    flow = Flow({1: frozenset({Table(2)})}, {(2, b'__newindex'): frozenset({Table(1)})})
    facts = TableFacts(flow)
    write = facts.indexing(Shapes(frozenset({1})), ir.IndexMode.LUA, b'x', Access.WRITE)
    assert write.redirected == Shapes(frozenset({1}))
    assert not write.invokes
    unknown = facts.indexing(Shapes(unknown=True), ir.IndexMode.LUA, b'x', Access.WRITE)
    assert unknown.destinations.unknown and unknown.redirected.unknown and unknown.invokes
    raw = facts.indexing(Shapes(frozenset({1})), ir.IndexMode.RAW, b'x', Access.WRITE)
    assert raw.destinations == Shapes(frozenset({1}))
    assert not raw.redirected.sites and not raw.redirected.unknown and not raw.invokes


def test_present_key_skips_index_and_newindex():
    flow = Flow({1: frozenset({Table(2)})},
                {(1, b'x'): frozenset({Primitive.NUMBER}), (2, b'__index'): frozenset({Fn(3)}),
                 (2, b'__newindex'): frozenset({Fn(4)})})
    flow.constructed[1] = frozenset({b'x'})
    facts = TableFacts(flow)
    shapes = Shapes(frozenset({1}))
    assert not facts.index_invokes(shapes, ir.IndexMode.LUA, b'x')
    assert not facts.index_invokes(shapes, ir.IndexMode.LUA, b'x', Access.WRITE)
    assert facts.index_invokes(shapes, ir.IndexMode.LUA, b'y')
    flow.fields[1, b'x'] |= frozenset({Primitive.NIL})
    assert facts.index_invokes(shapes, ir.IndexMode.LUA, b'x')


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
