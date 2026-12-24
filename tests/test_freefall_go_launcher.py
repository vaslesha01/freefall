"""scripts/freefall_go.py: reads one key from the harness file, nothing else."""

import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("freefall_go", Path(__file__).parents[1] / "scripts" / "freefall_go.py")
launcher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(launcher)
KEY = "oc_sk_test_0000"


@pytest.mark.parametrize("value", [KEY, f'"{KEY}"', f"'{KEY}'"])
@pytest.mark.parametrize("nl", ["\n", "\r\n"])
def test_reads_the_key_under_refs(tmp_path, value, nl):
    f = tmp_path / "c.yaml"
    text = f"version: 1\nrecords:\n  a:\n    secret: other\nrefs:\n  X: y\n  OPENCODE_GO_API_KEY: {value}\n"
    f.write_bytes(text.replace("\n", nl).encode())
    assert launcher.harness_key(f) == KEY


def test_missing_file_or_key_is_empty(tmp_path):
    assert launcher.harness_key(tmp_path / "none.yaml") == ""
    f = tmp_path / "c.yaml"
    f.write_text("records:\n  OPENCODE_GO_API_KEY: elsewhere\nrefs:\n  X: y\n", encoding="utf-8")
    assert launcher.harness_key(f) == ""


def test_no_key_stops_before_freefall(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("OPENCODE_API_KEY", raising=False)
    monkeypatch.setattr(launcher, "harness_key", lambda: "")
    assert launcher.main() == 2 and "DeepSeek Harness" in capsys.readouterr().err
