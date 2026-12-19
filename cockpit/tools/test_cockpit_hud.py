"""Unit tests for cockpit/tools/cockpit_hud.py (zero network, isolated tmp_path)."""

from __future__ import annotations

import http.server
import json
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import alloc_watch
import cockpit_hud
import free_swarm
import hzm_paths
import matrix_freeze


def _make_isolated_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path, Path]:
    root = tmp_path / "ws"
    root.mkdir()
    (root / "audit_lane").mkdir()
    vault = tmp_path / "auth_vault"
    vault.mkdir()
    state = tmp_path / "swarm_state"
    state.mkdir()

    # Clear real provider env keys so free_swarm only sees our isolated vault
    for spec in free_swarm.VENDOR_CATALOG.values():
        if spec.api_key_env:
            monkeypatch.delenv(spec.api_key_env, raising=False)
        if spec.account_id_env:
            monkeypatch.delenv(spec.account_id_env, raising=False)

    monkeypatch.setenv("HZM_ROOT", str(root))
    monkeypatch.setenv("HZM_AUTH_DIR", str(vault))
    monkeypatch.setenv("HZM_FREE_SWARM_STATE_DIR", str(state))

    # Fake workspace project with a seat flag and an open campaign item
    proj = root / "demo_proj"
    proj.mkdir()
    (root / "projects.json").write_text(
        json.dumps({"projects": [{"id": "demo-proj", "path": "demo_proj", "visibility": "private"}]}),
        encoding="utf-8",
    )
    seats_dir = proj / ".hzm" / "seats"
    seats_dir.mkdir(parents=True)
    (seats_dir / "neon.json").write_text(
        json.dumps(
            {
                "seat": "neon",
                "repo_id": "demo-proj",
                "phase": "active",
                "mode": "beast",
                "role": "builder",
                "task": "Verify live HUD telemetry",
                "updated_utc": hzm_paths.utc_now_str(),
            }
        ),
        encoding="utf-8",
    )
    camp_dir = proj / ".hzm" / "campaign"
    camp_dir.mkdir(parents=True)
    (camp_dir / "item-1.json").write_text(
        json.dumps(
            {
                "id": "C-001",
                "title": "Build RGB cockpit HUD",
                "status": "in_progress",
                "owner": "neon",
                "updated_utc": hzm_paths.utc_now_str(),
            }
        ),
        encoding="utf-8",
    )

    # Active matrix freeze (canonical harmonizer.matrix_freeze.v1 schema)
    leases = root / "audit_lane" / "matrix_freezes" / "leases"
    leases.mkdir(parents=True)
    (leases / "mira__file-demo-proj-spec-md__abc123.json").write_text(
        json.dumps(
            {
                "schema_version": matrix_freeze.SCHEMA_VERSION,
                "lease_id": "mira__file-demo-proj-spec-md__abc123",
                "seat": "mira",
                "scopes": ["FILE:demo-proj/spec.md"],
                "resolved_files": ["demo-proj/spec.md"],
                "created_utc": "2020-01-01T00:00:00Z",
                "expires_utc": "2099-01-01T00:00:00Z",
                "note": "spec review",
            }
        ),
        encoding="utf-8",
    )

    # Plant a dummy secret in the isolated vault to verify ZERO leakage into /api/state
    (vault / "free_compute.json").write_text(
        json.dumps({"vendors": {"groq": {"api_key": "gsk_SUPER_SECRET_NEVER_EXPOSE_999"}}}),
        encoding="utf-8",
    )

    # Plant one 24h usage entry for groq
    (state / "usage.jsonl").write_text(
        json.dumps(
            {
                "utc": hzm_paths.utc_now_str(),
                "vendor": "groq",
                "outcome": "ok",
                "usage": {"total_tokens": 1234},
            }
        )
        + "\n",
        encoding="utf-8",
    )

    # Mock nvidia-smi and ollama probes so tests are 100% deterministic & offline
    monkeypatch.setattr(
        cockpit_hud,
        "_probe_nvidia_gpu",
        lambda: {
            "available": True,
            "name": "NVIDIA GeForce RTX 3090",
            "vram_used_mib": 4096,
            "vram_total_mib": 24576,
            "vram_free_pct": 83.3,
            "vram_used_pct": 16.7,
            "util_pct": 12,
            "temp_c": 44,
        },
    )
    monkeypatch.setattr(free_swarm, "_ollama_installed_models", lambda base_url: ["qwen2.5-coder:14b"])

    return root, vault, state


def test_gemini_app_distinct_from_agy() -> None:
    assert alloc_watch.normalize_platform("agy") == "google"
    assert alloc_watch.normalize_platform("neon") == "google"
    assert alloc_watch.normalize_platform("gemini-app") == "gemini_app"
    assert alloc_watch.normalize_platform("gemini_live") == "gemini_app"
    assert alloc_watch.normalize_platform("gemini-live") == "gemini_app"


