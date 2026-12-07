import re

from conftest import ROOT
from lbw.evaluate import _TYPE_MASK, _Tag


def test_the_evaluators_tags_are_the_runtimes():
    header = (ROOT / "rt" / "rt.h").read_text()
    enum = re.search(r"typedef enum \{(.*?)\} rt_type;", header, re.S).group(1)
    names = [m.group(1) for m in re.finditer(r"^\s*RT_TYPE_([A-Z_]+)", enum, re.M)]
    assert [tag.name for tag in sorted(_Tag)] == names
    assert int(re.search(r"#define RT_TYPE_MASK (\d+)u", header).group(1)) == _TYPE_MASK
