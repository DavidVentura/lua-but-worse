from pathlib import Path

from lbw.layout import RT_STR_PINNED, capacity, layout


def test_string_tag_matches_runtime():
    header = (Path(__file__).resolve().parent.parent / "rt" / "rt.h").read_text()
    import re
    types = re.sub(r"//.*", "", header[header.index("RT_TYPE_NIL = 0"):header.index("} rt_type;")])
    names = re.findall(r"\b(RT_TYPE_[A-Z_]+)\b", types)
    assert names.index("RT_TYPE_STR") == RT_STR_PINNED
    assert "RT_STR_PINNED = RT_TYPE_STR," in header


def test_capacity_leaves_room():
    assert [capacity(n) for n in (1, 3, 4, 6, 7, 12, 13)] == [4, 4, 8, 8, 16, 16, 32]


def test_layout_resolves_collisions_in_insertion_order():
    cap, slots = layout([0, 1, 2, 3, 4, 5])
    assert cap == 8 and len(set(slots)) == 6


def test_layout_matches_runtime_inserts(tmp_path: Path, run_cart):
    # the same fields built through the compiler's layout and through plain inserts must read back the same,
    # and fields added afterwards must still be found where the runtime's own probing put them
    src = """
function main()
	local a = {x=1, y=2, plus=3, minus=4, copy=5, dot=6, p=7, ref_spd=8, only_ref=9, len=10, norm=11, rot=12}
	local b = {}
	for k in all(split("x,y,plus,minus,copy,dot,p,ref_spd,only_ref,len,norm,rot")) do b[k] = a[k] end
	a.extra = 13
	b.extra = 13
	local same = true
	for k, v in pairs(a) do if b[k] != v then same = false end end
	for k, v in pairs(b) do if a[k] != v then same = false end end
	printh(same)
	printh(a.rot + a.extra)
	return 0
end
"""
    run = run_cart(src, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ["true", "25"]