def test_collect_telemetry_shape_colors_and_zero_secret_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _, _ = _make_isolated_env(tmp_path, monkeypatch)
    data = cockpit_hud.collect_telemetry(root)

    # All 5 frontier cards in order with exact signature colors
    frontier = {c["platform"]: c for c in data["frontier"]}
    assert list(frontier.keys()) == ["google", "gemini_app", "openai", "anthropic", "local_oss"]
    assert frontier["google"]["color"] == "#14f1d9"
    assert frontier["gemini_app"]["color"] == "#38bdf8"
    assert frontier["openai"]["color"] == "#c084fc"
    assert frontier["anthropic"]["color"] == "#d9533c"
    assert frontier["local_oss"]["color"] == "#22c55e"
    assert frontier["local_oss"]["est_remaining_pct"] == 83.3
    assert frontier["google"]["active_seats"] == 1

    # Free-compute drawer covers all 11 vendors, groq armed + 24h usage counted
    fs = data["free_swarm"]
    assert fs["total_count"] == len(free_swarm.VENDOR_CATALOG)
    assert fs["armed_count"] >= 2  # groq + mocked ollama
    assert fs["calls_24h"] == 1
    assert fs["tokens_24h"] == 1234
    by_vendor = {v["vendor"]: v for v in fs["vendors"]}
    assert by_vendor["groq"]["ready"] is True
    assert by_vendor["groq"]["calls_24h"] == 1
    assert by_vendor["ollama"]["ready"] is True

    # Active seats, freezes, campaigns
    assert data["beast_active"] is True
    assert data["active_seat_count"] == 1
    assert len(data["freezes"]) == 1
    assert data["freezes"][0]["scopes"] == ["FILE:demo-proj/spec.md"]
    assert data["freezes"][0]["scope"] == "FILE:demo-proj/spec.md"
    assert len(data["campaigns"]["board_items"]) == 1

    # Strict secret non-leakage check
    serialized = json.dumps(data)
    assert "gsk_SUPER_SECRET_NEVER_EXPOSE_999" not in serialized


def test_loopback_guard_refuses_non_loopback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root, _, _ = _make_isolated_env(tmp_path, monkeypatch)
    rc = cockpit_hud.main(["--root", str(root), "--host", "0.0.0.0", "--no-browser"])
    assert rc == 2
    assert "refusing non-loopback host" in capsys.readouterr().err


def test_once_cli_outputs_valid_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root, _, _ = _make_isolated_env(tmp_path, monkeypatch)
    rc = cockpit_hud.main(["--root", str(root), "--once"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["workspace_name"] == "ws"
    assert len(payload["frontier"]) == 5


def test_http_endpoints_and_csrf_protected_anchor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _, _ = _make_isolated_env(tmp_path, monkeypatch)
    csrf = "test-csrf-token-12345"
    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0),
        cockpit_hud.make_handler(root, csrf, cockpit_hud._CacheBox()),
    )
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"

        # GET / returns HUD HTML with embedded CSRF token and RGB title
        with urllib.request.urlopen(f"{base}/", timeout=5) as resp:
            assert resp.status == 200
            html = resp.read().decode("utf-8")
            assert "LIVE ALLOC HUD" in html
            assert csrf in html

        # GET /api/state returns live telemetry JSON without secrets
        with urllib.request.urlopen(f"{base}/api/state", timeout=5) as resp:
            assert resp.status == 200
            raw = resp.read().decode("utf-8")
            assert "gsk_SUPER_SECRET_NEVER_EXPOSE_999" not in raw
            st = json.loads(raw)
            assert len(st["frontier"]) == 5

        # POST /api/anchor without CSRF token fails closed with 403
        bad_req = urllib.request.Request(
            f"{base}/api/anchor",
            data=json.dumps({"platform": "gemini_app", "remaining_pct": 72}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(bad_req, timeout=5)
        assert exc_info.value.code == 403

        # POST /api/anchor WITH valid CSRF token anchors gemini_app + burn note into alloc_watch + LIVE_ALLOC.md
        good_req = urllib.request.Request(
            f"{base}/api/anchor",
            data=json.dumps(
                {
                    "platform": "gemini_app",
                    "remaining_pct": 72,
                    "reset_in_hours": 5,
                    "note": "burn up to 30% on demo",
                }
            ).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-HZM-Token": csrf},
            method="POST",
        )
        with urllib.request.urlopen(good_req, timeout=5) as resp:
            assert resp.status == 200
            anchored = json.loads(resp.read().decode("utf-8"))
            assert anchored["platform"]["platform"] == "gemini_app"
            assert anchored["platform"]["anchor_pct"] == 72.0
            assert anchored["platform"]["est_remaining_pct"] == 72.0
            assert (root / "audit_lane" / "LIVE_ALLOC.md").is_file()

        # GET /api/alloc.md returns the live self-monitoring markdown file
        with urllib.request.urlopen(f"{base}/api/alloc.md", timeout=5) as resp:
            assert resp.status == 200
            md_txt = resp.read().decode("utf-8")
            assert "Live Calibrated Allocations" in md_txt
            assert "72.0%" in md_txt
            assert "burn up to 30% on demo" in md_txt

        # Subsequent GET /api/state reflects the new anchor on gemini_app (not google!)
        with urllib.request.urlopen(f"{base}/api/state", timeout=5) as resp:
            st2 = json.loads(resp.read().decode("utf-8"))
            by_plat = {c["platform"]: c for c in st2["frontier"]}
            assert by_plat["gemini_app"]["est_remaining_pct"] == 72.0
            assert by_plat["gemini_app"]["anchored"] is True
            assert by_plat["google"]["anchored"] is False
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_header_ratelimit_overrides_estimate_and_ui_keeps_both_calibrate_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _, state = _make_isolated_env(tmp_path, monkeypatch)
    # Append a newer usage entry containing vendor-reported ratelimit headers
    with (state / "usage.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "utc": hzm_paths.utc_now_str(),
                    "vendor": "groq",
                    "outcome": "ok",
                    "usage": {"total_tokens": 200},
                    "ratelimit": {"remaining_requests": 840, "limit_requests": 1000},
                }
            )
            + "\n"
        )
    data = cockpit_hud.collect_telemetry(root)
    by_vendor = {v["vendor"]: v for v in data["free_swarm"]["vendors"]}
    assert by_vendor["groq"]["quota_source"] == "header"
    assert by_vendor["groq"]["est_remaining_pct"] == 84.0
    assert by_vendor["groq"]["ratelimit"]["remaining_requests"] == 840

    # Verify HUD HTML keeps BOTH 1-tap quickCal pills AND openCal full modal + left CPU/GPU rail
    assert "quickCal(" in cockpit_hud.HUD_HTML
    assert "openCal(" in cockpit_hud.HUD_HTML
    assert 'id="sysRail"' in cockpit_hud.HUD_HTML
    assert 'id="cpuSpark"' in cockpit_hud.HUD_HTML
    assert 'id="gpuSpark"' in cockpit_hud.HUD_HTML

    # Verify live system CPU/GPU history payload populates cleanly
    sys_block = data["system"]
    assert "cpu" in sys_block
    assert sys_block["cpu"]["cores"] >= 1
    assert isinstance(sys_block["history"], list) and len(sys_block["history"]) >= 1
    assert sys_block["history"][-1]["gpu_pct"] == 12


