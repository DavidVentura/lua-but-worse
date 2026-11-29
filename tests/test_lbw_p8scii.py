from pathlib import Path

from lbw.p8scii import CHARS, encode
from test_lbw_cases import run_cart


def test_encode_maps_glyphs_to_single_bytes():
    assert encode("a⬅️b") == b"a\x8bb"
    # editors often drop the variation selector
    assert encode("⬅") == b"\x8b"
    assert encode("♥") == bytes([0x87])


def test_string_literals_are_p8scii(tmp_path: Path):
    run = run_cart('function main() printh(#"⬅️♥" .. " " .. ord("❎")) return 0 end', tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines() == ["2 151"]


def test_printh_table_matches_p8scii(tmp_path: Path):
    # every printable code back out through the runtime's own copy of the table
    run = run_cart("function main() for i = 16, 255 do printh(chr(i)) end return 0 end", tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.split("\n")[:-1] == [CHARS[i] for i in range(16, 256)]
