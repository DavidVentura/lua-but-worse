import re

from conftest import ROOT
from lbw.evaluate import _Tag


def test_the_evaluators_tags_are_the_runtimes():
    enum = re.search(r"typedef enum \{(.*?)\} rt_tag;", (ROOT / "rt" / "rt.h").read_text(), re.S).group(1)
    names = [m.group(1) for m in re.finditer(r"^\s*RT_([A-Z_]+)", enum, re.M)]
    assert [tag.name for tag in sorted(_Tag)] == names