def test_stop_when_not_running_and_detach_loopback_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root, _, _ = _make_isolated_env(tmp_path, monkeypatch)
    assert cockpit_hud.main(["--root", str(root), "--stop"]) == 0
    assert "no PID file" in capsys.readouterr().out
    assert cockpit_hud.main(["--root", str(root), "--detach", "--host", "0.0.0.0"]) == 2
    assert "refusing non-loopback" in capsys.readouterr().err


def test_community_compute_node_appears_in_hud_without_leaking_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, vault, _ = _make_isolated_env(tmp_path, monkeypatch)
    store = json.loads((vault / "free_compute.json").read_text(encoding="utf-8"))
    store["nodes"] = {
        "donor-gpu": {
            "base_url": "https://gpu.example.org/v1",
            "model": "Qwen/Qwen2.5-Coder-32B-Instruct",
            "label": "Community H100",
            "api_key": "donor_top_secret_key_777",
        }
    }
    (vault / "free_compute.json").write_text(json.dumps(store), encoding="utf-8")

    data = cockpit_hud.collect_telemetry(root)
    by_vendor = {v["vendor"]: v for v in data["free_swarm"]["vendors"]}
    assert "donor-gpu" in by_vendor
    assert by_vendor["donor-gpu"]["ready"] is True
    assert by_vendor["donor-gpu"]["is_community_node"] is True
    assert "donor_top_secret_key_777" not in json.dumps(data)


def test_detach_refuses_unrelated_listener_and_never_ready_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root, _, _ = _make_isolated_env(tmp_path, monkeypatch)

    # 1. Start a non-HUD HTTP server occupying a loopback port
    class _OtherHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            raw = b'{"app": "some_other_service"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, format: str, *args: object) -> None:
            return

    other_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _OtherHandler)
    busy_port = int(other_srv.server_address[1])
    t = threading.Thread(target=other_srv.serve_forever, daemon=True)
    t.start()
    try:
        rc = cockpit_hud._spawn_detached(root, "127.0.0.1", busy_port, open_browser=False, wait_timeout=0.5)
        assert rc == 1
        assert "non-HUD listener" in capsys.readouterr().err
    finally:
        other_srv.shutdown()
        other_srv.server_close()
        t.join(timeout=2)

    # 2. Never-ready child times out, gets terminated, and exits non-zero (never claims success)
    terminated = {"called": False}

    class _HungChild:
        pid = 999999

        def poll(self) -> int | None:
            return 0 if terminated["called"] else None

        def terminate(self) -> None:
            terminated["called"] = True

        def wait(self, timeout: float = 1.0) -> int:
            return 0

        def kill(self) -> None:
            terminated["called"] = True

    monkeypatch.setattr(cockpit_hud, "_probe_hud_health", lambda host, port, timeout=0.6: None)
    monkeypatch.setattr(cockpit_hud, "_is_port_live", lambda host, port, timeout=0.4: False)
    monkeypatch.setattr(cockpit_hud.subprocess, "Popen", lambda *a, **kw: _HungChild())
    rc2 = cockpit_hud._spawn_detached(root, "127.0.0.1", 59999, open_browser=False, wait_timeout=0.25)
    assert rc2 == 1
    assert terminated["called"] is True
    assert "did not answer /api/health" in capsys.readouterr().err


