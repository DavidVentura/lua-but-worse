from lbw import ast
from lbw.lattice import ANY, FALSY, NIL, NUM, STR
from test_lbw_types import analysis_of_first


def reads(source: str, name: str) -> list[int]:
    info, analysis, res = analysis_of_first(source)

    def walk(node):
        if isinstance(node, ast.Function):
            return []
        if isinstance(node, ast.Name):
            return [analysis.type_of(node, res)] if node.name == name and res.ordinal(node) in analysis.read_types else []
        if isinstance(node, (list, tuple)):
            return [t for item in node for t in walk(item)]
        if hasattr(node, "__dataclass_fields__"):
            return [t for field in node.__dataclass_fields__ for t in walk(getattr(node, field))]
        return []

    return walk(info.node.body)


def test_assignments_narrow_reads_without_changing_lifetime_storage():
    assert reads("""
    function probe()
        local x = 1
        printh(x)
        x = "later"
        printh(x)
    end
    """, "x") == [NUM, STR]


def test_type_guards_narrow_both_branches():
    assert reads("""
    function probe(x)
        if type(x) == "number" then printh(x) else printh(x) end
    end
    """, "x") == [ANY, NUM, ANY & ~NUM]


def test_not_narrows_as_the_test_it_negates_with_the_branches_swapped():
    assert reads("""
    function probe(x)
        if not x then printh(x) else printh(x) end
        if not not x then printh(x) else printh(x) end
        if not (type(x) == "number") then printh(x) else printh(x) end
        if not (x == nil) then printh(x) else printh(x) end
        if not x or x == 1 then printh(x) else printh(x) end
    end
    """, "x") == [ANY, FALSY, ANY & ~FALSY,
                  ANY, ANY & ~FALSY, FALSY,
                  ANY, ANY & ~NUM, NUM,
                  ANY, ANY & ~NIL, NIL,
                  ANY, ANY & ~FALSY, ANY, ANY & ~FALSY]


def test_a_loop_on_not_leaves_its_variable_set():
    assert reads("""
    function probe(x)
        while not x do printh(x) x = 1 end
        printh(x)
    end
    """, "x") == [ANY, FALSY, ANY & ~FALSY]


def test_early_return_excludes_nil_after_the_guard():
    assert reads("""
    function probe(flag)
        local x = flag and 1 or nil
        if x == nil then return end
        printh(x)
    end
    """, "x") == [NUM | NIL, NUM]


def test_calls_invalidate_global_facts():
    found = reads("""
    function probe()
        shared = 1
        local x = shared + 1
        change()
        printh(shared)
    end
    function change() shared = "later" end
    function _update() probe() end
    """, "shared")
    assert found[0] == NUM
    assert found[-1] & STR


def test_loop_and_label_entries_do_not_reuse_stale_facts():
    found = reads("""
    function probe()
        local x = 1
        for i = 1, 2 do
            printh(x)
            x = "later"
        end
        ::again::
        printh(x)
        x = 1
        goto again
    end
    """, "x")
    assert found == [NUM | STR, NUM | STR]


def test_conversions_preserve_arithmetic_error_order(tmp_path, run_cart):
    later = tmp_path / "later"
    later.mkdir()
    run = run_cart("""
    function rhs() printh("rhs") return 1 end
    function main() local bad = "bad" local n = bad + rhs() end
    """, later)
    assert run.returncode != 0
    assert run.stdout.startswith("rhs\nruntime error:")
    earlier = tmp_path / "earlier"
    earlier.mkdir()
    run = run_cart("""
    function rhs() printh("rhs") return 1 end
    function main() local bad = "bad" local n = (bad + 1) + rhs() end
    """, earlier)
    assert run.returncode != 0
    assert run.stdout.startswith("runtime error:")
    assert "rhs\n" not in run.stdout
