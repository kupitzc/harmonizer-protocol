#!/usr/bin/env python3
"""Unit tests for Harmonizer Matrix cell/row freeze coordinator (matrix_freeze.py)."""

from __future__ import annotations

import json
from pathlib import Path
import sys

import pytest

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import matrix_freeze as mf


SAMPLE_COORDS = """# Take Matrix coordinates
| Coord | Topic | Status | Humans | LLMs (who) | Page | Source |
|---|---|---|---|---|---|---|
| R3·T1 | Golden Standard | APPROVED (bold) | 1 | 0 | 02-golden.html | books/posts/02_golden.md |
| R3·T2 | Golden Standard | plain | 0 | 0 | long-golden.html | books/long_takes/long_golden.md |
| R21·T1 | Ride the Lightning | APPROVED (bold) | 1 | 0 | 12-ride.html | books/posts/12_ride.md |
| R21·T2 | Ride the Lightning | plain | 0 | 0 | long-golden.html | books/long_takes/long_golden.md |
| R28·T1 | Real RSI | LLM-only | 0 | 0 | rsi.html | books/posts/rsi.md |
| R28·T2 | Real RSI | LLM-only | 0 | 0 | long-rsi.html | books/long_takes/long_rsi.md |
| R29·T1 | Singularity | LLM-only | 0 | 0 | sing.html | books/posts/sing.md |
| R29·T3 | Singularity | LLM-only | 0 | 0 | e20-sing.html | articles/sing/MANUSCRIPT.md |
"""


def _run(tmp_path: Path, coords: Path, argv: list[str]) -> tuple[int, dict]:
    fdir = tmp_path / "freezes"
    full = ["--root", str(tmp_path), "--freeze-dir", str(fdir), "--coords", str(coords), "--json", *argv]
    # Capture stdout via helper
    import io
    from contextlib import redirect_stdout

    buf = io.StringIO()
    with redirect_stdout(buf):
        code = mf.main(full)
    return code, json.loads(buf.getvalue())


def test_disjoint_cells_and_rows_succeed(tmp_path: Path) -> None:
    coords = tmp_path / "MATRIX_COORDINATES.md"
    coords.write_text(SAMPLE_COORDS, encoding="utf-8")

    # Neon freezes R29.T1, Mira freezes R29.T3 (same row, disjoint tiers) -> PASS!
    c1, p1 = _run(tmp_path, coords, ["freeze", "--seat", "neon", "--scope", "R29.T1", "--as-of", "2026-12-12T10:00:00Z"])
    assert c1 == 0 and p1["lease"]["scopes"] == ["R29·T1"]

    c2, p2 = _run(tmp_path, coords, ["freeze", "--seat", "mira", "--scope", "R29-T3", "--as-of", "2026-12-12T10:05:00Z"])
    assert c2 == 0 and p2["lease"]["scopes"] == ["R29·T3"]

    # Claude adds a brand-new drop-in row while Neon adds a different new row -> PASS!
    c3, _ = _run(tmp_path, coords, ["freeze", "--seat", "claude", "--scope", "NEW:row-a", "--as-of", "2026-12-12T10:06:00Z"])
    c4, _ = _run(tmp_path, coords, ["freeze", "--seat", "neon", "--scope", "NEW:row-b", "--as-of", "2026-12-12T10:06:00Z"])
    assert c3 == 0 and c4 == 0


def test_row_vs_cell_and_new_slug_conflict(tmp_path: Path) -> None:
    coords = tmp_path / "MATRIX_COORDINATES.md"
    coords.write_text(SAMPLE_COORDS, encoding="utf-8")

    c1, _ = _run(tmp_path, coords, ["freeze", "--seat", "neon", "--scope", "R29", "--as-of", "2026-12-12T10:00:00Z"])
    assert c1 == 0

    # Mira tries R29.T3 while Neon holds whole row R29 -> CONFLICT (exit 4)
    c2, p2 = _run(tmp_path, coords, ["check", "--seat", "mira", "--scope", "R29.T3", "--as-of", "2026-12-12T10:10:00Z"])
    assert c2 == 4 and p2["status"] == "CONFLICT"
    assert p2["conflicts"][0]["owner_seat"] == "neon"

    # Same seat renewing own scope succeeds cleanly
    c3, _ = _run(tmp_path, coords, ["freeze", "--seat", "neon", "--scope", "R29", "--ttl", "90", "--as-of", "2026-12-12T10:15:00Z"])
    assert c3 == 0


def test_aliased_source_file_conflict_detected(tmp_path: Path) -> None:
    """R3·T2 and R21·T2 share books/long_takes/long_golden.md — must conflict!"""
    coords = tmp_path / "MATRIX_COORDINATES.md"
    coords.write_text(SAMPLE_COORDS, encoding="utf-8")

    c1, _ = _run(tmp_path, coords, ["freeze", "--seat", "neon", "--scope", "R3.T2", "--as-of", "2026-12-12T10:00:00Z"])
    assert c1 == 0

    c2, p2 = _run(tmp_path, coords, ["freeze", "--seat", "mira", "--scope", "R21.T2", "--as-of", "2026-12-12T10:05:00Z"])
    assert c2 == 4 and p2["status"] == "CONFLICT"
    assert "books/long_takes/long_golden.md" in p2["conflicts"][0]["overlapping_files"]