def test_stale_identity_produces_no_termination_or_restart_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root, _, _ = _make_isolated_env(tmp_path, monkeypatch)
    pf = cockpit_hud._pid_file(root)
    # Legacy/stale PID file lacking instance identity and shutdown token
    pf.write_text(json.dumps({"pid": 424242, "host": "127.0.0.1", "port": 59998}), encoding="utf-8")

    # Guard: neither subprocess.run (taskkill) nor os.kill may ever be called!
    def _forbid(*args: object, **kwargs: object) -> None:
        raise AssertionError("blind PID termination must never be invoked")

    monkeypatch.setattr(cockpit_hud.subprocess, "run", _forbid)
    if hasattr(cockpit_hud.os, "kill"):
        monkeypatch.setattr(cockpit_hud.os, "kill", _forbid)

    rc_stop = cockpit_hud.main(["--root", str(root), "--stop"])
    assert rc_stop == 1
    io_stop = capsys.readouterr()
    assert "Stopped Harmonizer" not in io_stop.out
    assert "refused blind PID termination" in io_stop.err

    # Mismatched instance_id against a real HUD also refuses termination & refuses restart claim
    pf.write_text(
        json.dumps(
            {
                "app": cockpit_hud.HUD_APP_ID,
                "pid": 424242,
                "host": "127.0.0.1",
                "port": 59998,
                "instance_id": "stale-instance-aaa",
                "shutdown_token": "stale-token-bbb",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        cockpit_hud,
        "_probe_hud_health",
        lambda host, port, timeout=0.6: {
            "app": cockpit_hud.HUD_APP_ID,
            "instance_id": "different-instance-zzz",
            "pid": 777777,
        },
    )
    rc_restart = cockpit_hud.main(["--root", str(root), "--restart", "--no-browser"])
    assert rc_restart == 1
    io_restart = capsys.readouterr()
    assert "running silently" not in io_restart.out
    assert "Stopped Harmonizer" not in io_restart.out
    assert "identity mismatch" in io_restart.err


def test_verified_hud_health_and_token_shutdown_closes_real_instance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root, _, _ = _make_isolated_env(tmp_path, monkeypatch)
    instance_id = "inst-verified-123456"
    shutdown_token = "shutdown-secret-987654"
    server_box: list[http.server.ThreadingHTTPServer] = []
    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0),
        cockpit_hud.make_handler(
            root,
            "csrf-tok",
            cockpit_hud._CacheBox(),
            instance_id=instance_id,
            shutdown_token=shutdown_token,
            shutdown_cb=lambda: server_box[0].shutdown(),
        ),
    )
    server_box.append(server)
    port = int(server.server_address[1])
    cockpit_hud._write_pid_file(
        root,
        cockpit_hud.os.getpid(),
        "127.0.0.1",
        port,
        instance_id=instance_id,
        shutdown_token=shutdown_token,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        health = cockpit_hud._probe_hud_health("127.0.0.1", port)
        assert health is not None
        assert health["app"] == cockpit_hud.HUD_APP_ID
        assert health["instance_id"] == instance_id
        assert health["pid"] == cockpit_hud.os.getpid()

        # Wrong shutdown token is rejected with 403 and leaves server alive
        assert cockpit_hud._request_hud_shutdown("127.0.0.1", port, "wrong-token") is False
        assert cockpit_hud._probe_hud_health("127.0.0.1", port) is not None

        # Verified --stop closes the real server gracefully and removes PID file
        rc = cockpit_hud._stop_daemon(root, wait_timeout=3.0)
        assert rc == 0
        assert "Stopped Harmonizer Live Alloc HUD" in capsys.readouterr().out
        thread.join(timeout=3)
        assert not thread.is_alive()
        assert not cockpit_hud._pid_file(root).exists()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_host_header_blocks_dns_rebinding_on_get_and_post(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import http.client

    assert cockpit_hud._is_allowed_host_header("127.0.0.1:8787") is True
    assert cockpit_hud._is_allowed_host_header("localhost:8787") is True
    assert cockpit_hud._is_allowed_host_header("LOCALHOST") is True
    assert cockpit_hud._is_allowed_host_header("[::1]:8787") is True
    assert cockpit_hud._is_allowed_host_header("evil.example:8787") is False
    assert cockpit_hud._is_allowed_host_header("127.0.0.1.evil.example:8787") is False
    assert cockpit_hud._is_allowed_host_header("") is False
    assert cockpit_hud._is_allowed_host_header(None) is False

    root, _, _ = _make_isolated_env(tmp_path, monkeypatch)
    csrf = "super-secret-csrf-token"
    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0),
        cockpit_hud.make_handler(
            root,
            csrf,
            cockpit_hud._CacheBox(),
            instance_id="inst-host-check",
            shutdown_token="shut-tok",
        ),
    )
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        for method, path in (
            ("GET", "/"),
            ("GET", "/api/state"),
            ("GET", "/api/health"),
            ("POST", "/api/anchor"),
            ("POST", "/api/shutdown"),
        ):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            conn.request(
                method,
                path,
                body=b"{}" if method == "POST" else None,
                headers={"Host": f"attacker.rebind.example:{port}", "X-HZM-Token": csrf},
            )
            resp = conn.getresponse()
            body = resp.read().decode("utf-8")
            conn.close()
            assert resp.status == 403, f"{method} {path} returned {resp.status}"
            assert "forbidden Host header" in body
            assert csrf not in body

        # Valid loopback Host header still succeeds cleanly
        conn_ok = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
        conn_ok.request("GET", "/api/health", headers={"Host": f"localhost:{port}"})
        resp_ok = conn_ok.getresponse()
        body_ok = resp_ok.read().decode("utf-8")
        conn_ok.close()
        assert resp_ok.status == 200
        assert "inst-host-check" in body_ok
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_scan_active_freezes_uses_matrix_freeze_scopes_and_excludes_expired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime, timedelta

    root, _, _ = _make_isolated_env(tmp_path, monkeypatch)
    fdir = root / "audit_lane" / "matrix_freezes"
    # Clear fixture lease so we test real matrix_freeze-created active + recently expired leases
    for p in (fdir / "leases").glob("*.json"):
        p.unlink()

    rc_ok = matrix_freeze.main(
        [
            "--root",
            str(root),
            "--freeze-dir",
            str(fdir),
            "freeze",
            "--seat",
            "claude",
            "--scope",
            "NEW:alpha",
            "FILE:demo-proj/spec.md",
            "--ttl",
            "60",
            "--note",
            "active multi-scope",
        ]
    )
    assert rc_ok == 0

    # Create a lease that expired 2 minutes ago (must be excluded, never shown as a -5m ghost)
    past_created = (datetime.now(UTC) - timedelta(minutes=12)).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")
    past_expired = (datetime.now(UTC) - timedelta(minutes=2)).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")
    (fdir / "leases" / "expired_lease.json").write_text(
        json.dumps(
            {
                "schema_version": matrix_freeze.SCHEMA_VERSION,
                "lease_id": "expired_lease",
                "seat": "neon",
                "scopes": ["NEW:ghost"],
                "resolved_files": [],
                "created_utc": past_created,
                "expires_utc": past_expired,
            }
        ),
        encoding="utf-8",
    )

    freezes = cockpit_hud._scan_active_freezes(root)
    assert len(freezes) == 1
    assert freezes[0]["seat"] == "claude"
    assert freezes[0]["scopes"] == ["NEW:alpha", "FILE:demo-proj/spec.md"]
    assert freezes[0]["scope"] == "NEW:alpha, FILE:demo-proj/spec.md"
    assert freezes[0]["ttl_min"] >= 0.0


