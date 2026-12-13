from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import worktree_pool as wp


def _init_repo(tmp_path: Path, name: str = "demo") -> Path:
    repo = tmp_path / name
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Tester"], check=True, capture_output=True)
    (repo / "README.md").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
    return repo


def test_occupied_pool_location_is_preserved(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    occupied = tmp_path / "demo__slot-01"
    occupied.mkdir()
    note = occupied / "field-notes.txt"
    note.write_text("belongs to another project", encoding="utf-8")
    with pytest.raises(FileExistsError):
        wp.warm_pool(repo, count=1, same_depth=True)
    assert note.read_text(encoding="utf-8") == "belongs to another project"


def test_warm_acquire_reuse_and_clean_release(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    warm = wp.warm_pool(repo, count=2)
    assert warm["total_slots"] == 2
    assert warm["created"] == ["slot-01", "slot-02"]

    a1 = wp.acquire_slot(repo, seat="neon", task="test-a")
    assert a1["reused"] is True
    assert a1["slot_id"] == "slot-01"
    wt1 = Path(a1["path"])
    assert (wt1 / "README.md").read_text(encoding="utf-8") == "v1\n"

    # Dirty the sandbox with both tracked edits and untracked junk
    (wt1 / "README.md").write_text("dirty\n", encoding="utf-8")
    (wt1 / "scratch.tmp").write_text("junk\n", encoding="utf-8")

    # Second seat gets slot-02 without colliding
    a2 = wp.acquire_slot(repo, seat="claude", task="test-b")
    assert a2["reused"] is True
    assert a2["slot_id"] == "slot-02"
    assert a2["path"] != a1["path"]

    # Another seat cannot release neon's slot without --force
    with pytest.raises(PermissionError):
        wp.release_slot(repo, "slot-01", seat="claude")

    # Release resets and cleans slot-01 back to warm idle
    rel = wp.release_slot(repo, "slot-01", seat="neon")
    assert rel["cleaned"] is True
    assert (wt1 / "README.md").read_text(encoding="utf-8") == "v1\n"
    assert not (wt1 / "scratch.tmp").exists()

    # Re-acquiring picks up clean warm slot-01 immediately
    a3 = wp.acquire_slot(repo, seat="mira", task="test-c")
    assert a3["slot_id"] == "slot-01"
    assert a3["reused"] is True

    # Prune skips busy slots cleanly
    st = wp.pool_status(repo)
    assert st["busy"] == 2 and st["idle"] == 0
    pr = wp.prune_pool(repo, force=False)
    assert pr["removed"] == []
    assert set(pr["skipped_busy"]) == {"slot-01", "slot-02"}

    # Force prune cleans everything up
    pr_all = wp.prune_pool(repo, force=True)
    assert set(pr_all["removed"]) == {"slot-01", "slot-02"}
    assert wp.pool_status(repo)["total"] == 0


def test_max_slots_exhaustion_and_same_depth_sibling_parity(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path, name="repo_a")
    sibling = tmp_path / "sibling_data.txt"
    sibling.write_text("shared\n", encoding="utf-8")

    a1 = wp.acquire_slot(repo, seat="neon", max_slots=1, same_depth=True)
    assert a1["reused"] is False
    wt1 = Path(a1["path"])
    assert wt1.parent == repo.parent
    assert (wt1.parent / "sibling_data.txt").read_text(encoding="utf-8") == "shared\n"

    with pytest.raises(RuntimeError, match="Pool exhausted"):
        wp.acquire_slot(repo, seat="claude", max_slots=1, same_depth=True)

    wp.release_slot(repo, a1["slot_id"], seat="neon", same_depth=True)
    pr = wp.prune_pool(repo, same_depth=True)
    assert pr["removed"] == [a1["slot_id"]]


def test_cli_json_boundary_output(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = _init_repo(tmp_path)
    rc = wp.main(["warm", "--repo", str(repo), "--count", "1", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["schema_version"] == wp.SCHEMA_VERSION
    assert out["total_slots"] == 1

    rc = wp.main(["prune", "--repo", str(repo), "--json"])
    assert rc == 0
    pr = json.loads(capsys.readouterr().out)
    assert pr["removed"] == ["slot-01"]
