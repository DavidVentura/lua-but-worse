import re

import pytest

from lbw.c import KindChecks
from lbw.compile import compile_source
from conftest import EVALUATOR

MODES = pytest.mark.parametrize("kind_checks", [KindChecks.CHECKED, KindChecks.TRUSTED], ids=["checked", "trusted"])


def function_body(generated: str, name: str) -> str:
    match = re.search(rf"\nstatic \w+ f\d+_{name}\w*\([^;{{]*\) {{\n.*?\n}}\n", generated, re.S)
    assert match, name
    return match.group(0)


def check(source, tmp_path, run_cart, kind_checks, expected):
    run = run_cart(source, tmp_path, kind_checks=kind_checks)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == expected


# a reference taken of a value read from a table or a global, for the call it's passed to
RETAINED = re.compile(r"rt_init(_ref)?\(&r\[\d+\], ")


@MODES
def test_an_argument_whose_field_the_callee_overwrites_is_retained(tmp_path, run_cart, kind_checks):
    source = '''
    function clobber(o, t)
        o.t={v=0}
        return t.v
    end
    function make(v) return {t={v=v}} end
    function main()
        local o=make(flr(rnd(1))+5)
        printh(clobber(o, o.t))
        printh(o.t.v)
        return 0
    end
    '''
    main = function_body(compile_source(EVALUATOR, source, test_hooks=True), "main")
    assert RETAINED.search(main)
    check(source, tmp_path, run_cart, kind_checks, ['5', '0'])


@MODES
def test_an_argument_whose_field_the_callee_leaves_alone_is_lent(tmp_path, run_cart, kind_checks):
    source = '''
    function reads(o, t)
        o.n+=1
        return t.v+o.n
    end
    function make(v) return {t={v=v},n=0} end
    function main()
        local o=make(flr(rnd(1))+5)
        printh(reads(o, o.t))
        printh(reads(o, o.t))
        return 0
    end
    '''
    main = function_body(compile_source(EVALUATOR, source, test_hooks=True), "main")
    assert not RETAINED.search(main)
    check(source, tmp_path, run_cart, kind_checks, ['6', '7'])


@MODES
def test_an_argument_read_from_a_global_the_callee_replaces_is_retained(tmp_path, run_cart, kind_checks):
    source = '''
    g={v=3}
    function replace(t)
        g={v=9}
        return t.v
    end
    function keep(t)
        return t.v+1
    end
    function main()
        printh(keep(g))
        printh(replace(g))
        printh(g.v)
        return 0
    end
    '''
    main = function_body(compile_source(EVALUATOR, source, test_hooks=True), "main")
    assert len(RETAINED.findall(main)) == 1
    check(source, tmp_path, run_cart, kind_checks, ['4', '3', '9'])


@MODES
def test_a_method_dropping_its_receivers_metatable_keeps_its_closure(tmp_path, run_cart, kind_checks):
    source = '''
    function new(tag)
        local methods={}
        methods.go=function(self)
            setmetatable(self,nil)
            local s=tag
            for i=1,3 do s=s..i end
            return s
        end
        return setmetatable({},{__index=methods})
    end
    function main()
        local o=new("t")
        printh(o:go())
        printh(tostr(o.go))
        return 0
    end
    '''
    check(source, tmp_path, run_cart, kind_checks, ['t123', '[nil]'])


@MODES
def test_a_method_that_leaves_its_class_alone_lends_its_closure(tmp_path, run_cart, kind_checks):
    source = '''
    function new(tag)
        local cls={}
        cls.__index=cls
        cls.go=function(self) self.n+=1 return tag..self.n end
        return setmetatable({n=0},cls)
    end
    function main()
        local o=new("t")
        printh(o:go())
        printh(o:go())
        return 0
    end
    '''
    main = function_body(compile_source(EVALUATOR, source, test_hooks=True), "main")
    assert "rt_incref(" not in main
    check(source, tmp_path, run_cart, kind_checks, ['t1', 't2'])