def test_collect_telemetry_readonly_alloc_and_5s_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import inspect

    root, _, _ = _make_isolated_env(tmp_path, monkeypatch)
    cache = cockpit_hud._CacheBox()

    counts = {"seats": 0, "freezes": 0, "campaigns": 0, "usage": 0}
    orig_seats = cockpit_hud._scan_seat_flags
    orig_freezes = cockpit_hud._scan_active_freezes
    orig_campaigns = cockpit_hud._scan_campaigns
    orig_usage = cockpit_hud._scan_free_swarm_usage
    orig_get_status = alloc_watch.get_status
    alloc_calls: list[dict[str, object]] = []

    def _wrap_seats(r: Path, projects=None) -> list[dict[str, object]]:
        counts["seats"] += 1
        return orig_seats(r, projects)

    def _wrap_freezes(r: Path) -> list[dict[str, object]]:
        counts["freezes"] += 1
        return orig_freezes(r)

    def _wrap_campaigns(r: Path, projects=None) -> dict[str, object]:
        counts["campaigns"] += 1
        return orig_campaigns(r, projects)

    def _wrap_usage(hours: float = 24.0) -> dict[str, dict[str, object]]:
        counts["usage"] += 1
        return orig_usage(hours)

    def _wrap_get_status(r: Path, *args: object, **kwargs: object) -> dict[str, object]:
        alloc_calls.append(dict(kwargs))
        return orig_get_status(r, *args, **kwargs)

    monkeypatch.setattr(cockpit_hud, "_scan_seat_flags", _wrap_seats)
    monkeypatch.setattr(cockpit_hud, "_scan_active_freezes", _wrap_freezes)
    monkeypatch.setattr(cockpit_hud, "_scan_campaigns", _wrap_campaigns)
    monkeypatch.setattr(cockpit_hud, "_scan_free_swarm_usage", _wrap_usage)
    monkeypatch.setattr(alloc_watch, "get_status", _wrap_get_status)

    cockpit_hud.collect_telemetry(root, cache=cache)
    cockpit_hud.collect_telemetry(root, cache=cache)

    assert counts == {"seats": 1, "freezes": 1, "campaigns": 1, "usage": 1}
    assert len(alloc_calls) == 2
    assert all(call.get("refresh") is False for call in alloc_calls)
    if "read_only" in inspect.signature(orig_get_status).parameters:
        assert all(call.get("read_only") is True for call in alloc_calls)
        assert not hzm_paths.alloc_state_path(root).exists()


