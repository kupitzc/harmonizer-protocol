"""Unit tests for cold_boot.py hierarchical cold-boot packet builder."""
from __future__ import annotations

import json
import os
from pathlib import Path

import cold_boot
import pytest


def _make_ws(tmp_path: Path) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "AGENTS.md").write_text(
        "# Rules for every seat\n\nRoot invariants always hold.\n", encoding="utf-8"
    )
    (tmp_path / "START_HERE.md").write_text("# Start here\n\nWorkspace map.\n", encoding="utf-8")
    (tmp_path / "tools").mkdir()
    (tmp_path / "audit_lane").mkdir()
    (tmp_path / "local_private").mkdir()
    (tmp_path / "local_private" / "AGENTS.md").write_text("# Secret\n", encoding="utf-8")

    # Private project with intermediate + project + subdir AGENTS.md
    proj_ai = tmp_path / "projects" / "ai"
    proj_ai.mkdir(parents=True)
    (proj_ai / "AGENTS.md").write_text(
        "# AI Division Rules\n\nShared AI repo conventions.\n", encoding="utf-8"
    )
    priv = proj_ai / "demo-priv"
    (priv / "src").mkdir(parents=True)
    (priv / "tests").mkdir(parents=True)
    (priv / "AGENTS.md").write_text(
        "# Demo Private Repo\n\nRun pytest before pushing.\n", encoding="utf-8"
    )
    (priv / "src" / "AGENTS.md").write_text(
        "# Core Engine Subdir\n\nPure deterministic kernels only.\n", encoding="utf-8"
    )
    (priv / "README.md").write_text("# Demo\n", encoding="utf-8")

    # Public repo intentionally without AGENTS.md
    pub = tmp_path / "projects" / "ai" / "demo-pub"
    (pub / "pkg").mkdir(parents=True)
    (pub / "README.md").write_text("# Public\n", encoding="utf-8")

    manifest = {
        "projects": [
            {
                "id": "demo-priv",
                "name": "Demo Private",
                "category": "ai",
                "path": "projects/ai/demo-priv",
                "visibility": "private",
                "status": "active",
                "test_cmd": "pytest -q",
                "milestone": "v1 working",
                "next_action": "Ship cold boot",
            },
            {
                "id": "demo-pub",
                "name": "Demo Public",
                "category": "ai",
                "path": "projects/ai/demo-pub",
                "visibility": "public",
                "status": "active",
                "test_cmd": "pytest -q",
                "milestone": "public release",
                "next_action": "Keep clean",
            },
            {
                "id": "local-secret",
                "name": "Local Secret",
                "category": "personal",
                "path": "local_private",
                "visibility": "local-only",
                "status": "active",
            },
        ]
    }
    (tmp_path / "projects.json").write_text(json.dumps(manifest), encoding="utf-8")
    return tmp_path


def test_hierarchical_agents_chain_top_down(tmp_path: Path) -> None:
    ws = _make_ws(tmp_path)
    sub = ws / "projects" / "ai" / "demo-priv" / "src"
    pkt = cold_boot.build_cold_boot_packet(ws, cwd=sub, seat="neon", include_pickup=False)

    assert pkt["project"]["id"] == "demo-priv"
    rels = [c["rel_path"] for c in pkt["agents_chain"]]
    assert rels == [
        "AGENTS.md",
        "projects/ai/AGENTS.md",
        "projects/ai/demo-priv/AGENTS.md",
        "projects/ai/demo-priv/src/AGENTS.md",
    ]
    assert pkt["agents_chain"][0]["scope"] == "root"
    assert pkt["agents_chain"][-1]["scope"] == "project"
    assert "local_private/" not in pkt["core_dirs"]["workspace"]
    assert "src/" in pkt["core_dirs"]["project"]
    assert "tests/" in pkt["core_dirs"]["project"]
    assert "README.md" in pkt["core_dirs"]["project_entry_files"]
    assert "[HZM COLD BOOT :: demo-priv (private)]" in pkt["terse_block"]
    assert "AGENTS HIERARCHY" in pkt["terse_block"]
    assert "Ship cold boot" in pkt["terse_block"]


def test_public_repo_without_project_agents_md(tmp_path: Path) -> None:
    ws = _make_ws(tmp_path)
    # Remove intermediate AGENTS.md to test pure root-only chain on a public repo
    (ws / "projects" / "ai" / "AGENTS.md").unlink()
    pkt = cold_boot.build_cold_boot_packet(
        ws, repo_arg="demo-pub", seat="mira", include_pickup=False, rel_paths=True
    )
    assert pkt["project"]["id"] == "demo-pub"
    assert pkt["project"]["has_project_agents_md"] is False
    assert [c["path"] for c in pkt["agents_chain"]] == ["AGENTS.md"]
    assert "public repo intentionally has no project AGENTS.md" in pkt["terse_block"]
    assert pkt["workspace_root"] == "."
    assert str(ws) not in pkt["terse_block"]


def test_global_workspace_boot_excludes_local_only(tmp_path: Path) -> None:
    ws = _make_ws(tmp_path / "ws")
    outside = tmp_path / "outside_system"
    (outside / "secret_host_dir").mkdir(parents=True)
    pkt = cold_boot.build_cold_boot_packet(ws, repo_arg="_global", cwd=outside, seat="claude", include_pickup=False)
    assert pkt["project"]["id"] == "_global"
    assert pkt["project"]["path"] == str(ws.resolve())
    assert pkt["core_dirs"]["project"] == []
    assert "secret_host_dir" not in pkt["terse_block"]
    ids = [p["id"] for p in pkt["active_projects"]]
    assert "demo-priv" in ids
    assert "demo-pub" in ids
    assert "local-secret" not in ids
    assert "local_private" not in pkt["terse_block"]


def test_blocks_forbidden_overlay_paths_and_symlinks(tmp_path: Path) -> None:
    ws = _make_ws(tmp_path)
    (ws / ".hzm").mkdir()
    (ws / ".hzm" / "privacy_overlay.json").write_text(
        json.dumps({"hard_banned_segments": ["forbidden_zone"]}), encoding="utf-8"
    )
    fz = ws / "forbidden_zone"
    fz.mkdir()
    (fz / "AGENTS.md").write_text("# Never read\n", encoding="utf-8")

    pkt = cold_boot.build_cold_boot_packet(ws, cwd=fz, include_pickup=False)
    assert "forbidden_zone/" not in pkt["core_dirs"]["workspace"]
    assert all("forbidden_zone" not in c["rel_path"] for c in pkt["agents_chain"])

    # Also ensure symlinked AGENTS.md is ignored
    link_dir = ws / "projects" / "ai" / "demo-pub" / "sub"
    link_dir.mkdir(parents=True)
    link_target = ws / "local_private" / "AGENTS.md"
    try:
        os.symlink(link_target, link_dir / "AGENTS.md")
    except OSError:
        pytest.skip("Symlink creation requires elevated privileges on this host")
    chain = cold_boot.discover_agents_hierarchy(ws, link_dir)
    assert all("sub/AGENTS.md" not in c["rel_path"] for c in chain)
