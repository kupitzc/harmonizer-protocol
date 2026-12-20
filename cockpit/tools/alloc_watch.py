#!/usr/bin/env python3
"""Per-platform Pro / subscription allocation monitor (harmonizer.alloc_watch.v1).

Lightweight, zero-token, machine-local quota & burn-rate tracker across model platforms
(anthropic, openai, google, local_oss, or custom). Keeps seats and swarms from blindly
hitting rate limits mid-campaign without polling external APIs or fabricating metrics.

Concurrency & accuracy guarantees:
- Atomic `reserve_run` claims estimated capacity under `file_lock` BEFORE dispatch so
  concurrent workers cannot double-spend the final remaining slot.
- Idempotent `settle_run` settles each `run_id` at most once (replay-safe).
- Lock-safe `get_status(..., refresh=True)` acquires `file_lock` BEFORE loading state so
  a concurrent refresh never overwrites an intervening reservation, throttle, or anchor.
- Distinguishes provider-reported cost (including reported 0.0) from missing cost (None).
- Scans all receipts within the rolling 24h window without an arbitrary 200-file cutoff.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from hzm_paths import (
    alloc_state_path,
    atomic_write_json,
    clean_slug,
    discover_root,
    file_lock,
    redact_clip,
    runs_dir,
    use_utf8_output,
    utc_now_str,
)

ALLOC_SCHEMA = "harmonizer.alloc_watch.v1"

PLATFORM_ALIASES = {
    "claude": "anthropic",
    "anthropic": "anthropic",
    "codex": "openai",
    "gpt": "openai",
    "chatgpt": "openai",
    "mira": "openai",
    "openai": "openai",
    "gemini": "google",
    "gemini-app": "gemini_app",
    "gemini_app": "gemini_app",
    "gemini-live": "gemini_app",
    "gemini_live": "gemini_app",
    "agy": "google",
    "antigravity": "google",
    "neon": "google",
    "google": "google",
    "ollama": "local_oss",
    "local": "local_oss",
    "pip": "local_oss",
    "local_oss": "local_oss",
    "deepseek": "deepseek",
    "openrouter": "openrouter",
    "openrouter-free": "openrouter",
    "grok": "xai",
    "xai": "xai",
    "groq": "groq",
    "cerebras": "cerebras",
    "gemini-free": "google",
    "nvidia": "nvidia",
    "nvidia-nim": "nvidia",
    "cloudflare": "cloudflare",
    "cloudflare-ai": "cloudflare",
    "huggingface": "huggingface",
    "hf": "huggingface",
    "cohere": "cohere",
    "cohere-free": "cohere",
    "sambanova": "sambanova",
    "fireworks": "fireworks",
    "kimi": "moonshot",
    "moonshot": "moonshot",
    "mistral": "mistral",
    "mistral-free": "mistral",
}

DEFAULT_PLATFORMS = ("anthropic", "openai", "google", "gemini_app", "local_oss")
DEFAULT_WARN_PCT = 20.0
PRO_CONSERVE_THRESHOLD_PCT = 25.0
DEFAULT_CRITICAL_PCT = 8.0
DEFAULT_HARD_FLOOR_PCT = 5.0


def build_pro_conserve_hint(
    platforms: dict[str, Any] | list[dict[str, Any]] | None,
    *,
    threshold_pct: float = PRO_CONSERVE_THRESHOLD_PCT,
) -> dict[str, Any] | None:
    """Compute a shared PRO_CONSERVE hint from typed platform allocation metrics."""
    if not platforms:
        return None
    low_seats: list[str] = []
    if isinstance(platforms, dict):
        items = sorted(platforms.items())
    elif isinstance(platforms, list):
        items = [
            (str(info.get("platform") or info.get("seat") or ""), info)
            for info in platforms
            if isinstance(info, dict)
        ]
    else:
        return None
    for name, info in items:
        if not name or name == "local_oss" or not isinstance(info, dict):
            continue
        if info.get("unlimited") or str(info.get("status") or "").upper() in {"UNLIMITED", "LOCAL"}:
            continue
        rem = info.get("est_remaining_pct")
        if rem is None:
            rem = info.get("remaining_pct")
        if isinstance(rem, (int, float)) and not isinstance(rem, bool) and float(rem) < threshold_pct:
            low_seats.append(f"{name}:{round(float(rem), 1)}%")
    if not low_seats:
        return None
    return {
        "mode": "PRO_CONSERVE",
        "threshold_pct": threshold_pct,
        "low_seats": low_seats,
        "tip": "Prefer free_swarm --recall with verify_cmd for leaf work",
    }
DEFAULT_PCT_PER_RUN = 1.5
DEFAULT_MAX_AGE_SEC = 300
MAX_SETTLED_HISTORY = 500
LIVE_ALLOC_FILENAME = "LIVE_ALLOC.md"

PLATFORM_SEAT_HINTS: dict[str, str] = {
    "google": "neon / agy",
    "gemini_app": "gemini-app / live",
    "openai": "mira / codex",
    "anthropic": "claude",
    "local_oss": "pip / ollama",
}


def live_alloc_doc_path(root: Path) -> Path:
    """Return the canonical human- and AI-readable calibrated allocation file."""
    return root / "audit_lane" / LIVE_ALLOC_FILENAME


def render_live_alloc_markdown(state: dict[str, Any], now: datetime | None = None) -> str:
    """Render calibrated allocation state to a compact self-monitoring Markdown file."""
    ts = now or datetime.now(UTC)
    thresholds = state.get("thresholds") or {
        "warn_pct": DEFAULT_WARN_PCT,
        "critical_pct": DEFAULT_CRITICAL_PCT,
        "hard_floor_pct": DEFAULT_HARD_FLOOR_PCT,
    }
    floor_pct = float(thresholds.get("hard_floor_pct", DEFAULT_HARD_FLOOR_PCT))
    platforms = state.get("platforms") or {}
    order = list(DEFAULT_PLATFORMS) + sorted(p for p in platforms if p not in DEFAULT_PLATFORMS)

    lines = [
        "# Live Calibrated Allocations (`LIVE_ALLOC.md`)",
        "",
        (
            f"Updated: `{state.get('updated_utc') or utc_now_str()}` | "
            "Machine JSON: `audit_lane/alloc_state.json` | "
            f"Thresholds: warn `<= {thresholds.get('warn_pct', DEFAULT_WARN_PCT):.0f}%`, "
            f"critical `<= {thresholds.get('critical_pct', DEFAULT_CRITICAL_PCT):.0f}%`, "
            f"floor `<= {floor_pct:.0f}%`"
        ),
        "",
        "| Platform | Seat Alias | Status | Remaining | Est Runs Left | Runs (5h/24h) | Active | Reset (UTC) | Source / Budget Note |",
        "|---|---|---|---:|---:|---:|---:|---|---|",
    ]
    for pid in order:
        raw_entry = platforms.get(pid) or _default_platform_entry(pid)
        info = evaluate_platform(raw_entry, thresholds, ts)
        alias = PLATFORM_SEAT_HINTS.get(pid, pid)
        est = info.get("est_remaining_pct")
        burn = float(info.get("pct_per_run_est") or 0.0)
        if info.get("unlimited"):
            rem_s = "inf"
            runs_left_s = "inf"
        elif est is None:
            rem_s = "--"
            runs_left_s = "--"
        else:
            rem_s = f"{est:.1f}%"
            runs_left_s = str(max(0, int((est - floor_pct) / burn))) if burn > 0 else "--"
        rst = f"`{info['reset_utc']}`" if info.get("reset_utc") else "--"
        src = str(info.get("anchor_source") or "unanchored")
        note = str(info.get("note") or "").strip().replace("|", "/").replace("\n", " ")
        note_day = str(info.get("note_utc") or info.get("anchor_utc") or "")[:10]
        note_tag = f" ({note_day})" if (note and note_day and note_day not in note) else ""
        src_col = f"`{src}`" + (f" - {note}{note_tag}" if note else "")
        lines.append(
            f"| `{pid}` | {alias} | `{info['status']}` | {rem_s} | {runs_left_s} | "
            f"{info['runs_last_5h']} / {info['runs_last_24h']} | {info['pending_count']} | {rst} | {src_col} |"
        )

    lines.extend(
        [
            "",
            "## Self-Monitoring & Burn-Control Protocol (Silent by Default)",
            "- **Human calibration (`cockpit_hud.py` / `alloc_watch.py set`):** 1-tap `5H TAP` or `CALIBRATE %` (with optional burn-budget note) rewrites `alloc_state.json` and this file immediately.",
            "- **Silent on routine turns:** small `gsd` (`fast_solo`) runs skip alloc tracking and print zero chatter to avoid burning tokens or double-counting syncs.",
            "- **Engaged on big tasks (`--mode beast` / `--mode do-it-right` / `--alloc-track`):** inbound `seat_flag.py start` reserves 1 run (warning only on `WARN`/`CRITICAL`/`EXHAUSTED`); outbound `seat_flag.py stop` settles it (pass `--alloc-pct <0-100>` / `--alloc-note` to push a fresh real reading back into the HUD).",
            "- **Scaling discipline:** before big multi-step waves, read this file once and shift bounded subtasks to `free_swarm.py` (free tiers / contributed donor nodes / local Ollama) whenever approaching a budget note or warning floor.",
            "",
        ]
    )
    return "\n".join(lines)


def _write_live_alloc_doc(root: Path, state: dict[str, Any], now: datetime) -> Path:
    doc = live_alloc_doc_path(root)
    if doc.is_symlink():
        raise ValueError(f"Refusing symlink live alloc doc: {doc}")
    doc.parent.mkdir(parents=True, exist_ok=True)
    tmp = doc.with_suffix(".md.tmp")
    tmp.write_text(render_live_alloc_markdown(state, now), encoding="utf-8", newline="\n")
    tmp.replace(doc)
    return doc


def write_live_snapshot(root: Path) -> dict[str, Any]:
    """Ensure ``audit_lane/LIVE_ALLOC.md`` reflects current ``alloc_state.json``."""
    now = datetime.now(UTC)
    path = alloc_state_path(root)
    with file_lock(path.with_suffix(".lock")):
        state = _load_state(path)
        changed = _apply_auto_resets(state, now)
        if changed and path.is_file():
            state["updated_utc"] = utc_now_str()
            atomic_write_json(path, state)
        doc = _write_live_alloc_doc(root, state, now)
        text = doc.read_text(encoding="utf-8")
    return {
        "schema_version": ALLOC_SCHEMA,
        "status": "PASS",
        "action": "snapshot",
        "path": str(doc),
        "state_path": str(path),
        "markdown": text,
    }

RATE_LIMIT_RE = re.compile(
    r"(?:rate[\s_-]?limit|too many requests|\b429\b|quota[\s_-]?exceeded|usage limit|"
    r"hit (?:your|the) (?:usage |rate )?limit|weekly limit|resets? in \d+)",
    re.IGNORECASE,
)


def normalize_platform(name: str) -> str:
    raw = name.strip().lower()
    if raw in PLATFORM_ALIASES:
        return PLATFORM_ALIASES[raw]
    return clean_slug(raw, "platform")


def detect_rate_limit_text(text: str) -> bool:
    return bool(text and RATE_LIMIT_RE.search(text))


def _parse_utc(text: str | None) -> datetime | None:
    if not text:
        return None
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _default_platform_entry(platform_id: str) -> dict[str, Any]:
    unlimited = platform_id == "local_oss"
    return {
        "platform": platform_id,
        "unlimited": unlimited,
        "anchor_pct": 100.0 if unlimited else None,
        "anchor_utc": utc_now_str() if unlimited else None,
        "anchor_source": "local_unlimited" if unlimited else None,
        "reset_utc": None,
        "window_hours": 5.0,
        "pct_per_run_est": 0.0 if unlimited else DEFAULT_PCT_PER_RUN,
        "runs_since_anchor": 0,
        "pending_reservations": {},
        "settled_run_ids": [],
        "runs_last_5h": 0,
        "runs_last_24h": 0,
        "cost_usd_24h": None,
        "cost_reported_runs_24h": 0,
        "cost_missing_runs_24h": 0,
        "last_run_utc": None,
        "throttled": False,
        "throttled_utc": None,
        "throttle_detail": None,
        "note": "",
        "note_utc": None,
        "note_expires_utc": None,
    }


def _default_state() -> dict[str, Any]:
    return {
        "schema_version": ALLOC_SCHEMA,
        "updated_utc": utc_now_str(),
        "last_receipt_scan_utc": None,
        "receipt_scan_truncated": False,
        "thresholds": {
            "warn_pct": DEFAULT_WARN_PCT,
            "critical_pct": DEFAULT_CRITICAL_PCT,
            "hard_floor_pct": DEFAULT_HARD_FLOOR_PCT,
        },
        "platforms": {p: _default_platform_entry(p) for p in DEFAULT_PLATFORMS},
    }


def _normalize_entry(platform_id: str, entry: dict[str, Any]) -> dict[str, Any]:
    base = _default_platform_entry(platform_id)
    base.update(entry)
    if not isinstance(base.get("pending_reservations"), dict):
        base["pending_reservations"] = {}
    if not isinstance(base.get("settled_run_ids"), list):
        base["settled_run_ids"] = []
    return base


def _load_state(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return _default_state()
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schema_version") != ALLOC_SCHEMA:
        raise ValueError(f"Malformed alloc_watch state: {path}")
    platforms = data.setdefault("platforms", {})
    for p in DEFAULT_PLATFORMS:
        platforms[p] = _normalize_entry(p, platforms.get(p) or {})
    for p in list(platforms):
        platforms[p] = _normalize_entry(p, platforms[p])
    data.setdefault("receipt_scan_truncated", False)
    return data


def _apply_auto_resets(state: dict[str, Any], now: datetime) -> bool:
    changed = False
    for entry in state["platforms"].values():
        if entry.get("unlimited"):
            continue
        reset_dt = _parse_utc(entry.get("reset_utc"))
        if reset_dt is not None and now >= reset_dt:
            entry["anchor_pct"] = 100.0
            entry["anchor_utc"] = now.replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")
            entry["anchor_source"] = "auto_reset"
            entry["reset_utc"] = None
            entry["runs_since_anchor"] = 0
            entry["throttled"] = False
            entry["throttled_utc"] = None
            entry["throttle_detail"] = None
            if entry.get("note") or entry.get("note_utc") or entry.get("note_expires_utc"):
                entry["note"] = ""
                entry["note_utc"] = None
                entry["note_expires_utc"] = None
            changed = True
            continue
        note_exp = _parse_utc(entry.get("note_expires_utc"))
        if entry.get("note") and note_exp is not None and now >= note_exp:
            entry["note"] = ""
            entry["note_utc"] = None
            entry["note_expires_utc"] = None
            changed = True
        elif entry.get("note") and entry.get("anchor_source") == "auto_reset":
            note_dt = _parse_utc(entry.get("note_utc"))
            anch_dt = _parse_utc(entry.get("anchor_utc"))
            if note_dt is None or (anch_dt is not None and note_dt <= anch_dt):
                entry["note"] = ""
                entry["note_utc"] = None
                entry["note_expires_utc"] = None
                changed = True
    return changed


def _scan_recent_receipts(root: Path, state: dict[str, Any], now: datetime) -> None:
    """Scan all local receipts within the 24h window (zero API calls, no 200-file truncation)."""
    rdir = runs_dir(root)
    counts_5h: dict[str, int] = {}
    counts_24h: dict[str, int] = {}
    cost_sum_24h: dict[str, float] = {}
    cost_reported_24h: dict[str, int] = {}
    cost_missing_24h: dict[str, int] = {}
    cutoff_epoch = (now - timedelta(hours=25)).timestamp()

    if rdir.is_dir():
        for rf in rdir.glob("*/receipt.json"):
            try:
                if rf.stat().st_mtime < cutoff_epoch:
                    continue
                rec = json.loads(rf.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(rec, dict) or rec.get("driver") == "mailbox_bridge":
                continue
            fam = rec.get("model_family")
            if not isinstance(fam, str) or not fam or fam == "unknown":
                continue
            try:
                plat = normalize_platform(fam)
                fin = _parse_utc(rec.get("finished_utc"))
            except (ValueError, TypeError):
                continue
            if fin is None:
                continue
            age_h = (now - fin).total_seconds() / 3600.0
            if age_h < 0:
                continue
            if age_h <= 24.0:
                counts_24h[plat] = counts_24h.get(plat, 0) + 1
                meta = rec.get("driver_meta") or {}
                c = meta.get("total_cost_usd") if isinstance(meta, dict) else None
                if isinstance(c, (int, float)) and not isinstance(c, bool):
                    cost_sum_24h[plat] = cost_sum_24h.get(plat, 0.0) + float(c)
                    cost_reported_24h[plat] = cost_reported_24h.get(plat, 0) + 1
                else:
                    cost_missing_24h[plat] = cost_missing_24h.get(plat, 0) + 1
            if age_h <= 5.0:
                counts_5h[plat] = counts_5h.get(plat, 0) + 1

    for plat, entry in state["platforms"].items():
        entry["runs_last_5h"] = counts_5h.get(plat, 0)
        entry["runs_last_24h"] = counts_24h.get(plat, 0)
        rep = cost_reported_24h.get(plat, 0)
        entry["cost_reported_runs_24h"] = rep
        entry["cost_missing_runs_24h"] = cost_missing_24h.get(plat, 0)
        entry["cost_usd_24h"] = round(cost_sum_24h.get(plat, 0.0), 6) if rep > 0 else None

    state["receipt_scan_truncated"] = False
    state["last_receipt_scan_utc"] = now.replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def evaluate_platform(entry: dict[str, Any], thresholds: dict[str, Any], now: datetime) -> dict[str, Any]:
    """Compute effective remaining % (accounting for settled + pending reservations) and status."""
    warn_pct = float(thresholds.get("warn_pct", DEFAULT_WARN_PCT))
    crit_pct = float(thresholds.get("critical_pct", DEFAULT_CRITICAL_PCT))
    pending_map = entry.get("pending_reservations") or {}
    pending_count = len(pending_map)
    pending_pct = sum(float(v.get("est_pct", 0.0)) for v in pending_map.values() if isinstance(v, dict))

    if entry.get("unlimited"):
        return {
            **entry,
            "pending_count": pending_count,
            "est_remaining_pct": 100.0,
            "status": "UNLIMITED",
            "stale_anchor": False,
        }

    anchor = entry.get("anchor_pct")
    pct_per_run = float(entry.get("pct_per_run_est", DEFAULT_PCT_PER_RUN))
    runs_since = int(entry.get("runs_since_anchor", 0))
    est: float | None = None
    if isinstance(anchor, (int, float)):
        est = max(0.0, min(100.0, float(anchor) - runs_since * pct_per_run - pending_pct))

    anchor_dt = _parse_utc(entry.get("anchor_utc"))
    stale = False
    if anchor_dt is not None and (now - anchor_dt).total_seconds() > 24 * 3600 and runs_since > 0:
        stale = True

    if entry.get("throttled") or (est is not None and est <= 0.0):
        status = "EXHAUSTED"
        if est is None:
            est = 0.0
    elif est is None:
        status = "UNKNOWN"
    elif est <= crit_pct:
        status = "CRITICAL"
    elif est <= warn_pct:
        status = "WARN"
    else:
        status = "OK"

    return {
        **entry,
        "pending_count": pending_count,
        "est_remaining_pct": round(est, 1) if est is not None else None,
        "status": status,
        "stale_anchor": stale,
    }


def _rank_healthy_platforms(evaluated: dict[str, dict[str, Any]], exclude: str | None = None) -> list[str]:
    order = {"OK": 0, "UNKNOWN": 1, "UNLIMITED": 2, "WARN": 3, "CRITICAL": 4, "EXHAUSTED": 5}
    candidates = [
        (order.get(info["status"], 9), -(info["est_remaining_pct"] if info["est_remaining_pct"] is not None else 50.0), plat)
        for plat, info in evaluated.items()
        if plat != exclude and info["status"] in ("OK", "UNKNOWN", "UNLIMITED", "WARN")
    ]
    candidates.sort()
    return [p for _, _, p in candidates]


def get_status(
    root: Path,
    *,
    refresh: bool = False,
    max_age_sec: int = DEFAULT_MAX_AGE_SEC,
    read_only: bool = False,
) -> dict[str, Any]:
    """Lock-safe status & TTL-cached receipt refresh (never overwrites intervening reservations).

    When ``read_only=True``, reads ``alloc_state.json`` and evaluates expired reset windows
    strictly in memory with zero ``file_lock`` acquisition and zero writes to disk.
    """
    path = alloc_state_path(root)
    now = datetime.now(UTC)

    if read_only:
        if path.is_symlink():
            raise ValueError(f"Refusing symlink alloc state: {path.name}")
        state = _load_state(path)
        _apply_auto_resets(state, now)
        if refresh:
            _scan_recent_receipts(root, state, now)
    elif path.parent.exists() or refresh:
        lock = path.with_suffix(".lock")
        with file_lock(lock):
            state = _load_state(path)
            last_scan = _parse_utc(state.get("last_receipt_scan_utc"))
            scan_due = refresh or last_scan is None or (now - last_scan).total_seconds() >= max_age_sec
            changed = _apply_auto_resets(state, now)
            if scan_due:
                _scan_recent_receipts(root, state, now)
                changed = True
            if changed and (path.is_file() or refresh):
                state["updated_utc"] = utc_now_str()
                atomic_write_json(path, state)
    else:
        state = _load_state(path)
        _apply_auto_resets(state, now)

    thresholds = state.get("thresholds") or {}
    evaluated = {p: evaluate_platform(entry, thresholds, now) for p, entry in sorted(state["platforms"].items())}
    alerts = [p for p, info in evaluated.items() if info["status"] in ("WARN", "CRITICAL", "EXHAUSTED")]
    return {
        "schema_version": ALLOC_SCHEMA,
        "status": "PASS",
        "action": "status",
        "path": str(path),
        "alerts": alerts,
        "receipt_scan_truncated": bool(state.get("receipt_scan_truncated", False)),
        "recommended_order": _rank_healthy_platforms(evaluated),
        "platforms": evaluated,
        "updated_utc": state.get("updated_utc"),
    }


def set_anchor(
    root: Path,
    *,
    platform: str,
    remaining_pct: float,
    reset_utc: str | None = None,
    reset_in_hours: float | None = None,
    window_hours: float | None = None,
    pct_per_run_est: float | None = None,
    note: str = "",
    clear_note: bool = False,
    source: str = "manual_ui",
) -> dict[str, Any]:
    plat = normalize_platform(platform)
    if not (0.0 <= remaining_pct <= 100.0):
        raise ValueError("remaining_pct must be between 0 and 100")
    if pct_per_run_est is not None and not 0 <= pct_per_run_est <= 100:
        raise ValueError("pct_per_run_est must be between 0 and 100")
    now = datetime.now(UTC)
    resolved_reset = reset_utc
    if reset_in_hours is not None:
        if reset_in_hours <= 0:
            raise ValueError("reset_in_hours must be > 0")
        resolved_reset = (now + timedelta(hours=reset_in_hours)).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")
    elif resolved_reset:
        _parse_utc(resolved_reset)

    path = alloc_state_path(root)
    lock = path.with_suffix(".lock")
    with file_lock(lock):
        state = _load_state(path)
        entry = state["platforms"].setdefault(plat, _default_platform_entry(plat))
        entry["unlimited"] = False if plat != "local_oss" else entry.get("unlimited", True)
        entry["anchor_pct"] = float(remaining_pct)
        entry["anchor_utc"] = utc_now_str()
        entry["anchor_source"] = source
        entry["runs_since_anchor"] = 0
        if resolved_reset is not None:
            entry["reset_utc"] = resolved_reset or None
        if window_hours is not None:
            entry["window_hours"] = float(window_hours)
        if pct_per_run_est is not None:
            entry["pct_per_run_est"] = float(pct_per_run_est)
        if clear_note:
            entry["note"] = ""
            entry["note_utc"] = None
            entry["note_expires_utc"] = None
        elif note:
            entry["note"] = note.strip()
            entry["note_utc"] = entry["anchor_utc"]
            entry["note_expires_utc"] = entry.get("reset_utc")
        entry["throttled"] = remaining_pct <= 0.0
        if remaining_pct > 0.0:
            entry["throttled_utc"] = None
            entry["throttle_detail"] = None
        state["updated_utc"] = utc_now_str()
        atomic_write_json(path, state)
        live_doc = _write_live_alloc_doc(root, state, now)
        evaluated = evaluate_platform(entry, state["thresholds"], now)
    return {
        "schema_version": ALLOC_SCHEMA,
        "status": "PASS",
        "action": "set",
        "path": str(path),
        "live_alloc_path": str(live_doc),
        "platform": evaluated,
    }


def _would_cross_floor(info: dict[str, Any], floor_pct: float) -> bool:
    if info.get("unlimited") or info.get("anchor_pct") is None:
        return False
    burn = float(info["pct_per_run_est"])
    pending = sum(r["est_pct"] for r in info["pending_reservations"].values())
    available = info["anchor_pct"] - info["runs_since_anchor"] * burn - pending
    return available <= floor_pct or available - burn < floor_pct


def reserve_run(
    root: Path,
    *,
    platform: str,
    run_id: str,
    floor_pct: float = DEFAULT_HARD_FLOOR_PCT,
    ignore_floor: bool = False,
) -> dict[str, Any]:
    """Atomically check capacity and reserve one estimated run under a single file_lock."""
    plat = normalize_platform(platform)
    now = datetime.now(UTC)
    path = alloc_state_path(root)
    lock = path.with_suffix(".lock")
    with file_lock(lock):
        state = _load_state(path)
        _apply_auto_resets(state, now)
        entry = state["platforms"].setdefault(plat, _default_platform_entry(plat))
        thresholds = state["thresholds"]
        evaluated_all = {p: evaluate_platform(e, thresholds, now) for p, e in sorted(state["platforms"].items())}
        info = evaluated_all[plat]
        fallbacks = _rank_healthy_platforms(evaluated_all, exclude=plat)
        est = info.get("est_remaining_pct")

        if not ignore_floor and (info["status"] == "EXHAUSTED" or _would_cross_floor(info, floor_pct)):
            return {
                "schema_version": ALLOC_SCHEMA,
                "action": "reserve",
                "platform": plat,
                "run_id": run_id,
                "decision": "BLOCK",
                "status": info["status"],
                "reserved": False,
                "reason": (
                    f"Platform {plat!r} allocation is {info['status']}"
                    + (f" (~{est:.1f}% available, protected floor {floor_pct:.1f}%)" if est is not None else "")
                    + (f"; resets {info['reset_utc']}" if info.get("reset_utc") else "")
                    + (f". Healthy fallbacks: {', '.join(fallbacks)}" if fallbacks else "")
                ),
                "info": info,
                "fallback_platforms": fallbacks,
            }

        est_pct = 0.0 if entry.get("unlimited") else float(entry.get("pct_per_run_est", DEFAULT_PCT_PER_RUN))
        if run_id not in entry["pending_reservations"] and run_id not in entry["settled_run_ids"]:
            entry["pending_reservations"][run_id] = {
                "reserved_utc": utc_now_str(),
                "est_pct": est_pct,
            }
            state["updated_utc"] = utc_now_str()
            atomic_write_json(path, state)
            _write_live_alloc_doc(root, state, now)
        after_info = evaluate_platform(entry, thresholds, now)
        decision = "WARN" if info["status"] in ("WARN", "CRITICAL", "EXHAUSTED") else "ALLOW"
        reason = f"Reserved 1 estimated run on {plat!r} (post-reserve ~{after_info['est_remaining_pct']}%)."
        return {
            "schema_version": ALLOC_SCHEMA,
            "action": "reserve",
            "platform": plat,
            "run_id": run_id,
            "decision": decision,
            "reserved": True,
            "reason": reason,
            "live_alloc_path": str(live_alloc_doc_path(root)),
            "info": after_info,
            "fallback_platforms": fallbacks,
        }


def release_reservation(root: Path, platform: str, run_id: str) -> bool:
    """Release a known unused reservation without charging a run."""
    path = alloc_state_path(root)
    with file_lock(path.with_suffix(".lock")):
        state = _load_state(path)
        entry = state["platforms"].get(normalize_platform(platform), {})
        removed = entry.get("pending_reservations", {}).pop(run_id, None) is not None
        if removed:
            state["updated_utc"] = utc_now_str()
            atomic_write_json(path, state)
            _write_live_alloc_doc(root, state, datetime.now(UTC))
        return removed


def settle_run(
    root: Path,
    *,
    platform: str,
    run_id: str,
    pending_only: bool = False,
    cost_usd: float | None = None,
    rate_limited: bool = False,
    detail: str = "",
    reset_in_hours: float | None = None,
) -> dict[str, Any]:
    """Idempotently settle a reserved (or direct) run_id at most once under file_lock."""
    plat = normalize_platform(platform)
    now = datetime.now(UTC)
    path = alloc_state_path(root)
    lock = path.with_suffix(".lock")
    with file_lock(lock):
        state = _load_state(path)
        _apply_auto_resets(state, now)
        entry = state["platforms"].setdefault(plat, _default_platform_entry(plat))
        if run_id in entry["settled_run_ids"] or (pending_only and run_id not in entry["pending_reservations"]):
            return {
                "schema_version": ALLOC_SCHEMA,
                "status": "PASS",
                "action": "settle",
                "run_id": run_id,
                "already_settled": True,
                "platform": evaluate_platform(entry, state["thresholds"], now),
            }

        entry["pending_reservations"].pop(run_id, None)
        entry["settled_run_ids"].append(run_id)
        if len(entry["settled_run_ids"]) > MAX_SETTLED_HISTORY:
            entry["settled_run_ids"] = entry["settled_run_ids"][-MAX_SETTLED_HISTORY:]

        entry["runs_since_anchor"] = int(entry.get("runs_since_anchor", 0)) + 1
        entry["runs_last_5h"] = int(entry.get("runs_last_5h", 0)) + 1
        entry["runs_last_24h"] = int(entry.get("runs_last_24h", 0)) + 1
        if cost_usd is not None:
            prev_cost = float(entry["cost_usd_24h"]) if isinstance(entry.get("cost_usd_24h"), (int, float)) else 0.0
            entry["cost_usd_24h"] = round(prev_cost + float(cost_usd), 6)
            entry["cost_reported_runs_24h"] = int(entry.get("cost_reported_runs_24h", 0)) + 1
        else:
            entry["cost_missing_runs_24h"] = int(entry.get("cost_missing_runs_24h", 0)) + 1
        entry["last_run_utc"] = utc_now_str()

        if rate_limited:
            entry["throttled"] = True
            entry["throttled_utc"] = utc_now_str()
            entry["throttle_detail"] = redact_clip(detail, 240, keep="head") if detail else "rate limit detected"
            entry["anchor_pct"] = 0.0
            entry["anchor_utc"] = utc_now_str()
            entry["anchor_source"] = "rate_limit_hit"
            if reset_in_hours and reset_in_hours > 0:
                entry["reset_utc"] = (now + timedelta(hours=reset_in_hours)).replace(microsecond=0).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                )
        state["updated_utc"] = utc_now_str()
        atomic_write_json(path, state)
        live_doc = _write_live_alloc_doc(root, state, now)
        evaluated = evaluate_platform(entry, state["thresholds"], now)
    return {
        "schema_version": ALLOC_SCHEMA,
        "status": "PASS",
        "action": "settle",
        "run_id": run_id,
        "already_settled": False,
        "live_alloc_path": str(live_doc),
        "platform": evaluated,
    }


def record_run(
    root: Path,
    *,
    platform: str,
    cost_usd: float | None = None,
    rate_limited: bool = False,
    detail: str = "",
    reset_in_hours: float | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    """Convenience wrapper settling a run with an auto-generated or explicit run_id."""
    import uuid

    rid = run_id or f"direct_{uuid.uuid4().hex[:12]}"
    res = settle_run(
        root,
        platform=platform,
        run_id=rid,
        cost_usd=cost_usd,
        rate_limited=rate_limited,
        detail=detail,
        reset_in_hours=reset_in_hours,
    )
    return {**res, "action": "record_run"}


def reset_platform(root: Path, *, platform: str) -> dict[str, Any]:
    return set_anchor(root, platform=platform, remaining_pct=100.0, reset_utc="", note="manual reset", source="manual_reset")


def preflight_check(
    root: Path,
    platform: str,
    *,
    floor_pct: float = DEFAULT_HARD_FLOOR_PCT,
) -> dict[str, Any]:
    """Read-only pre-flight quota check (use reserve_run for atomic admission)."""
    plat = normalize_platform(platform)
    st = get_status(root, refresh=False, max_age_sec=DEFAULT_MAX_AGE_SEC, read_only=True)
    platforms = st["platforms"]
    info = platforms.get(plat) or evaluate_platform(_default_platform_entry(plat), {}, datetime.now(UTC))
    fallbacks = _rank_healthy_platforms(platforms, exclude=plat)
    est = info.get("est_remaining_pct")
    if info["status"] == "EXHAUSTED" or _would_cross_floor(info, floor_pct):
        decision = "BLOCK"
        reason = (
            f"Platform {plat!r} allocation is {info['status']}"
            + (f" (~{est:.1f}% available, protected floor {floor_pct:.1f}%)" if est is not None else "")
            + (f"; resets {info['reset_utc']}" if info.get("reset_utc") else "")
            + (f". Healthy fallbacks: {', '.join(fallbacks)}" if fallbacks else "")
        )
    elif info["status"] in ("WARN", "CRITICAL"):
        decision = "WARN"
        reason = f"Platform {plat!r} allocation is {info['status']} (~{est:.1f}%)."
    else:
        decision = "ALLOW"
        reason = f"Platform {plat!r} allocation is {info['status']}."
    return {
        "schema_version": ALLOC_SCHEMA,
        "action": "check",
        "platform": plat,
        "decision": decision,
        "reason": reason,
        "info": info,
        "fallback_platforms": fallbacks,
    }


def pickup_alloc_summary(
    root: Path, *, brief: bool = False, read_only: bool = True
) -> dict[str, Any] | None:
    """Compact zero-bloat summary for seat_flag.py pickup."""
    path = alloc_state_path(root)
    if not path.is_file():
        return None
    st = get_status(root, refresh=False, max_age_sec=DEFAULT_MAX_AGE_SEC, read_only=read_only)
    alerts = st["alerts"]
    if brief and not alerts:
        return None
    parts: list[str] = []
    for plat, info in sorted(st["platforms"].items()):
        s = info["status"]
        if s == "UNLIMITED":
            parts.append(f"{plat}=LOCAL")
        elif info["est_remaining_pct"] is not None:
            reset_dt = _parse_utc(info.get("reset_utc"))  # a parsed time, never raw stored text
            rst = f",rst={reset_dt.strftime('%H:%M')}Z" if reset_dt is not None else ""
            parts.append(f"{plat}={s}(~{info['est_remaining_pct']:.0f}%{rst})")
        else:
            parts.append(f"{plat}={s}")
    return {
        "alerts": alerts,
        "summary_line": " ".join(parts),
        "recommended_order": st["recommended_order"],
        "live_alloc_path": str(live_alloc_doc_path(root)),
    }


def _emit(payload: dict[str, Any], as_json: bool, brief: bool = False, code: int = 0) -> int:
    if as_json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return code
    if payload.get("status") == "FAIL":
        print(f"[FAIL] {payload.get('error')}", file=sys.stderr)
        return code
    act = payload.get("action")
    if act == "status":
        parts = []
        for plat, info in sorted(payload["platforms"].items()):
            s = info["status"]
            if s == "UNLIMITED":
                parts.append(f"{plat}=LOCAL")
            elif info["est_remaining_pct"] is not None:
                parts.append(f"{plat}={s}(~{info['est_remaining_pct']:.0f}%)")
            else:
                parts.append(f"{plat}={s}")
        print("Alloc: " + " | ".join(parts))
        if not brief:
            for plat, info in sorted(payload["platforms"].items()):
                rst = f" reset={info['reset_utc']}" if info.get("reset_utc") else ""
                pend = f" pending={info['pending_count']}" if info.get("pending_count") else ""
                cost_s = f" cost24h=${info['cost_usd_24h']:.4f}" if info.get("cost_usd_24h") is not None else ""
                print(
                    f"  - {plat:10s} [{info['status']:9s}] est={info['est_remaining_pct']}% "
                    f"runs(5h/24h)={info['runs_last_5h']}/{info['runs_last_24h']}{pend}{cost_s}{rst}"
                )
            if payload.get("recommended_order"):
                print(f"  Route preference: {' > '.join(payload['recommended_order'])}")
    elif act == "snapshot":
        print(payload.get("markdown", ""))
    elif act in ("set", "record_run", "settle"):
        info = payload["platform"]
        print(f"[ALLOC {act.upper()}] {info['platform']}: {info['status']} (~{info['est_remaining_pct']}%)")
    elif act in ("check", "reserve"):
        print(f"[ALLOC {payload['decision']}] {payload['reason']}")
    return code


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Harmonizer per-platform Pro allocation monitor.")
    p.add_argument("--root", help="Workspace root containing projects.json")
    p.add_argument("--json", action="store_true")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--root", default=argparse.SUPPRESS)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    sub = p.add_subparsers(dest="cmd", required=True)

    ps = sub.add_parser("status", parents=[common], help="Show per-platform allocation status")
    ps.add_argument("--refresh", action="store_true", help="Force immediate receipt rescan")
    ps.add_argument("--read-only", action="store_true", help="Evaluate strictly in memory with zero locks or writes")
    ps.add_argument("--max-age", type=int, default=DEFAULT_MAX_AGE_SEC)
    ps.add_argument("--brief", action="store_true")

    pset = sub.add_parser("set", parents=[common], help="Anchor remaining allocation from a quick UI check")
    pset.add_argument("--platform", required=True, help="anthropic|openai|google|local_oss (or seat alias)")
    pset.add_argument("--remaining-pct", type=float, required=True)
    pset.add_argument("--reset-utc", help="ISO-8601 UTC reset timestamp")
    pset.add_argument("--reset-in-hours", type=float, help="Hours until window reset")
    pset.add_argument("--window-hours", type=float)
    pset.add_argument("--pct-per-run", type=float, help="Estimated percentage points consumed per run")
    pset.add_argument("--note", default="", help="Optional operator note (expires on window reset)")
    pset.add_argument("--clear-note", action="store_true", help="Clear any existing operator note")

    pr = sub.add_parser("record-run", parents=[common], help="Record a local run or rate-limit hit")
    pr.add_argument("--platform", required=True)
    pr.add_argument("--run-id")
    pr.add_argument("--cost-usd", type=float, default=None)
    pr.add_argument("--rate-limited", action="store_true")
    pr.add_argument("--detail", default="")
    pr.add_argument("--reset-in-hours", type=float)

    release = sub.add_parser("release", parents=[common], help="Release a confirmed unused reservation")
    release.add_argument("--platform", required=True)
    release.add_argument("--run-id", required=True)

    pc = sub.add_parser("check", parents=[common], help="Pre-flight check before launching a run or swarm")
    pc.add_argument("--platform", required=True)
    pc.add_argument("--floor-pct", type=float, default=DEFAULT_HARD_FLOOR_PCT)

    prst = sub.add_parser("reset", parents=[common], help="Restore full allocation and clear throttle")
    prst.add_argument("--platform", required=True)

    sub.add_parser("snapshot", parents=[common], help="Refresh and print audit_lane/LIVE_ALLOC.md")
    return p


def main(argv: list[str] | None = None) -> int:
    use_utf8_output()
    args = build_parser().parse_args(argv)
    root = discover_root(args.root)
    try:
        if args.cmd == "status":
            return _emit(
                get_status(root, refresh=args.refresh, max_age_sec=args.max_age, read_only=args.read_only),
                args.json,
                brief=args.brief,
            )
        if args.cmd == "set":
            return _emit(
                set_anchor(
                    root,
                    platform=args.platform,
                    remaining_pct=args.remaining_pct,
                    reset_utc=args.reset_utc,
                    reset_in_hours=args.reset_in_hours,
                    window_hours=args.window_hours,
                    pct_per_run_est=args.pct_per_run,
                    note=args.note,
                    clear_note=args.clear_note,
                ),
                args.json,
            )
        if args.cmd == "record-run":
            return _emit(
                record_run(
                    root,
                    platform=args.platform,
                    run_id=args.run_id,
                    cost_usd=args.cost_usd,
                    rate_limited=args.rate_limited,
                    detail=args.detail,
                    reset_in_hours=args.reset_in_hours,
                ),
                args.json,
            )
        if args.cmd == "release":
            removed = release_reservation(root, args.platform, args.run_id)
            return _emit({"action": "release", "status": "PASS", "released": removed}, args.json)
        if args.cmd == "check":
            res = preflight_check(root, args.platform, floor_pct=args.floor_pct)
            return _emit(res, args.json, code=4 if res["decision"] == "BLOCK" else 0)
        if args.cmd == "reset":
            return _emit(reset_platform(root, platform=args.platform), args.json)
        if args.cmd == "snapshot":
            return _emit(write_live_snapshot(root), args.json)
        raise ValueError(f"Unknown command: {args.cmd}")
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
        return _emit({"status": "FAIL", "error": str(exc)}, args.json, code=1)


if __name__ == "__main__":
    raise SystemExit(main())