def test_half_open_expiry_and_thaw(tmp_path: Path) -> None:
    coords = tmp_path / "MATRIX_COORDINATES.md"
    coords.write_text(SAMPLE_COORDS, encoding="utf-8")

    c1, _ = _run(
        tmp_path, coords,
        ["freeze", "--seat", "neon", "--scope", "SINGLETON:build_blog", "--ttl", "30", "--as-of", "2026-12-12T10:00:00Z"],
    )
    assert c1 == 0

    # At exact expiry boundary [10:00, 10:30), lease is expired (half-open) -> Mira clears!
    c2, p2 = _run(
        tmp_path, coords,
        ["check", "--seat", "mira", "--scope", "SINGLETON:build_blog", "--as-of", "2026-12-12T10:30:00Z"],
    )
    assert c2 == 0 and p2["status"] == "PASS"

    # Re-freeze and thaw explicitly
    _run(tmp_path, coords, ["freeze", "--seat", "mira", "--scope", "R28.T1", "--ttl", "60", "--as-of", "2026-12-12T10:31:00Z"])
    c3, p3 = _run(tmp_path, coords, ["thaw", "--seat", "mira", "--scope", "R28.T1", "--as-of", "2026-12-12T10:32:00Z"])
    assert c3 == 0 and len(p3["removed"]) == 1

    c4, _ = _run(tmp_path, coords, ["check", "--seat", "neon", "--scope", "R28.T1", "--as-of", "2026-12-12T10:33:00Z"])
    assert c4 == 0


def test_path_traversal_rejected(tmp_path: Path) -> None:
    coords = tmp_path / "MATRIX_COORDINATES.md"
    coords.write_text(SAMPLE_COORDS, encoding="utf-8")

    c, p = _run(tmp_path, coords, ["check", "--seat", "neon", "--scope", "FILE:../secret.txt"])
    assert c == 1 and p["status"] == "FAIL"


def test_colliding_prefixes_partial_thaw_and_owner_scope(tmp_path):
    coords = tmp_path / "MATRIX_COORDINATES.md"
    seat = "model_" + "x" * 54
    first = "FILE:src/" + "a" * 60 + "_one.md"
    second = first.replace("_one", "_two")
    for key in (first, second):
        code, _ = _run(tmp_path, coords, ["freeze", "--seat", seat, "--scope", key])
        assert code == 0
    code, data = _run(tmp_path, coords, ["status"])
    assert code == 0 and data["active_count"] == 2
    _run(tmp_path, coords, ["freeze", "--seat", "builder_2", "--scope", "NEW:a", "NEW:b"])
    code, _ = _run(tmp_path, coords, ["thaw", "--seat", "builder_2", "--scope", "NEW:a"])
    assert code == 1
    code, _ = _run(tmp_path, coords, ["thaw", "--seat", seat, "--all", "--force", "--reason", "cleanup"])
    assert code == 1
    for key in (first, second, "NEW:a", "NEW:b"):
        assert _run(tmp_path, coords, ["check", "--seat", "fresh", "--scope", key])[0] == 4


def test_future_leases_and_bad_json_survive_prune(tmp_path):
    coords = tmp_path / "MATRIX_COORDINATES.md"
    _run(tmp_path, coords, ["freeze", "--seat", "new", "--scope", "NEW:example",
                            "--as-of", "2026-12-12T11:00:00Z"])
    code, data = _run(tmp_path, coords, ["prune", "--as-of", "2026-12-12T10:59:59Z"])
    assert code == 0 and data["pruned"] == []
    assert _run(tmp_path, coords, ["status", "--as-of", "2026-12-12T11:01:00Z"])[1]["active_count"] == 1
    record = next((tmp_path / "freezes/leases").glob("*.json"))
    record.write_text("{",encoding="utf-8")
    code, data = _run(tmp_path, coords, ["freeze", "--seat", "any", "--scope", "NEW:example"])
    assert code == 1 and data["status"] == "FAIL"
    assert record.read_text() == "{"


def test_registered_coords_fail_closed_and_alias_renewal(tmp_path, monkeypatch):
    monkeypatch.delenv("HZM_MATRIX_COORDS", raising=False)
    coords = tmp_path / "other/docs/MATRIX_COORDINATES.md"
    coords.parent.mkdir(parents=True)
    (tmp_path / "projects.json").write_text(
        json.dumps({"projects": [{"id": "handbook", "path": "other", "visibility": "private", "matrix_coords": "docs/MATRIX_COORDINATES.md"}]})
    )
    assert mf.discover_coords_path(tmp_path) == coords
    assert _run(tmp_path, coords, ["freeze", "--seat", "a", "--scope", "R3.T2"])[0] == 1
    coords.write_text(SAMPLE_COORDS, encoding="utf-8")
    assert _run(tmp_path, coords, ["freeze", "--seat", "a", "--scope", "R3.T2"])[0] == 0
    assert _run(tmp_path, coords, ["check", "--seat", "b", "--scope", "R333"])[0] == 1
    coords.write_text(SAMPLE_COORDS.replace("long_golden.md", "new_name.md"), encoding="utf-8")
    assert _run(tmp_path, coords, ["freeze", "--seat", "a", "--scope", "R3.T2"])[0] == 0
    assert _run(tmp_path, coords, ["check", "--seat", "b", "--scope",
                                   "FILE:books/long_takes/long_golden.md"])[0] == 4


def test_live_writer_keeps_guard_when_marker_ages(tmp_path, monkeypatch):
    import os
    monkeypatch.setattr(mf, "LOCK_TIMEOUT_SECONDS", 0)
    with mf.freeze_dir_lock(tmp_path):
        marker = tmp_path / ".freeze.lock"
        os.utime(marker, (1, 1))
        with pytest.raises(TimeoutError):
            with mf.freeze_dir_lock(tmp_path):
                pytest.fail("second writer unexpectedly acquired an active lock")
        assert marker.exists()
    with mf.freeze_dir_lock(tmp_path):
        assert marker.exists()
