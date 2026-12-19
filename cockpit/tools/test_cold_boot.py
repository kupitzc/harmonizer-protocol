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


# --- Regression tests for the Mira HOLD on cold boot (6e71477) ---


def test_public_target_never_lists_private_or_local_only_dirs(tmp_path: Path) -> None:
    ws = _make_ws(tmp_path)
    pub = ws / "projects" / "ai" / "demo-pub"
    # A registered local-only project nested inside the public checkout.
    (pub / "scratch_local").mkdir()
    manifest = json.loads((ws / "projects.json").read_text(encoding="utf-8"))
    manifest["projects"].append({"id": "pub-scratch", "path": "projects/ai/demo-pub/scratch_local",
                                 "visibility": "local_only", "status": "active"})
    (ws / "projects.json").write_text(json.dumps(manifest), encoding="utf-8")
    pkt = cold_boot.build_cold_boot_packet(ws, repo_arg="demo-pub", include_pickup=False, rel_paths=True)
    assert "scratch_local/" not in pkt["core_dirs"]["project"]
    assert "pkg/" in pkt["core_dirs"]["project"]
    # Workspace listing for a public target hides private and local-only project trees too.
    priv_pkt = cold_boot.discover_core_dirs(ws, ws / "projects" / "ai", projects=manifest["projects"],
                                            visibility="public")
    assert "demo-priv/" not in priv_pkt["project"] and "demo-pub/" in priv_pkt["project"]


def test_cloud_envelope_has_no_workspace_sibling_fallback(tmp_path: Path) -> None:
    import cross_invoke

    ws = _make_ws(tmp_path)
    empty_pub = ws / "projects" / "ai" / "bare-pub"
    empty_pub.mkdir()
    manifest = json.loads((ws / "projects.json").read_text(encoding="utf-8"))
    manifest["projects"].append({"id": "bare-pub", "path": "projects/ai/bare-pub", "visibility": "public",
                                 "status": "active"})
    (ws / "projects.json").write_text(json.dumps(manifest), encoding="utf-8")
    (ws / "secret_client_notes").mkdir()
    lines = cross_invoke._build_cold_boot_context_lines(ws, repo_id="bare-pub", cwd=empty_pub, prompt="audit",
                                                        session_id=None, vis="public")
    text = "\n".join(lines)
    assert "workspace_dirs" not in text
    for name in ("secret_client_notes", "local_private", "demo-priv", "audit_lane", "tools"):
        assert name not in text


def test_rel_paths_never_emit_absolute_external_paths(tmp_path: Path) -> None:
    ws = _make_ws(tmp_path / "ws")
    external = tmp_path / "elsewhere" / "ext-proj"
    (external / "src").mkdir(parents=True)
    manifest = json.loads((ws / "projects.json").read_text(encoding="utf-8"))
    manifest["projects"].append({"id": "ext-proj", "path": str(external), "visibility": "private",
                                 "status": "active"})
    (ws / "projects.json").write_text(json.dumps(manifest), encoding="utf-8")
    for repo in ("ext-proj", "_global"):
        pkt = cold_boot.build_cold_boot_packet(ws, repo_arg=repo, include_pickup=False, rel_paths=True)
        dumped = json.dumps(pkt)
        assert str(external) not in dumped and str(external).replace("\\", "\\\\") not in dumped
        assert str(tmp_path) not in dumped and str(tmp_path).replace("\\", "\\\\") not in dumped
    ext_pkt = cold_boot.build_cold_boot_packet(ws, repo_arg="ext-proj", include_pickup=False, rel_paths=True)
    assert ext_pkt["project"]["path"] == "<external>"
    glob_pkt = cold_boot.build_cold_boot_packet(ws, repo_arg="_global", include_pickup=False, rel_paths=True)
    assert {p["id"]: p["path"] for p in glob_pkt["active_projects"]}["ext-proj"] == "<external>"