def test_replace_running_hud_cmdline_guards_and_graceful_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert cockpit_hud._is_cockpit_hud_cmdline("python -B C:/tools/cockpit_hud.py --foreground") is True
    assert cockpit_hud._is_cockpit_hud_cmdline('"C:/Python313/pythonw.exe" -B "cockpit_hud.py"') is True
    assert cockpit_hud._is_cockpit_hud_cmdline("python -m pytest cockpit/tools/test_cockpit_hud.py") is False
    assert cockpit_hud._is_cockpit_hud_cmdline("node cockpit_hud.py") is False
    assert cockpit_hud._is_cockpit_hud_cmdline("") is False

    assert cockpit_hud._host_matches_bind_addr("localhost", "127.0.0.1") is True
    assert cockpit_hud._host_matches_bind_addr("127.0.0.1", "0.0.0.0") is True
    assert cockpit_hud._host_matches_bind_addr("127.0.0.1", "192.168.1.9") is False

    # Graceful replacement of a live token-verified HUD instance closes it and removes PID file
    root, _, _ = _make_isolated_env(tmp_path, monkeypatch)
    instance_id = "inst-replace-001"
    shutdown_token = "replace-secret-tok"
    server_box: list[http.server.ThreadingHTTPServer] = []
    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0),
        cockpit_hud.make_handler(
            root,
            "csrf-tok",
            cockpit_hud._CacheBox(),
            instance_id=instance_id,
            shutdown_token=shutdown_token,
            shutdown_cb=lambda: server_box[0].shutdown(),
        ),
    )
    server_box.append(server)
    port = int(server.server_address[1])
    cockpit_hud._write_pid_file(
        root,
        cockpit_hud.os.getpid(),
        "127.0.0.1",
        port,
        instance_id=instance_id,
        shutdown_token=shutdown_token,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        ok, stopped, err = cockpit_hud._replace_running_hud(root, "127.0.0.1", port, wait_timeout=3.0)
        assert ok is True, err
        assert cockpit_hud.os.getpid() in stopped
        thread.join(timeout=3)
        assert not thread.is_alive()
        assert not cockpit_hud._pid_file(root).exists()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_living_signal_flow_graph_endpoint_and_used_pct_toggle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import http.client

    root, _, _ = _make_isolated_env(tmp_path, monkeypatch)
    # Drop one recent global bus message so interchange rate > 0
    ch = root / "audit_lane" / "global_channels" / "inbox--mira"
    ch.mkdir(parents=True, exist_ok=True)
    (ch / "msg_20261215T210000_000000Z_neon_deadbeef.json").write_text("{}", encoding="utf-8")

    data = cockpit_hud.collect_telemetry(root)
    sg = data["signal_graph"]
    assert sg["root"]["id"] == "root:npg"
    assert sg["root"]["label"] == "NPG PROJECT"
    assert len(sg["boundaries"]) >= 1
    agents_by_seat = {a["seat"]: a for a in sg["agents"]}
    assert "neon" in agents_by_seat
    assert agents_by_seat["neon"]["color"] == "#14f1d9"
    assert agents_by_seat["neon"]["depth"] == "D3"  # beast mode!
    assert agents_by_seat["neon"]["role"] == "builder"
    assert sg["interchange"]["msgs_1h"] >= 1
    assert "gsk_SUPER_SECRET_NEVER_EXPOSE_999" not in json.dumps(sg)

    # Verify HUD HTML wires both 60Hz canvas graph AND Claude % USED auto-invert toggle
    assert 'id="flowCanvas"' in cockpit_hud.HUD_HTML
    assert 'id="fpsBtn"' in cockpit_hud.HUD_HTML
    assert 'id="calModeUsed"' in cockpit_hud.HUD_HTML

    # Verify GET /api/graph returns valid graph JSON and respects Host header rebinding guard
    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0),
        cockpit_hud.make_handler(root, "csrf-tok", cockpit_hud._CacheBox()),
    )
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/graph", timeout=5) as resp:
            assert resp.status == 200
            payload = json.loads(resp.read().decode("utf-8"))
            assert payload["signal_graph"]["root"]["label"] == "NPG PROJECT"

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
        conn.request("GET", "/api/graph", headers={"Host": f"evil.rebind:{port}"})
        bad_resp = conn.getresponse()
        bad_resp.read()
        conn.close()
        assert bad_resp.status == 403
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_explicit_depth_and_private_repo_bus_channels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _, _ = _make_isolated_env(tmp_path, monkeypatch)
    # Override neon's seat flag with explicit depth=1 even though mode is beast (inferred would be D3)
    flag_path = root / "demo_proj" / ".hzm" / "seats" / "neon.json"
    flag_data = json.loads(flag_path.read_text(encoding="utf-8"))
    flag_data["depth"] = 1
    flag_path.write_text(json.dumps(flag_data), encoding="utf-8")

    # Add a private-repo .hzm/channels/ inbox message (not in global_channels!)
    priv_ch = root / "demo_proj" / ".hzm" / "channels" / "inbox--mira"
    priv_ch.mkdir(parents=True, exist_ok=True)
    (priv_ch / "msg_20261215T220000_000000Z_neon_cafebabe.json").write_text("{}", encoding="utf-8")

    data = cockpit_hud.collect_telemetry(root)
    sg = data["signal_graph"]
    agents_by_seat = {a["seat"]: a for a in sg["agents"]}
    assert agents_by_seat["neon"]["depth"] == "D1"
    assert agents_by_seat["neon"]["depth_source"] == "explicit"
    assert sg["interchange"]["msgs_1h"] >= 1
    assert any(
        link["from"] == "neon" and link["to"] == "mira"
        for link in sg["interchange"]["recent_links"]
    )


