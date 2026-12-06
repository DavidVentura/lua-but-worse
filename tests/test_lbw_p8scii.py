from pathlib import Path

import pytest

from lbw.lexer import LexError, tokenize
from lbw.p8scii import CHARS, encode


def test_encode_maps_glyphs_to_single_bytes():
    assert encode("a⬅️b") == b"a\x8bb"
    # editors often drop the variation selector
    assert encode("⬅") == b"\x8b"
    assert encode("♥") == bytes([0x87])


def test_string_literals_are_p8scii(tmp_path: Path, run_cart):
    run = run_cart('function main() printh(#"⬅️♥" .. " " .. ord("❎")) return 0 end', tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ["2 151"]


def test_printh_table_matches_p8scii(tmp_path: Path, run_cart):
    # every printable code back out through the runtime's own copy of the table
    run = run_cart("function main() for i = 16, 255 do printh(chr(i)) end return 0 end", tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.split("\n")[:-1] == [CHARS[i] for i in range(16, 256)]


def test_names_with_glyphs_are_the_p8scii_strings_that_spell_them(tmp_path: Path, run_cart):
    source = '''
    function 😐draw() return "face" end
    function main()
        local t={♥x=1}
        t.★y=2
        function t:◆m() return self.♥x end
        local name=split"😐draw"[1]
        printh(_ENV[name]())
        printh(#name)
        printh(t["♥x"]..t["★y"]..t["◆m"](t))
        for k in pairs(t) do if k=="♥x" then printh(#k) end end
        return 0
    end
    '''
    run = run_cart(source, tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ["face", "5", "121", "2"]


def test_names_pico8_cannot_represent_are_refused():
    with pytest.raises(LexError, match="can't represent"):
        tokenize("x€ = 1")