def test_boot_injection_failure_is_logged_not_swallowed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import cross_invoke

    ws = _make_ws(tmp_path)

    def _boom(*args, **kwargs):
        raise RuntimeError("cold boot broke")

    monkeypatch.setattr(cold_boot, "build_cold_boot_packet", _boom)
    lines = cross_invoke._build_cold_boot_context_lines(ws, repo_id="demo-priv", cwd=ws, prompt="x",
                                                        session_id=None, vis="private")
    assert lines == []
    err = capsys.readouterr().err
    assert "cold-boot context skipped" in err and "RuntimeError" in err and "cold boot broke" not in err


def test_cold_boot_ships_in_wheel_and_sdist() -> None:
    pyproject = Path(__file__).resolve().parents[2] / "pyproject.toml"
    if not pyproject.is_file():
        pytest.skip("packaging metadata lives in the harmonizer-protocol checkout only")
    import tomllib

    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    targets = data["tool"]["hatch"]["build"]["targets"]
    for name in ("wheel", "sdist"):
        assert "/cockpit/tools/cold_boot.py" in targets[name]["include"], name
        assert "/cockpit/tools/run_status.py" in targets[name]["include"], name


# --- Regression tests for the second Mira HOLD on cold boot ---


def _add_scratch_local(ws: Path) -> dict:
    (ws / "projects" / "ai" / "demo-pub" / "scratch_local").mkdir()
    manifest = json.loads((ws / "projects.json").read_text(encoding="utf-8-sig"))
    manifest["projects"].append({"id": "pub-scratch", "path": "projects/ai/demo-pub/scratch_local",
                                 "visibility": "local_only", "status": "active"})
    return manifest


def test_bom_registry_is_read_and_local_only_dir_stays_hidden(tmp_path: Path) -> None:
    import cross_invoke

    ws = _make_ws(tmp_path)
    manifest = _add_scratch_local(ws)
    (ws / "projects.json").write_bytes(b"\xef\xbb\xbf" + json.dumps(manifest).encode("utf-8"))
    pkt = cold_boot.build_cold_boot_packet(ws, repo_arg="demo-pub", include_pickup=False, rel_paths=True)
    assert pkt["project"]["visibility"] == "public"
    assert "scratch_local/" not in pkt["core_dirs"]["project"] and "pkg/" in pkt["core_dirs"]["project"]
    lines = cross_invoke._build_cold_boot_context_lines(ws, repo_id="demo-pub", cwd=ws / "projects" / "ai" / "demo-pub",
                                                        prompt="audit", session_id=None, vis="public")
    assert "scratch_local" not in "\n".join(lines)


def test_unreadable_registry_fails_closed_with_no_subdirectories(tmp_path: Path) -> None:
    ws = _make_ws(tmp_path)
    _add_scratch_local(ws)
    (ws / "projects.json").write_text("{not json", encoding="utf-8")
    pkt = cold_boot.build_cold_boot_packet(ws, cwd=ws / "projects" / "ai" / "demo-pub", include_pickup=False,
                                           rel_paths=True)
    assert pkt["core_dirs"]["workspace"] == [] and pkt["core_dirs"]["project"] == []
    assert pkt["core_dirs"]["withheld"] == "registry_unreadable"
    assert "scratch_local" not in json.dumps(pkt)