def test_three_lane_orchestration_triad_endpoints_and_body_nonleak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import http.client

    root, _, _ = _make_isolated_env(tmp_path, monkeypatch)
    camp_dir = root / "demo_proj" / ".hzm" / "campaign"
    # 1. Human sign-off item (for non-AI human seat) -> H1 human_action
    (camp_dir / "signoff-1.json").write_text(
        json.dumps(
            {
                "id": "signoff-1",
                "title": "Owner sign-off on release",
                "status": "planned",
                "for_seat": "owner",
                "updated_utc": hzm_paths.utc_now_str(),
            }
        ),
        encoding="utf-8",
    )
    # 2. Planned open AI-executable item -> H2 human_directed_ai
    (camp_dir / "ready-2.json").write_text(
        json.dumps(
            {
                "id": "ready-2",
                "title": "Run benchmark comparison",
                "status": "planned",
                "owner": None,
                "for_seat": None,
                "updated_utc": hzm_paths.utc_now_str(),
            }
        ),
        encoding="utf-8",
    )
    # 3. AI-targeted item -> A3 ai_only (in addition to fixture item-1 which is in_progress by neon)
    (camp_dir / "ai-3.json").write_text(
        json.dumps(
            {
                "id": "ai-3",
                "title": "Internal cross-family verification pass",
                "status": "planned",
                "for_seat": "mira",
                "updated_utc": hzm_paths.utc_now_str(),
            }
        ),
        encoding="utf-8",
    )
    # 4. At-home manual checklist (1 unchecked -> H1, 1 checked -> ignored)
    hub = root / "human-project-management"
    hub.mkdir(parents=True, exist_ok=True)
    (hub / "AT_HOME_PLANS.md").write_text(
        "# Home Plans\n- [ ] Set display to 144Hz\n- [x] Already finished item\n",
        encoding="utf-8",
    )
    # 5. AI-to-AI bus message with private body that MUST NEVER leak into HUD telemetry!
    priv_ch = root / "demo_proj" / ".hzm" / "channels" / "inbox--mira"
    priv_ch.mkdir(parents=True, exist_ok=True)
    (priv_ch / "msg_20261217T020000_000000Z_neon_11223344.json").write_text(
        json.dumps(
            {
                "id": "m_test_001",
                "from": "neon",
                "channel": "inbox--mira",
                "repo_id": "demo-proj",
                "kind": "audit_request",
                "priority": "high",
                "subject": "Please audit triad layout",
                "body": "PRIVATE_BODY_TEXT_MUST_NEVER_APPEAR_IN_HUD_99999",
                "utc": hzm_paths.utc_now_str(),
            }
        ),
        encoding="utf-8",
    )

    data = cockpit_hud.collect_telemetry(root)
    triad = data["triad"]
    assert triad["schema_version"] == "harmonizer.orchestration_triad.v1"
    lanes = triad["lanes"]
    h1 = lanes["human_action"]
    h2 = lanes["human_directed_ai"]
    a3 = lanes["ai_only"]

    assert h1["default_collapsed"] is False
    h1_ids = {x["id"] for x in h1["items"]}
    assert "signoff-1" in h1_ids
    assert any("144Hz" in x["title"] for x in h1["items"])
    assert not any("Already finished" in x["title"] for x in h1["items"])

    assert h2["default_collapsed"] is False
    assert {x["id"] for x in h2["items"]} == {"ready-2"}

    # Pane 3 ALWAYS starts densely collapsed and holds internal plans, locks, seats & bus headers
    assert a3["default_collapsed"] is True
    assert {"C-001", "ai-3"} <= {x["id"] for x in a3["plans"]}
    assert a3["freeze_count"] == 1
    assert any(m["subject"] == "Please audit triad layout" for m in a3["comms"])

    # Strict non-leakage of message body text
    serialized = json.dumps(data)
    assert "PRIVATE_BODY_TEXT_MUST_NEVER_APPEAR_IN_HUD_99999" not in serialized

    # Verify HTML starts paneAiOnly collapsed and wires all 3 triad pane toggles
    assert 'id="paneHuman"' in cockpit_hud.HUD_HTML
    assert 'id="paneDirected"' in cockpit_hud.HUD_HTML
    assert 'class="triad-pane lane-a3 collapsed" id="paneAiOnly"' in cockpit_hud.HUD_HTML

    # Verify --triad CLI (text & JSON)
    assert cockpit_hud.main(["--root", str(root), "--triad"]) == 0
    txt_out = capsys.readouterr().out
    assert "[H1 HUMAN ACTION]" in txt_out
    assert "[H2 AI EXECUTABLE" in txt_out
    assert "[A3 AI-TO-AI ONLY]" in txt_out

    assert cockpit_hud.main(["--root", str(root), "--triad", "--json"]) == 0
    j_out = json.loads(capsys.readouterr().out)
    assert j_out["triad"]["lanes"]["ai_only"]["default_collapsed"] is True

    # Verify GET /api/triad (JSON + ?format=text + DNS rebinding 403)
    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0),
        cockpit_hud.make_handler(root, "csrf-tok", cockpit_hud._CacheBox()),
    )
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/triad", timeout=5) as resp:
            assert resp.status == 200
            p = json.loads(resp.read().decode("utf-8"))
            assert p["triad"]["lanes"]["human_action"]["count"] >= 2

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/triad?format=text", timeout=5) as resp:
            assert resp.status == 200
            t_body = resp.read().decode("utf-8")
            assert "[H1 HUMAN ACTION]" in t_body

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
        conn.request("GET", "/api/triad", headers={"Host": f"evil.rebind:{port}"})
        bad_resp = conn.getresponse()
        bad_resp.read()
        conn.close()
        assert bad_resp.status == 403
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_hud_offline_vendor_lifts_to_h1_and_csrf_guards_recover_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _, _ = _make_isolated_env(tmp_path, monkeypatch)
    monkeypatch.setattr(
        cockpit_hud.cross_invoke,
        "probe_seat_health",
        lambda r, include_services=True: {
            "schema_version": "harmonizer.seat_health.v1",
            "utc": hzm_paths.utc_now_str(),
            "seats": {
                "neon": {"seat": "neon", "vendor": "google", "label": "Google / Antigravity", "state": "CLI_READY", "active_driver": "agy_cli", "needs_human_recovery": False, "human_recovery_hint": ""},
                "claude": {"seat": "claude", "vendor": "anthropic", "label": "Anthropic / Claude Code", "state": "OFFLINE", "active_driver": "mailbox_bridge", "needs_human_recovery": True, "human_recovery_hint": "Run claude auth login"},
            },
            "services": {},
            "needs_human_count": 1,
        },
    )
    data = cockpit_hud.collect_telemetry(root)
    h1_items = data["triad"]["lanes"]["human_action"]["items"]
    assert any(it["id"] == "vendor-offline-claude" and it["kind"] == "vendor_recovery" for it in h1_items)
    assert "[wake]" in data["triad"]["dense_summary"]
    assert "claude=OFFLINE" in data["triad"]["dense_summary"]

    csrf = "recover-csrf-777"
    monkeypatch.setattr(
        cockpit_hud.cross_invoke,
        "recover_local_service",
        lambda r, target: {"target": target, "ok": True},
    )
    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0),
        cockpit_hud.make_handler(root, csrf, cockpit_hud._CacheBox()),
    )
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        # Missing CSRF token -> 403
        req_no_csrf = urllib.request.Request(
            f"{base}/api/recover",
            data=json.dumps({"target": "reprobe"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req_no_csrf, timeout=5)
        assert exc_info.value.code == 403

        # Unsupported target -> 400
        req_bad_tgt = urllib.request.Request(
            f"{base}/api/recover",
            data=json.dumps({"target": "evil"}).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-HZM-Token": csrf},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_bad:
            urllib.request.urlopen(req_bad_tgt, timeout=5)
        assert exc_bad.value.code == 400

        # Valid CSRF + allowlisted target -> 200
        req_ok = urllib.request.Request(
            f"{base}/api/recover",
            data=json.dumps({"target": "reprobe"}).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-HZM-Token": csrf},
            method="POST",
        )
        with urllib.request.urlopen(req_ok, timeout=5) as resp:
            assert resp.status == 200
            out = json.loads(resp.read().decode("utf-8"))
            assert out == {"target": "reprobe", "ok": True}
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)



def test_scan_live_calls_shows_active_and_recent_runs_only(tmp_path: Path) -> None:
    runs = tmp_path / ".hzm" / "runs"
    now = hzm_paths.utc_now_str()
    active = runs / "run_20261218T000002Z_claude_to_mira_aaaaaaaa"
    active.mkdir(parents=True)
    (active / "status.json").write_text(json.dumps({
        "state": "working", "from_seat": "claude", "to_seat": "mira", "role": "auditor", "timeout_sec": 900,
        "started_utc": now, "heartbeat_utc": now, "last_output_line": "reading section 3",
    }), encoding="utf-8")
    old = runs / "run_20261201T000001Z_neon_to_mira_bbbbbbbb"
    old.mkdir()
    (old / "receipt.json").write_text(json.dumps({"status": "COMPLETED", "finished_utc": "2026-12-01T00:10:00Z",
                                                  "elapsed_ms": 1000}), encoding="utf-8")
    calls = cockpit_hud._scan_live_calls(tmp_path)
    assert [c["run_id"] for c in calls] == [active.name]
    assert calls[0]["active"] and "last_output_line" not in calls[0]
    assert "reading section 3" not in json.dumps(calls)


def test_scan_live_calls_keeps_active_row_and_redacts(tmp_path: Path) -> None:
    runs = tmp_path / ".hzm" / "runs"
    now = hzm_paths.utc_now_str()
    token = "gh" + "p_" + "Q" * 30
    active = runs / "run_20261101T000000Z_claude_to_mira_acceeeee"
    active.mkdir(parents=True)
    (active / "status.json").write_text(json.dumps({
        "state": "working", "from_seat": "claude", "to_seat": "mira", "timeout_sec": 900,
        "started_utc": now, "heartbeat_utc": now, "heartbeat_sec": 30,
        "last_output_line": f"reading {token}",
    }), encoding="utf-8")
    for i in range(8):
        d = runs / f"run_20261218T00000{i}Z_neon_to_mira_d0e0000{i}"
        d.mkdir()
        (d / "receipt.json").write_text(json.dumps({"status": "COMPLETED", "finished_utc": now,
                                                    "elapsed_ms": 1}), encoding="utf-8")
    calls = cockpit_hud._scan_live_calls(tmp_path)
    assert calls[0]["run_id"] == active.name and calls[0]["active"]
    assert token not in json.dumps(calls) and "last_output_line" not in calls[0]


def test_scan_live_calls_puts_active_before_newer_stale_runs(tmp_path: Path) -> None:
    runs = tmp_path / ".hzm" / "runs"
    now = hzm_paths.utc_now_str()
    active = runs / "run_20261101T000000Z_claude_to_mira_acceeeee"
    active.mkdir(parents=True)
    (active / "status.json").write_text(json.dumps({
        "state": "working", "timeout_sec": 900, "started_utc": now, "heartbeat_utc": now, "heartbeat_sec": 30,
    }), encoding="utf-8")
    for i in range(8):
        d = runs / f"run_20261218T00000{i}Z_neon_to_mira_5aa1e00{i}"
        d.mkdir()
        (d / "status.json").write_text(json.dumps({
            "state": "working", "timeout_sec": 60, "started_utc": "2026-12-01T00:00:00Z",
            "heartbeat_utc": "2026-12-01T00:00:30Z", "heartbeat_sec": 1,
        }), encoding="utf-8")
    calls = cockpit_hud._scan_live_calls(tmp_path)
    assert len(calls) == 8
    assert calls[0]["run_id"] == active.name and calls[0]["active"]
    assert all(c["state"] == "stale" for c in calls[1:])


def test_scan_live_calls_redacts_json_escaped_home_paths(tmp_path: Path) -> None:
    run = tmp_path / ".hzm" / "runs" / "run_20261218T000000Z_claude_to_mira_e5ca9ed0"
    run.mkdir(parents=True)
    now = hzm_paths.utc_now_str()
    (run / "status.json").write_text(json.dumps({
        "state": "working", "timeout_sec": 900, "started_utc": now, "heartbeat_utc": now, "heartbeat_sec": 30,
        "last_output_line": '{"cwd": "C:\\\\Users\\\\bobsecret\\\\proj"}',
    }), encoding="utf-8")
    calls = cockpit_hud._scan_live_calls(tmp_path)
    assert "bobsecret" not in json.dumps(calls)
