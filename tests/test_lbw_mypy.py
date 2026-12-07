from pathlib import Path

from mypy import api

LBW = Path(__file__).resolve().parent.parent
# another change is reworking the value flow's solve, so its types come once that has settled
NOT_YET_TYPED = ("lbw/valueflow.py:",)


def test_lbw_has_no_type_errors(monkeypatch):
    # mypy.ini names the package relative to where mypy runs, and a cache written into the tree would be one more
    # thing to keep out of it
    monkeypatch.chdir(LBW)
    out, err, status = api.run(["--config-file", "mypy.ini", "--cache-dir", "/dev/null"])
    assert not err, err
    errors = [line for line in out.splitlines()
              if ": error:" in line and not line.startswith(NOT_YET_TYPED)]
    assert not errors, "\n".join(errors)
    assert status in (0, 1), out