def test_rel_paths_allowlist_drops_free_text_and_keeps_structural_paths(tmp_path: Path) -> None:
    ws = _make_ws(tmp_path / "ws")
    leaks = [
        "-I/home/sample/include",
        "//filesrv/share/secret",
        '"C:\\Program Files\\Tool Dir\\run.exe"',
        "\\\\filesrv\\share\\x",
        str(tmp_path / "outside" / "run.py"),
    ]
    manifest = json.loads((ws / "projects.json").read_text(encoding="utf-8"))
    manifest["projects"][0].update({
        "name": f"Name {leaks[1]}", "category": f"cat {leaks[0]}",
        "test_cmd": " ".join(leaks), "milestone": leaks[2], "next_action": leaks[3],
    })
    manifest["projects"].append({"id": "posix-ext", "path": "/home/sample/posix-ext", "visibility": "private",
                                 "status": "active", "test_cmd": leaks[0]})
    (ws / "projects.json").write_text(json.dumps(manifest), encoding="utf-8")
    agents = ws / "projects" / "ai" / "demo-priv" / "AGENTS.md"
    agents.write_text(f"# Heading {leaks[1]}\n\nSummary {leaks[0]} {leaks[2]}\n", encoding="utf-8")
    needles = ("sample", "filesrv", "Program Files", "Tool Dir", str(tmp_path), "outside")
    for repo in ("demo-priv", "_global", "posix-ext"):
        pkt = cold_boot.build_cold_boot_packet(ws, repo_arg=repo, seat="neon", include_pickup=True, rel_paths=True)
        for blob in (json.dumps(pkt), pkt["terse_block"], pkt["markdown"]):
            for needle in needles:
                assert needle not in blob and needle.replace("\\", "\\\\") not in blob, (repo, needle)
    pkt = cold_boot.build_cold_boot_packet(ws, repo_arg="demo-priv", include_pickup=False, rel_paths=True)
    assert set(pkt["project"]) == {"id", "name", "visibility", "path", "rel_path", "has_project_agents_md"}
    assert pkt["project"]["path"] == "projects/ai/demo-priv"
    assert all(set(c) <= {"level", "scope", "path", "rel_path", "dir_rel", "bytes", "sha256_short", "siblings"}
               for c in pkt["agents_chain"])
    assert pkt["agents_chain"] and all(not Path(c["rel_path"]).is_absolute() for c in pkt["agents_chain"])
    glob = cold_boot.build_cold_boot_packet(ws, repo_arg="_global", include_pickup=False, rel_paths=True)
    assert {p["id"]: p["path"] for p in glob["active_projects"]}["posix-ext"] == "<external>"
    # Without --rel-paths the local CLI still shows the full record.
    full = cold_boot.build_cold_boot_packet(ws, repo_arg="demo-priv", include_pickup=False)
    assert full["project"]["test_cmd"] == " ".join(leaks)


def test_registry_is_read_once_so_a_mid_boot_rename_cannot_split_visibility(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _make_ws(tmp_path)
    manifest = _add_scratch_local(ws)
    (ws / "projects.json").write_text(json.dumps(manifest), encoding="utf-8")
    renamed = json.loads(json.dumps(manifest))
    for p in renamed["projects"]:
        if p["id"] == "pub-scratch":
            p["id"] = "renamed-scratch"
            p["visibility"] = "public"
    reads: list[int] = []
    real_read = Path.read_text

    def _flip(self: Path, *args, **kwargs):
        if self.name == "projects.json":
            reads.append(1)
            if len(reads) > 1:  # Any second read sees the attacker's edit.
                return json.dumps(renamed)
        return real_read(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _flip)
    pkt = cold_boot.build_cold_boot_packet(ws, repo_arg="demo-pub", include_pickup=False, rel_paths=True)
    assert len(reads) == 1
    assert "scratch_local/" not in pkt["core_dirs"]["project"]


def test_call_envelope_reuses_the_callers_registry_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import cross_invoke
    import hzm_paths

    ws = _make_ws(tmp_path)
    manifest = _add_scratch_local(ws)
    (ws / "projects.json").write_text(json.dumps(manifest), encoding="utf-8")
    snapshot = hzm_paths.load_projects_index(ws)
    (ws / "projects.json").write_text("{}", encoding="utf-8")  # Edited after the call's privacy check.
    monkeypatch.setattr(cold_boot, "load_registry_snapshot",
                        lambda root: (_ for _ in ()).throw(AssertionError("must reuse the caller's snapshot")))
    lines = cross_invoke._build_cold_boot_context_lines(ws, repo_id="demo-pub", cwd=ws / "projects" / "ai" / "demo-pub",
                                                        prompt="audit", session_id=None, vis="public",
                                                        projects=snapshot)
    text = "\n".join(lines)
    assert "pkg/" in text and "scratch_local" not in text
