"""Unit tests for tools/alloc_watch.py and cross_invoke/seat_flag alloc integration."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import alloc_watch
import cross_invoke
import pytest
import seat_flag


def _make_workspace(tmp_path: Path) -> Path:
    (tmp_path / "priv").mkdir()
    (tmp_path / "audit_lane").mkdir()
    manifest = {"projects": [{"id": "priv-proj", "path": "priv", "visibility": "private"}]}
    (tmp_path / "projects.json").write_text(json.dumps(manifest), encoding="utf-8")
    return tmp_path


def test_anchor_burn_thresholds_and_auto_reset(tmp_path: Path) -> None:
    root = _make_workspace(tmp_path)

    # Set Google anchor to 18% -> WARN
    r1 = alloc_watch.set_anchor(root, platform="neon", remaining_pct=18.0, pct_per_run_est=5.0, reset_in_hours=2.0)
    assert r1["platform"]["platform"] == "google"
    assert r1["platform"]["status"] == "WARN"

    # Two runs burn 10% -> est 8% -> CRITICAL
    alloc_watch.record_run(root, platform="google")
    r2 = alloc_watch.record_run(root, platform="google")
    assert r2["platform"]["est_remaining_pct"] == 8.0
    assert r2["platform"]["status"] == "CRITICAL"

    # Pre-flight blocks once est <= floor (5%)
    alloc_watch.record_run(root, platform="google")  # est 3%
    chk = alloc_watch.preflight_check(root, "google", floor_pct=5.0)
    assert chk["decision"] == "BLOCK"
    assert "anthropic" in chk["fallback_platforms"]

    # Auto-reset when reset_utc is in the past
    past_utc = (datetime.now(UTC) - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    alloc_watch.set_anchor(root, platform="google", remaining_pct=0.0, reset_utc=past_utc)
    st = alloc_watch.get_status(root, refresh=True)
    assert st["platforms"]["google"]["status"] == "OK"
    assert st["platforms"]["google"]["est_remaining_pct"] == 100.0


def test_allocation_floor_covers_estimated_cost_and_unused_reservations(tmp_path: Path) -> None:
    root = _make_workspace(tmp_path)
    alloc_watch.set_anchor(root, platform="google", remaining_pct=7, pct_per_run_est=3)
    assert alloc_watch.preflight_check(root, "google")["decision"] == "BLOCK"
    assert not alloc_watch.reserve_run(root, platform="google", run_id="demo")["reserved"]
    alloc_watch.set_anchor(root, platform="google", remaining_pct=8)
    assert alloc_watch.reserve_run(root, platform="google", run_id="demo")["reserved"]
    assert alloc_watch.release_reservation(root, "google", "demo")
    alloc_watch.settle_run(root, platform="google", run_id="demo", pending_only=True)
    info = alloc_watch.get_status(root)["platforms"]["google"]
    assert info["est_remaining_pct"] == 8 and info["runs_since_anchor"] == 0


def test_rate_limit_auto_detection_blocks_subsequent_invocations(tmp_path: Path) -> None:
    root = _make_workspace(tmp_path)
    mock_429 = tmp_path / "mock_429.py"
    mock_429.write_text(
        "import sys; sys.stderr.write('Error 429: usage limit reached, try again in 2 hours\\n'); sys.exit(1)\n",
        encoding="utf-8",
        newline="\n",
    )
    cross_invoke.register_adapter(
        root,
        cross_invoke.AdapterSpec(
            seat="mock-openai",
            driver="command",
            model_family="openai",
            hosting="cloud",
            cmd_template=["{python}", str(mock_429)],
        ),
    )

    # First run hits 429 -> automatically marks openai EXHAUSTED in alloc_watch
    res = cross_invoke.invoke_seat(
        root,
        from_seat="neon",
        to_seat="mock-openai",
        repo_arg="priv-proj",
        prompt="Run check",
        authorized_by="colin",
    )
    assert res["status"] == "FAILED"
    st = alloc_watch.get_status(root)
    assert st["platforms"]["openai"]["status"] == "EXHAUSTED"

    # Second run is immediately blocked BEFORE launching subprocess!
    with pytest.raises(cross_invoke.PolicyRefusalError, match="EXHAUSTED"):
        cross_invoke.invoke_seat(
            root,
            from_seat="neon",
            to_seat="mock-openai",
            repo_arg="priv-proj",
            prompt="Should be blocked by alloc_watch",
            authorized_by="colin",
        )


def test_seat_flag_pickup_surfaces_alloc_warning_only_when_alert(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = _make_workspace(tmp_path)

    # Healthy anchor -> brief pickup stays silent on alloc
    alloc_watch.set_anchor(root, platform="google", remaining_pct=85.0)
    rc = seat_flag.main(["--root", str(root), "pickup", "--seat", "neon", "--repo", "priv-proj", "--brief", "--json"])
    assert rc == 0
    p1 = json.loads(capsys.readouterr().out)
    assert p1["alloc"] is None

    # Low anchor (12%) -> brief pickup immediately surfaces the 1-line warning!
    alloc_watch.set_anchor(root, platform="google", remaining_pct=12.0, reset_in_hours=2.0)
    rc2 = seat_flag.main(["--root", str(root), "pickup", "--seat", "neon", "--repo", "priv-proj", "--brief", "--json"])
    assert rc2 == 0
    p2 = json.loads(capsys.readouterr().out)
    assert p2["alloc"]["alerts"] == ["google"]
    assert "google=WARN" in p2["alloc"]["summary_line"]


def test_atomic_reservation_refresh_preservation_and_uncapped_24h_receipts(tmp_path: Path) -> None:
    """Mira R02 fixture: 2 campaigns share capacity for 1 run; refresh preserves reserve; 205 receipts uncapped."""
    root = _make_workspace(tmp_path)

    # Capacity for exactly 1 more estimated run above the 5% floor (8% - 3% = 5%)
    alloc_watch.set_anchor(root, platform="anthropic", remaining_pct=8.0, pct_per_run_est=3.0)

    r1 = alloc_watch.reserve_run(root, platform="anthropic", run_id="run-A", floor_pct=5.0)
    assert r1["reserved"] is True
    assert r1["decision"] in ("ALLOW", "WARN")

    # Second concurrent campaign is blocked against the remaining balance
    r2 = alloc_watch.reserve_run(root, platform="anthropic", run_id="run-B", floor_pct=5.0)
    assert r2["reserved"] is False
    assert r2["decision"] == "BLOCK"

    # Concurrent dashboard refresh preserves the pending reservation
    st = alloc_watch.get_status(root, refresh=True)
    assert st["platforms"]["anthropic"]["pending_count"] == 1
    assert st["platforms"]["anthropic"]["est_remaining_pct"] == 5.0

    # Replaying completion settles run-A exactly once
    s1 = alloc_watch.settle_run(root, platform="anthropic", run_id="run-A", cost_usd=0.0)
    assert s1["already_settled"] is False
    assert s1["platform"]["pending_count"] == 0
    assert s1["platform"]["runs_since_anchor"] == 1
    assert s1["platform"]["cost_usd_24h"] == 0.0  # reported zero != missing None

    s2 = alloc_watch.settle_run(root, platform="anthropic", run_id="run-A", cost_usd=0.0)
    assert s2["already_settled"] is True
    assert s2["platform"]["runs_since_anchor"] == 1

    # 205 receipts in the same hour report exact 205 runs and $205 (no 200-file truncation!)
    rdir = root / ".hzm" / "runs"
    now_iso = datetime.now(UTC).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")
    for i in range(205):
        d = rdir / f"synth-{i:03d}"
        d.mkdir(parents=True, exist_ok=True)
        (d / "receipt.json").write_text(
            json.dumps(
                {
                    "model_family": "openai",
                    "finished_utc": now_iso,
                    "driver_meta": {"total_cost_usd": 1.0},
                }
            ),
            encoding="utf-8",
        )
    st_205 = alloc_watch.get_status(root, refresh=True)
    assert st_205["receipt_scan_truncated"] is False
    assert st_205["platforms"]["openai"]["runs_last_24h"] == 205
    assert st_205["platforms"]["openai"]["cost_usd_24h"] == 205.0
    assert st_205["platforms"]["google"]["cost_usd_24h"] is None  # missing cost distinct from 0.0


def test_read_only_status_and_pickup_perform_zero_locks_and_zero_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _make_workspace(tmp_path)

    def _forbid_lock(*args, **kwargs):
        raise AssertionError("read_only path must not acquire file_lock")

    # 1. Missing .hzm/ directory stays missing on read_only=True
    monkeypatch.setattr(alloc_watch, "file_lock", _forbid_lock)
    st_empty = alloc_watch.get_status(root, read_only=True)
    assert st_empty["status"] == "PASS"
    assert not (root / ".hzm").exists()
    assert alloc_watch.pickup_alloc_summary(root) is None

    # 2. Seed an expired reset window with last_receipt_scan_utc=None (normally triggers a write)
    monkeypatch.undo()
    past_utc = (datetime.now(UTC) - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    alloc_watch.set_anchor(root, platform="google", remaining_pct=5.0, reset_utc=past_utc)
    state_path = alloc_watch.alloc_state_path(root)
    live_doc = alloc_watch.live_alloc_doc_path(root)
    lock_guard = state_path.with_suffix(".lock.guard")
    lock_guard.unlink(missing_ok=True)
    before_state = state_path.read_bytes()
    before_doc = live_doc.read_bytes()

    # Forbid locks and verify get_status(read_only=True), pickup_alloc_summary(), and CLI --read-only
    monkeypatch.setattr(alloc_watch, "file_lock", _forbid_lock)
    st_ro = alloc_watch.get_status(root, read_only=True)
    assert st_ro["platforms"]["google"]["status"] == "OK"
    assert st_ro["platforms"]["google"]["est_remaining_pct"] == 100.0
    assert state_path.read_bytes() == before_state
    assert live_doc.read_bytes() == before_doc
    assert not lock_guard.exists()

    summary = alloc_watch.pickup_alloc_summary(root, brief=False)
    assert summary is not None
    assert "google=OK(~100%)" in summary["summary_line"]
    assert state_path.read_bytes() == before_state
    assert not lock_guard.exists()

    rc = alloc_watch.main(["--root", str(root), "status", "--read-only", "--json"])
    assert rc == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["platforms"]["google"]["est_remaining_pct"] == 100.0
    assert state_path.read_bytes() == before_state
    assert not lock_guard.exists()


def test_stale_notes_expire_on_auto_reset_and_live_alloc_is_pure_ascii(tmp_path: Path) -> None:
    root = _make_workspace(tmp_path)
    past_utc = (datetime.now(UTC) - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    alloc_watch.set_anchor(
        root,
        platform="google",
        remaining_pct=10.0,
        reset_utc=past_utc,
        note="10% left before reset — pause big runs",
    )
    alloc_watch.set_anchor(
        root,
        platform="anthropic",
        remaining_pct=55.0,
        note="Active budget note",
    )
    snap = alloc_watch.write_live_snapshot(root)
    assert snap["status"] == "PASS"
    st = alloc_watch.get_status(root, read_only=True)
    # Expired reset window must clear the pre-reset warning note.
    assert st["platforms"]["google"]["est_remaining_pct"] == 100.0
    assert st["platforms"]["google"]["note"] == ""
    # Unexpired manual note remains and carries a YYYY-MM-DD date stamp in LIVE_ALLOC.md.
    assert st["platforms"]["anthropic"]["note"] == "Active budget note"
    md = alloc_watch.live_alloc_doc_path(root).read_text(encoding="utf-8")
    assert "10% left before reset" not in md
    assert "Active budget note" in md
    # Pure ASCII output guarantees zero UTF-8/cp1252 mojibake on Windows PowerShell.
    md.encode("ascii")



