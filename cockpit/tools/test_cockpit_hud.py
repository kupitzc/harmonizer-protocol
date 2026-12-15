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

    # Active matrix freeze
    leases = root / "audit_lane" / "matrix_freezes" / "leases"
    leases.mkdir(parents=True)
    (leases / "lease1.json").write_text(
        json.dumps(
            {
                "seat": "mira",
                "scope": "FILE:demo-proj/spec.md",
                "expires_utc": "2099-01-01T00:00:00+00:00",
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
