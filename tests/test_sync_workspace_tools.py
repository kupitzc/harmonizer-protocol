"""Tests for tools/sync_workspace_tools.py."""

from __future__ import annotations

import importlib.util
from pathlib import Path

SPEC = importlib.util.spec_from_file_location(
    "sync_workspace_tools", Path(__file__).resolve().parents[1] / "tools" / "sync_workspace_tools.py"
)
sync = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sync)


def _tree(tmp_path: Path) -> tuple[Path, Path]:
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    (src / "same.py").write_bytes(b"x = 1\n")
    (dst / "same.py").write_bytes(b"x = 1\r\n")  # line endings alone are not drift
    (src / "changed.py").write_text("new\n", encoding="utf-8")
    (dst / "changed.py").write_text("old\n", encoding="utf-8")
    (src / "missing.py").write_text("m\n", encoding="utf-8")
    (dst / "private_only.py").write_text("keep\n", encoding="utf-8")
    return src, dst


def test_check_reports_drift_without_writing(tmp_path, capsys):
    src, dst = _tree(tmp_path)
    assert sync.main([str(dst), "--check", "--source", str(src)]) == 1
    out = capsys.readouterr().out
    assert "changed: changed.py" in out and "missing: missing.py" in out
    assert "target_only: private_only.py" in out
    assert (dst / "changed.py").read_text(encoding="utf-8") == "old\n"
    assert not (dst / "missing.py").exists()


def test_sync_copies_drift_and_keeps_target_only_files(tmp_path):
    src, dst = _tree(tmp_path)
    assert sync.main([str(dst), "--source", str(src)]) == 0
    assert (dst / "changed.py").read_text(encoding="utf-8") == "new\n"
    assert (dst / "missing.py").is_file()
    assert (dst / "private_only.py").read_text(encoding="utf-8") == "keep\n"
    assert (dst / "same.py").read_bytes() == b"x = 1\r\n"
    assert sync.main([str(dst), "--check", "--source", str(src)]) == 0


def test_refuses_canonical_as_target(tmp_path):
    src, _ = _tree(tmp_path)
    assert sync.main([str(src), "--source", str(src)]) == 2
