"""Unit & regression tests for canonical privacy_policy.py + K13/K14/K18/K19/K20."""

from __future__ import annotations

import http.server
import json
import shutil
import socketserver
import subprocess
import sys
import threading
import tomllib
from datetime import UTC, datetime
from pathlib import Path

import pytest

TOOLS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TOOLS_DIR.parent.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import alloc_watch
import free_swarm
import privacy_policy
import seat_flag
import where


def test_generic_defaults_and_overlay_merge(tmp_path: Path, monkeypatch) -> None:
    ws = tmp_path / "ws"
    (ws / ".hzm").mkdir(parents=True)
    overlay = ws / ".hzm" / "privacy_overlay.json"
    overlay.write_text(
        json.dumps(
            {
                "hard_banned_segments": ["restricted-vault", "secret-case"],
                "never_bundle_repos": ["voice-profile", "commercial-core"],
                "vault_banned_path_fragments": ["secret-case"],
                "vault_banned_content_regexes": [r"(?i)secret-case-id"],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.delenv("HZM_PRIVACY_OVERLAY", raising=False)

    pol = privacy_policy.load_policy(ws, require_overlay=True)
    assert pol.overlay_paths == (str(overlay),)
    assert len(pol.policy_sha256) == 64
    assert pol.is_forbidden_path(".env")
    assert not pol.is_forbidden_path(".env.example")
    assert pol.is_forbidden_path(".hzm/café.md")
    assert pol.is_forbidden_path("restricted-vault/notes.txt")
    assert pol.is_hard_banned_any_path(r"C:\restricted-vault\anything.bin")
    assert pol.is_never_bundle_repo("voice-profile")
    assert pol.has_banned_content("contains SECRET-CASE-ID inside")
    assert pol.has_banned_content("token sk-ant-1234567890abcdef12345")
    assert not pol.has_banned_content("ordinary scientific text")

    with pytest.raises(privacy_policy.PrivacyPolicyError, match="never-bundle"):
        pol.check_repo_bundle_allowed("voice-profile", "private", allow_private="voice-profile")
    with pytest.raises(privacy_policy.PrivacyPolicyError, match="--allow-private"):
        pol.check_repo_bundle_allowed("research-priv", "private", allow_private=None)
    pol.check_repo_bundle_allowed("research-priv", "private", allow_private="research-priv")


def test_c1_k13_k14_fail_closed_missing_malformed_and_visibility(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("HZM_PRIVACY_OVERLAY", raising=False)
    ws = tmp_path / "ws_no_overlay"
    ws.mkdir()

    # C1: missing required overlay MUST fail closed unless explicitly acknowledged
    with pytest.raises(privacy_policy.PrivacyPolicyError, match="Required privacy overlay"):
        privacy_policy.load_policy(ws, require_overlay=True)
    pol_ack = privacy_policy.load_policy(ws, require_overlay=True, allow_missing_overlay=True)
    assert pol_ack.overlay_paths == ()

    # C1 / K13: malformed JSON overlay MUST fail closed even with allow_missing_overlay=True
    (ws / ".hzm").mkdir()
    ov = ws / ".hzm" / "privacy_overlay.json"
    ov.write_text("{broken json", encoding="utf-8")
    with pytest.raises(privacy_policy.PrivacyPolicyError, match="malformed"):
        privacy_policy.load_policy(ws, require_overlay=True, allow_missing_overlay=True)

    # K13: invalid regex in overlay MUST fail closed
    ov.write_text(json.dumps({"vault_banned_content_regexes": ["[unclosed"]}), encoding="utf-8")
    with pytest.raises(privacy_policy.PrivacyPolicyError, match="Invalid regex"):
        privacy_policy.load_policy(ws)

    # K14: default-deny visibility (only public without confirmation; private requires exact allow_private)
    ov.write_text(json.dumps({"hard_banned_segments": ["ban-dir"]}), encoding="utf-8")
    pol = privacy_policy.load_policy(ws, require_overlay=True)
    pol.check_repo_bundle_allowed("pub-repo", "public")
    for bad_vis in ("commercial", "zone_only", "zone-only", "local_only", "local-only", "unclassified", "unknown", "", None):
        with pytest.raises(privacy_policy.PrivacyPolicyError):
            pol.check_repo_bundle_allowed("any-repo", bad_vis, allow_private="any-repo")


def test_k13_where_respects_workspace_overlay_and_invalidates_shards(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("HZM_PRIVACY_OVERLAY", raising=False)
    ws = tmp_path / "ws_where"
    proj = ws / "demo"
    (proj / "secret_vault").mkdir(parents=True)
    (proj / "ok.py").write_text("x = 1\n", encoding="utf-8")
    (proj / "secret_vault" / "hidden.txt").write_text("SECRET\n", encoding="utf-8")
    (ws / "projects.json").write_text(
        json.dumps({"projects": [{"id": "demo", "path": "demo", "visibility": "public"}]}),
        encoding="utf-8",
    )

    # Initially no overlay -> secret_vault appears in index
    idx1 = where.load_or_build_index(ws)
    files1 = idx1["projects"][0]["files"]
    assert "secret_vault/hidden.txt" in files1

    # Add workspace overlay banning secret_vault -> stale shards MUST auto-invalidate without --refresh!
    (ws / ".hzm").mkdir()
    (ws / ".hzm" / "privacy_overlay.json").write_text(
        json.dumps({"hard_banned_segments": ["secret_vault"]}),
        encoding="utf-8",
    )
    idx2 = where.load_or_build_index(ws)
    files2 = idx2["projects"][0]["files"]
    assert "ok.py" in files2
    assert "secret_vault/hidden.txt" not in files2


def test_k19_wheel_and_sdist_inventories_include_privacy_policy_and_import_isolated(tmp_path: Path) -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    wheel_inc = set(pyproject["tool"]["hatch"]["build"]["targets"]["wheel"]["include"])
    sdist_inc = set(pyproject["tool"]["hatch"]["build"]["targets"]["sdist"]["include"])

    assert "/cockpit/tools/privacy_policy.py" in wheel_inc
    assert "/cockpit/tools/privacy_policy.py" in sdist_inc
    assert "/cockpit/tools/test_privacy_policy.py" in sdist_inc

    # Copy ONLY declared wheel cockpit/tools files into an isolated directory outside repo and import them!
    iso = tmp_path / "isolated_wheel_tools"
    iso.mkdir()
    for rel in wheel_inc:
        if rel.startswith("/cockpit/tools/") and rel.endswith(".py"):
            src = REPO_ROOT / rel.lstrip("/")
            shutil.copy2(src, iso / src.name)
    proc = subprocess.run(
        [sys.executable, "-c", "import privacy_policy, handoff_bundle, where, seat_flag, free_swarm; print('OK')"],
        cwd=str(iso),
        env={"PATH": "", "SYSTEMROOT": r"C:\Windows", "PYTHONPATH": str(iso)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "OK" in proc.stdout


def test_k15_free_swarm_recall_fails_closed_on_unverified_items(monkeypatch) -> None:
    payload = {
        "results": [
            {
                "rel_path": "tools/cache/unverified.md",
                "start_line": 1,
                "end_line": 2,
                "sensitivity": "vault_ok",
                "snippet": "SHOULD_NOT_PASS_WITHOUT_APPROVAL",
            },
            {
                "rel_path": "projects/public/README.md",
                "start_line": 1,
                "end_line": 3,
                "sensitivity": "vault_ok",
                "content_verified": True,
                "approval_source": "approved_public_inventory",
                "content_sha256": "a" * 64,
                "snippet": "APPROVED_PUBLIC_CONTENT",
            },
        ],
        "stats": {"latency_ms": 2.0},
    }

    class _H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def do_GET(self):
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv = socketserver.TCPServer(("127.0.0.1", 0), _H)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        text, _ = free_swarm._fetch_goldwave_recall(
            "test", vault_only=True, base_url=f"http://127.0.0.1:{port}"
        )
        assert "APPROVED_PUBLIC_CONTENT" in text
        assert "SHOULD_NOT_PASS_WITHOUT_APPROVAL" not in text
    finally:
        srv.shutdown()
        srv.server_close()


def test_k18_k20_seat_flag_recall_sha_malformed_and_typed_pro_conserve(tmp_path: Path, monkeypatch) -> None:
    # K20: shared typed alloc helper triggers PRO_CONSERVE cleanly
    hint = alloc_watch.build_pro_conserve_hint(
        {
            "anthropic": {"est_remaining_pct": 6.5, "status": "CRITICAL"},
            "openai": {"est_remaining_pct": 72.5, "status": "OK"},
            "local_oss": {"est_remaining_pct": 10.0, "unlimited": True, "status": "UNLIMITED"},
        }
    )
    assert hint is not None
    assert hint["mode"] == "PRO_CONSERVE"
    assert hint["low_seats"] == ["anthropic:6.5%"]

    # K18: malformed JSON list response from recall daemon must not crash and must return error string
    state = {"resp": ["not", "an", "object"]}

    class _H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def do_GET(self):
            raw = json.dumps(state["resp"]).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv = socketserver.TCPServer(("127.0.0.1", 0), _H)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    monkeypatch.setenv("HZM_GOLDWAVE_URL", f"http://127.0.0.1:{port}")
    try:
        ptrs, err = seat_flag._pickup_recall_pointers("demo", vault_only=True)
        assert ptrs is None
        assert err and "malformed" in err

        # Valid verified response returns pointers and changes packet_sha256 cleanly
        state["resp"] = {
            "results": [
                {
                    "rel_path": "cockpit/tools/demo.py",
                    "start_line": 10,
                    "end_line": 20,
                    "score": 9.5,
                    "sensitivity": "vault_ok",
                    "content_verified": True,
                }
            ]
        }
        ptrs2, err2 = seat_flag._pickup_recall_pointers("demo", vault_only=True)
        assert err2 is None
        assert ptrs2 == [{"path": "cockpit/tools/demo.py", "lines": "10-20", "score": 9.5}]

        # Verify packet_sha256 includes recall_pointers (core matches returned packet!)
        ws = tmp_path / "ws_sf"
        repo = ws / "demo"
        repo.mkdir(parents=True)
        (ws / "projects.json").write_text(
            json.dumps({"projects": [{"id": "demo", "path": "demo", "visibility": "public"}]}),
            encoding="utf-8",
        )
        alloc_p = alloc_watch.alloc_state_path(ws)
        alloc_p.parent.mkdir(parents=True, exist_ok=True)
        alloc_p.write_text(
            json.dumps(
                {
                    "schema_version": "harmonizer.alloc_watch.v1",
                    "platforms": {
                        "anthropic": {"anchor_pct": 8.0, "anchor_utc": "2026-12-16T00:00:00Z", "runs_since_anchor": 0}
                    },
                }
            ),
            encoding="utf-8",
        )
        pkt1 = seat_flag._build_pickup_packet(
            root=ws,
            seat="neon",
            repo_id="demo",
            repo=repo,
            vis="public",
            state=ws / "audit_lane" / "seat_flags" / "demo",
            placement="zone_private",
            live="abc1234",
            branch="main",
            relation="current",
            commits=[],
            commit_limit=5,
            delta_sha=None,
            delta_state="missing",
            delta_text=None,
            mine=None,
            flags={},
            warnings=[],
            all_freezes=[],
            freezes=[],
            filter_coords=[],
            relevance={},
            brief=True,
            now=datetime(2026, 12, 16, 18, 0, tzinfo=UTC),
            with_recall=True,
            recall_task="demo",
        )
        assert pkt1["routing_hint"]["mode"] == "PRO_CONSERVE"
        assert pkt1["recall_pointers"][0]["path"] == "cockpit/tools/demo.py"
        core_check = {k: v for k, v in pkt1.items() if k not in {"generated_utc", "packet_sha256"}}
        assert pkt1["packet_sha256"] == seat_flag.canonical_packet_sha256(core_check)

        # Changing recall under stable HEAD MUST change packet_sha256 so conditional reuse does not serve stale recall!
        state["resp"]["results"][0]["start_line"] = 99
        pkt2 = seat_flag._build_pickup_packet(
            root=ws,
            seat="neon",
            repo_id="demo",
            repo=repo,
            vis="public",
            state=ws / "audit_lane" / "seat_flags" / "demo",
            placement="zone_private",
            live="abc1234",
            branch="main",
            relation="current",
            commits=[],
            commit_limit=5,
            delta_sha=None,
            delta_state="missing",
            delta_text=None,
            mine=None,
            flags={},
            warnings=[],
            all_freezes=[],
            freezes=[],
            filter_coords=[],
            relevance={},
            brief=True,
            now=datetime(2026, 12, 16, 18, 0, tzinfo=UTC),
            with_recall=True,
            recall_task="demo",
        )
        assert pkt2["packet_sha256"] != pkt1["packet_sha256"]
        assert not seat_flag._can_reuse_packet(pkt2, pkt1["packet_sha256"])
    finally:
        srv.shutdown()
        srv.server_close()
