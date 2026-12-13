"""Unit tests for tools/hzm_paths.py canonical pathing and privacy boundaries."""
from __future__ import annotations

import json
from pathlib import Path

import hzm_paths
import pytest


def _make_workspace(tmp_path: Path) -> Path:
    (tmp_path / "priv_repo").mkdir()
    (tmp_path / "pub_repo").mkdir()
    (tmp_path / "local_docs").mkdir()
    (tmp_path / "audit_lane").mkdir()
    manifest = {
        "projects": [
            {"id": "priv-repo", "path": "priv_repo", "visibility": "private"},
            {"id": "pub-repo", "path": "pub_repo", "visibility": "public"},
            {"id": "local-docs", "path": "local_docs", "visibility": "local_only"},
        ]
    }
    (tmp_path / "projects.json").write_text(json.dumps(manifest), encoding="utf-8")
    return tmp_path


def test_channel_name_helpers_and_validation() -> None:
    assert hzm_paths.dm_channel("Neon", "mira") == "dm--mira--neon"
    assert hzm_paths.dm_channel("mira", "neon") == "dm--mira--neon"
    assert hzm_paths.inbox_channel("Claude") == "inbox--claude"
    assert hzm_paths.room_channel("R36-Audit") == "room--r36-audit"
    assert hzm_paths.swarm_channel("Wave_1") == "swarm--wave_1"

    for bad in ("../escape", "con", "NUL", "bad space", "a/b"):
        with pytest.raises(ValueError):
            hzm_paths.clean_channel(bad)
    for bad_seat in ("", "PRN", "seat/slash", "seat..dot"):
        with pytest.raises(ValueError):
            hzm_paths.clean_seat(bad_seat)


def test_workspace_visibility_spelling_and_nested_paths(tmp_path: Path) -> None:
    private = tmp_path / "offline"
    nested = private / "notes"
    nested.mkdir(parents=True)
    registry = {"projects": [{"id": "offline", "path": "offline", "visibility": "local-only"}]}
    (tmp_path / "projects.json").write_text(json.dumps(registry), encoding="utf-8")
    assert hzm_paths.resolve_repo(tmp_path, "offline")[2] == "local_only"
    assert hzm_paths.resolve_repo(tmp_path, str(nested))[2] == "local_only"


def test_visibility_firewall_places_channels_and_swarms_safely(tmp_path: Path) -> None:
    root = _make_workspace(tmp_path)

    pid, ppath, pvis = hzm_paths.resolve_repo(root, "priv-repo")
    ch_priv, pl_priv = hzm_paths.channels_root(root, pid, ppath, pvis)
    assert pl_priv == "in_repo"
    assert ch_priv == ppath / ".hzm" / "channels"

    pub_id, pub_path, pub_vis = hzm_paths.resolve_repo(root, "pub-repo")
    ch_pub, pl_pub = hzm_paths.channels_root(root, pub_id, pub_path, pub_vis)
    assert pl_pub == "zone_private"
    assert not ch_pub.is_relative_to(pub_path)
    assert ch_pub == root / "audit_lane" / "seat_flags" / "pub-repo" / "channels"

    sw_pub, _ = hzm_paths.swarm_root(root, pub_id, pub_path, pub_vis)
    assert sw_pub == root / "audit_lane" / "seat_flags" / "pub-repo" / "swarm"

    gid, gpath, gvis = hzm_paths.resolve_repo(root, "_global")
    ch_g, pl_g = hzm_paths.channels_root(root, gid, gpath, gvis)
    assert pl_g == "zone_global"
    assert ch_g == root / "audit_lane" / "global_channels"


def test_win_to_wsl_path_conversion() -> None:
    assert hzm_paths.win_to_wsl_path(r"C:\workspace\projects\demo") == "/mnt/c/workspace/projects/demo"
    assert hzm_paths.win_to_wsl_path("D:/work/repo") == "/mnt/d/work/repo"
    assert hzm_paths.win_to_wsl_path("/home/alice/repo") == "/home/alice/repo"


def test_forbidden_text_guard() -> None:
    hzm_paths.check_safe_text(["Clean repo-relative tools/seat_bus.py note"])
    with pytest.raises(ValueError, match="personal user path"):
        hzm_paths.check_safe_text([r"See C:\Users\alice\secret.txt"])
    with pytest.raises(ValueError, match="POSIX home path"):
        hzm_paths.check_safe_text(["See /home/alice/secret.txt"])
    with pytest.raises(ValueError, match="secret token"):
        hzm_paths.check_safe_text(["token " + "sk-" + "1234567890" + "abcdefghijklmnop"])
    with pytest.raises(ValueError, match="local_private"):
        hzm_paths.check_safe_text(["check local_private/notes.md"])


def test_atomic_lock_and_exclusive_write(tmp_path: Path) -> None:
    p = tmp_path / "immutable.json"
    hzm_paths.create_exclusive_json(p, {"ok": True})
    with pytest.raises(FileExistsError):
        hzm_paths.create_exclusive_json(p, {"ok": False})

    lock = tmp_path / "test.lock"
    with hzm_paths.file_lock(lock):
        assert lock.is_file()
        with pytest.raises(TimeoutError), hzm_paths.file_lock(lock, timeout_sec=0.06, stale_sec=0):
            pytest.fail("A live owner lost its lock")
    assert not lock.exists()
