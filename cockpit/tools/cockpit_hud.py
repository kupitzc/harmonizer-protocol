#!/usr/bin/env python3
"""Live RGB Gaming-Spectrum AI Allocation & Campaign HUD for Human AI Cockpit.

Serves a zero-dependency, low-overhead loopback web dashboard (default
``http://127.0.0.1:8787``) visualizing:
  1. Frontier vendor allocations (Antigravity/Neon, Gemini App/Live,
     ChatGPT/Codex/Mira, Claude, and Local RTX/Ollama GPU with live VRAM)
     with inline 1-click ``alloc_watch.py`` calibration.
  2. Active campaigns, live seat flags across registered projects, active
     matrix freezes with TTL countdowns, and human drop-box (``hzm-inbox``) status.
  3. An expandable Beast Mode drawer monitoring all 11 free-compute sub-model
     vendors (armed status, 24h calls/tokens/429s, estimated relative daily
     headroom) plus publish-channel readiness LEDs.

Security & overhead guarantees:
- Loopback-only HTTP server (``127.0.0.1`` / ``localhost`` / ``::1``).
- Per-process CSRF token required on ``POST /api/anchor``.
- Never reads or exposes credential secrets.
- Cached probes + tab-visibility polling pause keep CPU <0.3% and GPU overhead ~0%.

Commands:
  python -B tools/cockpit_hud.py [--port 8787] [--no-browser]
  python -B tools/cockpit_hud.py --once [--json]
"""

from __future__ import annotations

import argparse
import collections
import ctypes
import hmac
import http.server
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import alloc_watch
import campaign_inbox
import cross_invoke
import free_swarm
import hzm_paths
import matrix_freeze
import publish_gate
import run_status

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8787
ALLOWED_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
HUD_APP_ID = "harmonizer_cockpit_hud"
ENV_INSTANCE_ID = "HZM_HUD_INSTANCE_ID"
ENV_SHUTDOWN_TOKEN = "HZM_HUD_SHUTDOWN_TOKEN"

# Estimated free daily request/call budget used strictly as a visual gauge denominator
# (honestly labeled as estimated daily free headroom in the UI).
FREE_DAILY_EST_CALLS: dict[str, int] = {
    "groq": 1000,
    "cerebras": 1000,
    "gemini": 1500,
    "openrouter": 50,
    "nvidia": 500,
    "cloudflare": 250,
    "huggingface": 200,
    "mistral": 300,
    "cohere": 33,
    "sambanova": 200,
    "ollama": 0,  # Unlimited local GPU
}

VENDOR_PALETTE: dict[str, dict[str, str]] = {
    "google": {"label": "NEON · Antigravity", "sub": "AGY Agent Pool (5h + Weekly)", "color": "#14f1d9", "badge": "AGY"},
    "gemini_app": {"label": "GEMINI · App & Live", "sub": "Separate Pool (Web / Mobile / Live)", "color": "#38bdf8", "badge": "LIVE"},
    "openai": {"label": "MIRA · ChatGPT / Codex", "sub": "OpenAI Pro / Codex Pool", "color": "#c084fc", "badge": "CODEX"},
    "anthropic": {"label": "CLAUDE · Code & Desktop", "sub": "Anthropic Pro / Max Pool", "color": "#d9533c", "badge": "CLAUDE"},
    "local_oss": {"label": "LOCAL · GPU / Ollama / Pip", "sub": "Zero-Cost Private Hardware", "color": "#22c55e", "badge": "LOCAL"},
}

FREE_VENDOR_COLORS: dict[str, str] = {
    "groq": "#ff6b2b",
    "cerebras": "#f43f8e",
    "gemini": "#0ea5e9",
    "openrouter": "#818cf8",
    "nvidia": "#84cc16",
    "cloudflare": "#f59e0b",
    "huggingface": "#facc15",
    "mistral": "#fb7185",
    "cohere": "#2dd4bf",
    "sambanova": "#a855f7",
    "ollama": "#22c55e",
}


class _CacheBox:
    """Simple TTL cache + tiny rolling telemetry ring buffer so polling stays near-zero CPU."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: dict[str, tuple[float, Any]] = {}
        self._history: collections.deque[dict[str, Any]] = collections.deque(maxlen=24)
        self._last_hist_ts: float = 0.0
        self._prev_cpu_times: tuple[int, int] | None = None

    def get_or_compute(self, key: str, ttl_sec: float, fn: Any) -> Any:
        now = time.monotonic()
        with self._lock:
            hit = self._items.get(key)
            if hit is not None and (now - hit[0]) < ttl_sec:
                return hit[1]
        val = fn()
        with self._lock:
            self._items[key] = (time.monotonic(), val)
        return val

    def record_sample(self, sample: dict[str, Any], min_interval_sec: float = 2.0) -> list[dict[str, Any]]:
        now = time.monotonic()
        with self._lock:
            if not self._history or (now - self._last_hist_ts) >= min_interval_sec:
                self._history.append(sample)
                self._last_hist_ts = now
            return list(self._history)

    def swap_cpu_times(self, current: tuple[int, int]) -> tuple[int, int] | None:
        with self._lock:
            prev = self._prev_cpu_times
            self._prev_cpu_times = current
            return prev


def _read_cpu_ticks() -> tuple[int, int] | None:
    """Return (idle_ticks, total_ticks) using native OS counters (zero subprocesses)."""
    if os.name == "nt":
        class _FILETIME(ctypes.Structure):
            _fields_ = [("dwLowDateTime", ctypes.c_uint32), ("dwHighDateTime", ctypes.c_uint32)]

        idle, kernel, user = _FILETIME(), _FILETIME(), _FILETIME()
        try:
            ok = ctypes.windll.kernel32.GetSystemTimes(
                ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)
            )
            if not ok:
                return None
            idle_i = (idle.dwHighDateTime << 32) | idle.dwLowDateTime
            kern_i = (kernel.dwHighDateTime << 32) | kernel.dwLowDateTime
            user_i = (user.dwHighDateTime << 32) | user.dwLowDateTime
            # On Windows, kernel time includes idle time.
            return (idle_i, kern_i + user_i)
        except (AttributeError, OSError):
            return None
    proc_stat = Path("/proc/stat")
    if proc_stat.is_file():
        try:
            first = proc_stat.read_text(encoding="utf-8").splitlines()[0]
            nums = [int(x) for x in first.split()[1:]]
            if len(nums) >= 4:
                idle_i = nums[3] + (nums[4] if len(nums) > 4 else 0)
                return (idle_i, sum(nums))
        except (OSError, ValueError, IndexError):
            return None
    return None


def _read_mem_info() -> dict[str, Any]:
    if os.name == "nt":
        class _MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_uint32),
                ("dwMemoryLoad", ctypes.c_uint32),
                ("ullTotalPhys", ctypes.c_uint64),
                ("ullAvailPhys", ctypes.c_uint64),
                ("ullTotalPageFile", ctypes.c_uint64),
                ("ullAvailPageFile", ctypes.c_uint64),
                ("ullTotalVirtual", ctypes.c_uint64),
                ("ullAvailVirtual", ctypes.c_uint64),
                ("ullAvailExtendedVirtual", ctypes.c_uint64),
            ]

        st = _MEMORYSTATUSEX()
        st.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
        try:
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
                total_gb = round(st.ullTotalPhys / (1024**3), 1)
                used_gb = round(max(0, st.ullTotalPhys - st.ullAvailPhys) / (1024**3), 1)
                return {
                    "mem_used_gb": used_gb,
                    "mem_total_gb": total_gb,
                    "mem_pct": float(st.dwMemoryLoad),
                }
        except (AttributeError, OSError):
            return {}
    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        try:
            vals: dict[str, int] = {}
            for line in meminfo.read_text(encoding="utf-8").splitlines():
                parts = line.split()
                if len(parts) >= 2 and parts[0].endswith(":"):
                    vals[parts[0][:-1]] = int(parts[1])
            tot_kb = vals.get("MemTotal", 0)
            avail_kb = vals.get("MemAvailable", vals.get("MemFree", 0))
            if tot_kb > 0:
                used_kb = max(0, tot_kb - avail_kb)
                return {
                    "mem_used_gb": round(used_kb / (1024**2), 1),
                    "mem_total_gb": round(tot_kb / (1024**2), 1),
                    "mem_pct": round(100.0 * used_kb / tot_kb, 1),
                }
        except (OSError, ValueError):
            return {}
    return {}


def _probe_system_cpu(cache: _CacheBox) -> dict[str, Any]:
    cores = os.cpu_count() or 1
    mem = _read_mem_info()
    t1 = _read_cpu_ticks()
    if t1 is None:
        return {"available": False, "cores": cores, **mem}
    prev = cache.swap_cpu_times(t1)
    if prev is None:
        time.sleep(0.03)
        t2 = _read_cpu_ticks()
        if t2 is None:
            return {"available": False, "cores": cores, **mem}
        prev = t1
        cache.swap_cpu_times(t2)
        t1 = t2
    d_idle = max(0, t1[0] - prev[0])
    d_total = max(0, t1[1] - prev[1])
    util_pct = round(100.0 * max(0.0, d_total - d_idle) / d_total, 1) if d_total > 0 else 0.0
    return {
        "available": True,
        "util_pct": min(100.0, max(0.0, util_pct)),
        "cores": cores,
        **mem,
    }


def _probe_nvidia_gpu() -> dict[str, Any]:
    smi = shutil.which("nvidia-smi")
    if not smi:
        return {"available": False}
    try:
        proc = subprocess.run(
            [
                smi,
                "--query-gpu=name,memory.used,memory.total,utilization.gpu,temperature.gpu",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return {"available": False}
        line = proc.stdout.strip().splitlines()[0]
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 5:
            return {"available": False}
        used = int(float(parts[1]))
        total = max(1, int(float(parts[2])))
        util = int(float(parts[3]))
        temp = int(float(parts[4]))
        return {
            "available": True,
            "name": parts[0],
            "vram_used_mib": used,
            "vram_total_mib": total,
            "vram_free_pct": round(100.0 * max(0, total - used) / total, 1),
            "vram_used_pct": round(100.0 * used / total, 1),
            "util_pct": util,
            "temp_c": temp,
        }
    except (OSError, ValueError, subprocess.SubprocessError):
        return {"available": False}


_MAX_LEAF_CHARS = 8000


def sanitize_payload(value: Any) -> Any:
    """The HUD's one outbound choke point: every JSON response (and --json output) passes through it.

    Every string leaf, keys included, is redacted and then clipped; a dict inside a list that still
    fails the final forbidden check after that is dropped whole.
    """
    if isinstance(value, str):
        return hzm_paths.redact_clip(value, _MAX_LEAF_CHARS, keep="head")
    if isinstance(value, dict):
        return {sanitize_payload(str(k)): sanitize_payload(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        out = []
        for item in value:
            clean = sanitize_payload(item)
            if isinstance(clean, dict):
                try:
                    hzm_paths.outbound_gate(clean, "HUD row")
                except ValueError:
                    continue
            out.append(clean)
        return out
    return value


def _gate_rows(rows: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    """Final outbound gate on HUD rows: a row whose serialized form fails the forbidden check is
    withheld whole (left out), so no field of it can reach the page."""
    out: list[dict[str, Any]] = []
    for row in rows:
        try:
            hzm_paths.outbound_gate(row, kind)
        except ValueError:
            continue
        out.append(row)
    return out


def _scan_seat_flags(root: Path, projects: dict | None = None) -> list[dict[str, Any]]:
    projects = projects if projects is not None else hzm_paths.load_projects_index(root)
    flags: list[dict[str, Any]] = []
    seen_files: set[Path] = set()

    def _collect_dir(seats_dir: Path, repo_id: str) -> None:
        if not seats_dir.is_dir():
            return
        for p in sorted(seats_dir.glob("*.json")):
            rp = p.resolve()
            if rp in seen_files or p.is_symlink():
                continue
            seen_files.add(rp)
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict) or not data.get("seat"):
                continue
            raw_depth = data.get("depth")
            depth_val = (
                raw_depth
                if isinstance(raw_depth, int)
                and not isinstance(raw_depth, bool)
                and 0 <= raw_depth <= 4
                else None
            )
            flags.append(
                {
                    "seat": str(data.get("seat")),
                    "repo_id": hzm_paths.outbound_repo_id(str(data.get("repo_id") or repo_id)),
                    "phase": str(data.get("phase") or "checkpoint"),
                    "mode": str(data.get("mode") or ""),
                    "role": str(data.get("role") or ""),
                    "depth": depth_val,
                    "task": hzm_paths.redact_clip(data.get("task") or data.get("last_action") or "", 140, keep="head"),
                    "knows_up_to": hzm_paths.redact_clip(data.get("knows_up_to") or "", 140, keep="head"),
                    "updated_utc": str(data.get("updated_utc") or ""),
                    "repo_head": str(data.get("repo_head") or ""),
                }
            )

    for pid, row in projects.items():
        vis = str(row.get("visibility") or "zone_only")
        if vis == "local_only":
            continue
        rpath = Path(str(row["path"]))
        if not rpath.is_dir():
            continue
        try:
            sdir, _ = hzm_paths.hzm_state_dir(root, pid, rpath, vis)
            _collect_dir(sdir / "seats", pid)
        except ValueError:
            continue

    # No fallback scan of zone seat-flag directories: a directory name is not evidence of visibility,
    # so only registered projects with a non-local effective visibility are read.

    phase_rank = {"active": 0, "blocked": 1, "checkpoint": 2, "stopped": 3}
    flags.sort(key=lambda x: (phase_rank.get(x["phase"], 4), -( _ts_epoch(x["updated_utc"]) )))
    return _gate_rows(flags[:28], "HUD seat row")


def _ts_epoch(iso: str) -> float:
    if not iso:
        return 0.0
    try:
        return datetime.fromisoformat(iso).timestamp()
    except ValueError:
        return 0.0


def _scan_live_calls(root: Path, recent_sec: float = 600.0) -> list[dict[str, Any]]:
    """Active or stale ``hzm call`` runs (scanned separately, never crowded out) plus ones finished in 10 minutes."""
    try:
        active = run_status.list_active_runs(root, include_stale=True)
        recent = run_status.list_runs(root, limit=8)
    except (OSError, ValueError):
        return []
    now = time.time()
    # Live calls always come first; stale and recently finished rows only fill what is left of the 8.
    keep: list[dict[str, Any]] = [r for r in active if r["active"]] + [r for r in active if not r["active"]]
    seen = {r["run_id"] for r in keep}
    for r in recent:
        if r["run_id"] in seen or r["active"]:
            continue
        fin = _ts_epoch(str(r.get("finished_utc") or "")) if r.get("finished_utc") else 0.0
        if fin and now - fin <= recent_sec:
            keep.append(r)
    # Counters only: the HUD never receives driver output, so it cannot display a leaked line.
    fields = ("run_id", "state", "active", "from_seat", "to_seat", "role", "elapsed_sec",
              "timeout_sec", "output_bytes", "output_lines", "last_output_utc", "error_kind", "finished_utc")
    return _gate_rows([{k: r.get(k) for k in fields} for r in keep[:8]], "HUD call row")


def _scan_active_freezes(root: Path) -> list[dict[str, Any]]:
    """Read active matrix freezes directly via ``matrix_freeze.load_leases``."""
    fdir = root / "audit_lane" / "matrix_freezes"
    now = datetime.now(UTC)
    try:
        active, _expired = matrix_freeze.load_leases(fdir, now)
    except (OSError, ValueError):
        return []
    leases: list[dict[str, Any]] = []
    for p, data in active:
        exp = matrix_freeze.parse_utc(str(data["expires_utc"]))
        scopes = [str(s) for s in data.get("scopes", [])]
        leases.append(
            {
                "lease_id": str(data.get("lease_id") or p.stem),
                "seat": str(data["seat"]),
                "scopes": scopes,
                "scope": ", ".join(scopes),
                "expires_utc": str(data["expires_utc"]),
                "ttl_min": round(max(0.0, (exp - now).total_seconds() / 60.0), 1),
            }
        )
    return leases


def _scan_campaigns(root: Path, projects: dict | None = None) -> dict[str, Any]:
    projects = projects if projects is not None else hzm_paths.load_projects_index(root)
    board_items: list[dict[str, Any]] = []
    for pid, row in projects.items():
        if row.get("visibility") == "local_only":
            continue
        rpath = Path(str(row["path"]))
        cdir = rpath / ".hzm" / "campaign"
        if not cdir.is_dir():
            continue
        for p in sorted(cdir.glob("*.json")):
            if p.is_symlink():
                continue
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            status = str(data.get("status") or "open").lower()
            if status in ("closed", "done", "archived", "completed"):
                continue
            board_items.append(
                {
                    "id": str(data.get("id") or p.stem),
                    "repo": hzm_paths.outbound_repo_id(pid),
                    "title": hzm_paths.redact_clip(data.get("title") or data.get("summary") or p.stem, 120, keep="head"),
                    "status": status,
                    "lane": str(data.get("lane") or "").strip().lower() or None,
                    "owner": str(data.get("owner") or data.get("seat") or data.get("claimed_by") or "open"),
                    "for_seat": str(data.get("for_seat") or "").strip().lower() or None,
                    "needs_review": bool(data.get("needs_review", False)),
                    "scopes": [hzm_paths.redact_clip(s, 80, keep="head") for s in (data.get("scopes") or [])[:4]],
                    "next_step": hzm_paths.redact_clip(data.get("next_step") or "", 140, keep="head"),
                    "blocked_on": hzm_paths.redact_clip(data.get("blocked_on") or "", 140, keep="head"),
                    "updated_utc": str(data.get("updated_utc") or ""),
                }
            )
    board_items.sort(key=lambda x: -_ts_epoch(x["updated_utc"]))

    # Optional manual at-home checklist (generic, skipped if absent or symlinked)
    at_home_items: list[dict[str, Any]] = []
    at_home_path = root / "human-project-management" / "AT_HOME_PLANS.md"
    if at_home_path.is_file() and not at_home_path.is_symlink():
        try:
            for idx, raw_ln in enumerate(
                at_home_path.read_text(encoding="utf-8", errors="replace").splitlines(), start=1
            ):
                m = re.match(r"^\s*-\s*\[\s\]\s+(.+)$", raw_ln)
                if not m:
                    continue
                clean_txt = re.sub(r"[*`]+", "", m.group(1)).strip()
                if clean_txt:
                    at_home_items.append(
                        {
                            "id": f"at-home-{idx}",
                            "title": hzm_paths.redact_clip(clean_txt, 120, keep="head"),
                            "source": "AT_HOME_PLANS.md",
                            "status": "manual",
                        }
                    )
                if len(at_home_items) >= 20:
                    break
        except OSError:
            pass

    # Also pull human-project-management hub projects & drop-box status (safe local read)
    hub_projects: list[dict[str, Any]] = []
    inbox_status: dict[str, Any] = {"state": "unconfigured", "pending_lines": 0, "directive_count": 0}
    hub = root / "human-project-management"
    if (hub / "routing.json").is_file():
        try:
            routing = campaign_inbox.load_routing(root, hub)
            for slug, cfg in (routing.get("projects") or {}).items():
                if isinstance(cfg, dict):
                    hub_projects.append(
                        {
                            "slug": slug,
                            "title": str(cfg.get("title") or slug),
                            "status": str(cfg.get("status") or "active"),
                            "visibility": str(cfg.get("visibility") or "private"),
                        }
                    )
            inbox_path = campaign_inbox.resolve_inbox_path(root, routing)
            if inbox_path.is_file():
                parsed = campaign_inbox.parse_inbox_text(inbox_path.read_text(encoding="utf-8-sig"), routing)
                st = campaign_inbox._load_state(hub)
                already = bool(parsed["has_content"] and st.get("last_dispatched_sha256") == parsed["content_sha256"])
                inbox_status = {
                    "state": "PENDING" if (parsed["has_content"] and not already) else "CLEAN",
                    "file": inbox_path.name,
                    "pending_lines": parsed["line_count"] if (parsed["has_content"] and not already) else 0,
                    "directive_count": len(parsed["directives"]) if (parsed["has_content"] and not already) else 0,
                    "last_dispatch_utc": st.get("last_dispatch_utc"),
                }
        except (OSError, ValueError):
            pass

    return {
        "board_items": _gate_rows(board_items[:60], "HUD board row"),
        "at_home_items": at_home_items,
        "hub_projects": hub_projects,
        "inbox": inbox_status,
    }


def _scan_free_swarm_usage(hours: float = 24.0) -> dict[str, dict[str, Any]]:
    state_dir = free_swarm.resolve_state_dir()
    log_path = state_dir / "usage.jsonl"
    cutoff = datetime.now(UTC) - timedelta(hours=hours)
    by_vendor: dict[str, dict[str, Any]] = {}
    if not log_path.is_file() or log_path.is_symlink():
        return by_vendor
    for line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
            ts = datetime.fromisoformat(str(rec.get("utc", "")))
        except ValueError:
            continue
        if ts < cutoff:
            continue
        vid = str(rec.get("vendor") or "unknown")
        bucket = by_vendor.setdefault(
            vid,
            {
                "ok": 0,
                "rate_limited": 0,
                "error": 0,
                "tokens": 0,
                "last_429_utc": "",
                "ratelimit": None,
                "ratelimit_utc": "",
            },
        )
        outcome = str(rec.get("outcome") or "error")
        if outcome == "ok":
            bucket["ok"] += 1
        elif outcome == "rate_limited":
            bucket["rate_limited"] += 1
            bucket["last_429_utc"] = str(rec.get("utc") or "")
        else:
            bucket["error"] += 1
        usage = rec.get("usage") if isinstance(rec.get("usage"), dict) else {}
        toks = usage.get("total_tokens")
        if isinstance(toks, int):
            bucket["tokens"] += toks
        rl = rec.get("ratelimit")
        if isinstance(rl, dict) and rl:
            bucket["ratelimit"] = rl
            bucket["ratelimit_utc"] = str(rec.get("utc") or "")
    return by_vendor


_BOUNDARY_LABELS: tuple[tuple[str, str], ...] = (
    ("npg-project", "NPG Matrix & Research"),
    ("harmonizer-protocol", "HZM Control Plane"),
    ("harmonizer-cockpit", "HZM Cockpit & HUD"),
    ("open-research-checks", "Open Research & Lean"),
    ("colinkupitz-site", "Public Site & Matrix"),
    ("harmonizer-lexicon", "HZM Lexicon"),
    ("midas", "MIDAS Engine"),
    ("digimira", "DigiMira Habitat"),
)


def _semantic_boundary_for_repo(repo_id: str) -> tuple[str, str]:
    low = (repo_id or "workspace").strip().lower()
    for prefix, label in _BOUNDARY_LABELS:
        if low == prefix or low.startswith(prefix):
            return prefix, label
    clean = low.replace("_", "-").strip("-") or "workspace"
    pretty = hzm_paths.redact_clip(" ".join(part.capitalize() for part in clean.split("-")), 28, keep="head")
    return clean, pretty


def _seat_signature_color(seat_name: str) -> str:
    low = (seat_name or "").strip().lower()
    if low.startswith(("neon", "agy")):
        return "#14f1d9"
    if low.startswith("gemini"):
        return "#38bdf8"
    if low.startswith(("mira", "codex", "openai")):
        return "#c084fc"
    if low.startswith("claude"):
        return "#d9533c"
    if low.startswith(("pip", "local", "ollama")):
        return "#22c55e"
    return "#f59e0b"


def _infer_incursion_depth(mode: str, role: str, phase: str, task: str) -> str:
    low_m = (mode or "").lower()
    low_r = (role or "").lower()
    low_t = (task or "").lower()
    if any(k in low_t for k in ("publish", "release", "zenodo", "doi", "push public")):
        return "D4"
    if "beast" in low_m or "campaign_multi_agent" in low_m or low_r in ("auditor", "orchestrator"):
        return "D3"
    if "do-it-right" in low_m or "audit_prep" in low_m or any(k in low_t for k in ("verify", "lean", "audit", "pytest")):
        return "D2"
    if phase == "active" or "gsd" in low_m or "fast_solo" in low_m:
        return "D1"
    return "D0"


def _scan_bus_interchange(root: Path, now: datetime, projects: dict | None = None) -> dict[str, Any]:
    """Count recent seat-to-seat bus messages via fast filename/mtime scan (zero body reads)."""
    cutoff_1h = now - timedelta(hours=1)
    cutoff_24h = now - timedelta(hours=24)
    msgs_1h = 0
    msgs_24h = 0
    pair_counts: dict[tuple[str, str], int] = {}
    channel_dirs: list[Path] = []
    seen_cdirs: set[Path] = set()

    def _add_channel_root(ch_root: Path) -> None:
        if not ch_root.is_dir() or ch_root.is_symlink():
            return
        for p in ch_root.iterdir():
            if not p.is_dir() or p.is_symlink():
                continue
            rp = p.resolve()
            if rp not in seen_cdirs:
                seen_cdirs.add(rp)
                channel_dirs.append(p)

    _add_channel_root(root / "audit_lane" / "global_channels")
    # Channel stores come only from registered projects whose effective visibility is not local-only;
    # directories are never discovered by name.
    try:
        projects = projects if projects is not None else hzm_paths.load_projects_index(root)
    except (OSError, ValueError):
        projects = {}
    for pid, row in projects.items():
        vis = str(row.get("visibility") or "zone_only")
        if vis == "local_only":
            continue
        rpath = Path(str(row["path"]))
        try:
            ch_root, _ = hzm_paths.channels_root(root, pid, rpath, vis)
        except (OSError, ValueError):
            continue
        _add_channel_root(ch_root)
    recent_files: list[tuple[float, str, Path]] = []
    for cdir in channel_dirs:
        cname = cdir.name
        for mp in cdir.glob("msg_*.json"):
            if mp.is_symlink():
                continue
            try:
                st_mtime = mp.stat().st_mtime
                mtime = datetime.fromtimestamp(st_mtime, tz=UTC)
            except OSError:
                continue
            if mtime < cutoff_24h:
                continue
            msgs_24h += 1
            recent_files.append((st_mtime, cname, mp))
            if mtime >= cutoff_1h:
                msgs_1h += 1
                parts = mp.stem.split("_")
                sender = parts[3].lower() if len(parts) >= 5 else ""
                if cname.startswith("inbox--"):
                    target = cname.split("inbox--", 1)[1].lower()
                    if sender and target and sender != target:
                        key = (sender, target)
                        pair_counts[key] = pair_counts.get(key, 0) + 1
                elif cname.startswith("dm--"):
                    peers = [x.lower() for x in cname[4:].split("--") if x]
                    if len(peers) == 2 and sender in peers:
                        other = peers[1] if peers[0] == sender else peers[0]
                        key = (sender, other)
                        pair_counts[key] = pair_counts.get(key, 0) + 1
    top_links = [
        {"from": a, "to": b, "count_1h": cnt}
        for (a, b), cnt in sorted(pair_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:8]
    ]
    # Read ONLY safe envelope headers (never message bodies) for top 12 newest 24h bus messages.
    recent_headers: list[dict[str, Any]] = []
    recent_files.sort(key=lambda t: -t[0])
    for st_mtime, cname, mp in recent_files[:12]:
        parts = mp.stem.split("_")
        fallback_from = parts[3].lower() if len(parts) >= 5 else "seat"
        fallback_utc = datetime.fromtimestamp(st_mtime, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        hdr: dict[str, Any] = {
            "id": hzm_paths.redact_clip(mp.stem, 40, keep="head"),
            "from": fallback_from,
            "channel": cname,
            "repo": "",
            "kind": "note",
            "priority": "normal",
            "subject": cname,
            "utc": fallback_utc,
        }
        try:
            raw = json.loads(mp.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                hdr["id"] = hzm_paths.redact_clip(raw.get("id") or mp.stem, 40, keep="head")
                hdr["from"] = hzm_paths.redact_clip(raw.get("from") or raw.get("sender") or fallback_from, 24, keep="head")
                hdr["channel"] = hzm_paths.redact_clip(raw.get("channel") or raw.get("to") or cname, 40, keep="head")
                hdr["repo"] = hzm_paths.outbound_repo_id(str(raw.get("repo_id") or raw.get("repo") or ""))[:32]
                hdr["kind"] = hzm_paths.redact_clip(raw.get("kind") or "note", 20, keep="head")
                hdr["priority"] = hzm_paths.redact_clip(raw.get("priority") or "normal", 12, keep="head")
                subj = str(raw.get("subject") or "").strip()
                if subj:
                    hdr["subject"] = hzm_paths.redact_clip(subj, 100, keep="head")
                if raw.get("utc") or raw.get("created_utc"):
                    hdr["utc"] = str(raw.get("utc") or raw.get("created_utc"))
        except (OSError, ValueError):
            pass
        recent_headers.append(hdr)
    return {
        "msgs_1h": msgs_1h,
        "msgs_24h": msgs_24h,
        "recent_links": top_links,
        "recent_headers": recent_headers,
    }


ORCHESTRATION_LANES = ("human_action", "human_directed_ai", "ai_only")
_AI_SEAT_PREFIXES = (
    "neon", "mira", "claude", "codex", "pip", "local", "gemini", "agy",
    "gpt", "ollama", "writer", "reviewer", "auditor", "builder", "helper", "bot", "agent",
)
_HUMAN_CUES = (
    "sign-off", "signoff", "human clearance", "human approval", "ready to send",
    "sign-in", "close is left", "decide whether", "decision needed", "needs approval",
)
_AI_INTERNAL_CUES = ("sweep-", "-dyadic", "ablation-wording", "handoff", "internal")


def _is_ai_seat_name(name: str, known_ai_seats: set[str]) -> bool:
    low = (name or "").strip().lower()
    if not low or low == "open":
        return False
    if low in known_ai_seats:
        return True
    return any(low == p or low.startswith((p + "-", p + "_")) for p in _AI_SEAT_PREFIXES)


def _classify_campaign_lane(item: dict[str, Any], known_ai_seats: set[str]) -> tuple[str, str]:
    """Classify a campaign item into the 3-lane orchestration triad `(lane, reason)`."""
    explicit = str(item.get("lane") or "").strip().lower()
    if explicit in ORCHESTRATION_LANES:
        return explicit, "explicit"

    human_env = (os.environ.get("HZM_HUMAN_SEAT") or "").strip().lower()
    for_seat = str(item.get("for_seat") or "").strip().lower()
    owner = str(item.get("owner") or "").strip().lower()
    status = str(item.get("status") or "").strip().lower()
    text_blob = " ".join(
        str(item.get(k) or "") for k in ("id", "title", "next_step", "blocked_on")
    ).lower()

    # Lane 1 (H1): explicit human seat, blocked items, or sign-off / external-send clearance
    if for_seat and (
        for_seat in ("human", "owner", "lead", human_env)
        or not _is_ai_seat_name(for_seat, known_ai_seats)
    ):
        return "human_action", f"for:{for_seat}"
    if status == "blocked":
        return "human_action", "blocked"
    if any(cue in text_blob for cue in _HUMAN_CUES):
        return "human_action", "clearance_or_send"

    # Lane 3 (A3): directly targeted to an AI seat, actively in-flight AI work, or internal AI sweeps
    if for_seat and _is_ai_seat_name(for_seat, known_ai_seats):
        return "ai_only", f"for_ai:{for_seat}"
    if status in ("in-progress", "in_progress", "claimed", "review-needed", "review_needed") and _is_ai_seat_name(owner, known_ai_seats):
        return "ai_only", f"ai_{status}"
    if any(cue in str(item.get("id") or "").lower() for cue in _AI_INTERNAL_CUES):
        return "ai_only", "ai_internal"

    # Lane 2 (H2): open AI-executable items awaiting human direction / go-ahead
    return "human_directed_ai", "awaiting_direction"


def format_triad_dense(triad: dict[str, Any]) -> str:
    """Render an ultra-dense plain-text 3-lane orchestration brief for AI seats & quick scans."""
    lanes = triad.get("lanes") or {}
    h1 = lanes.get("human_action") or {}
    h2 = lanes.get("human_directed_ai") or {}
    a3 = lanes.get("ai_only") or {}

    lines = [
        f"=== HZM ORCHESTRATION TRIAD ({triad.get('schema_version', 'v1')}) ===",
        f"[H1 HUMAN ACTION] {h1.get('count', 0)} items",
    ]
    for it in (h1.get("items") or [])[:12]:
        lines.append(f"  - [{it.get('kind', 'board')}:{it.get('status', 'open')}] {it.get('id')} ({it.get('repo') or it.get('source', 'hub')}): {it.get('title')}")
    if not (h1.get("items") or []):
        lines.append("  (none)")

    lines.append(f"[H2 AI EXECUTABLE · HUMAN DIRECTION/APPROVAL] {h2.get('count', 0)} items")
    for it in (h2.get("items") or [])[:12]:
        lines.append(f"  - [{it.get('status', 'open')}] {it.get('id')} ({it.get('repo')}): {it.get('title')}")
    if not (h2.get("items") or []):
        lines.append("  (none)")

    lines.append(
        f"[A3 AI-TO-AI ONLY] {a3.get('plan_count', 0)} plans | "
        f"{a3.get('active_seat_count', 0)}/{len(a3.get('seats') or [])} seats active | "
        f"{a3.get('freeze_count', 0)} locks | {a3.get('msgs_1h', 0)}/1h ({a3.get('msgs_24h', 0)}/24h) bus msgs"
    )
    for it in (a3.get("plans") or [])[:8]:
        who = it.get("for_seat") or it.get("owner") or "ai"
        lines.append(f"  * [plan:{it.get('status')}] {it.get('id')} ({who}): {it.get('title')}")
    for fz in (a3.get("freezes") or [])[:6]:
        ttl = f"{fz['ttl_min']}m" if fz.get("ttl_min") is not None else "locked"
        lines.append(f"  * [lock:{fz.get('seat')} {ttl}] {fz.get('scope')}")
    for msg in (a3.get("comms") or [])[:6]:
        lines.append(f"  * [bus:{msg.get('from')}->{msg.get('channel')} {msg.get('kind')}] {msg.get('subject')}")
    sh = a3.get("seat_health") or {}
    sh_seats = sh.get("seats") or {}
    if sh_seats:
        wake_bits = [f"{k}={v.get('state')}({v.get('active_driver')})" for k, v in sh_seats.items()]
        lines.append(f"  * [wake] {' | '.join(wake_bits)}")
    return hzm_paths.redact_secrets("\n".join(lines))  # CLI text output passes the same redaction


def _build_orchestration_triad(
    campaigns: dict[str, Any],
    seats: list[dict[str, Any]],
    freezes: list[dict[str, Any]],
    bus_stats: dict[str, Any],
    seat_health: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Assemble the canonical 3-lane dynamically collapsible project management triad."""
    known_ai_seats = {str(s.get("seat") or "").strip().lower() for s in seats if s.get("seat")}
    h1_items: list[dict[str, Any]] = []
    h2_items: list[dict[str, Any]] = []
    a3_plans: list[dict[str, Any]] = []

    # 1. Surface pending drop-box & blocked seats into Lane 1 (H1)
    inbox = campaigns.get("inbox") or {}
    if inbox.get("state") == "PENDING":
        h1_items.append(
            {
                "id": "inbox-pending",
                "kind": "inbox",
                "repo": "hub",
                "title": f"Drop-box pending: {inbox.get('file', 'inbox')} ({inbox.get('pending_lines', 0)} lines, {inbox.get('directive_count', 0)} directives)",
                "status": "pending",
                "owner": "human",
                "reason": "inbox_pending",
                "updated_utc": str(inbox.get("last_dispatch_utc") or ""),
            }
        )
    for s in seats:
        if s.get("phase") == "blocked":
            h1_items.append(
                {
                    "id": f"seat-blocked-{s.get('seat')}-{s.get('repo_id')}",
                    "kind": "seat_blocked",
                    "repo": hzm_paths.outbound_repo_id(str(s.get("repo_id") or "")),
                    "title": f"Blocked seat {s.get('seat')} @ {s.get('repo_id')}: {s.get('task') or s.get('knows_up_to') or 'needs unblock'}",
                    "status": "blocked",
                    "owner": str(s.get("seat") or ""),
                    "reason": "seat_blocked",
                    "updated_utc": str(s.get("updated_utc") or ""),
                }
            )

    # 2. Classify campaign board items across H1 / H2 / A3
    for raw in campaigns.get("board_items") or []:
        lane, reason = _classify_campaign_lane(raw, known_ai_seats)
        row = {**raw, "kind": "campaign", "lane": lane, "lane_reason": reason}
        if lane == "human_action":
            h1_items.append(row)
        elif lane == "ai_only":
            a3_plans.append(row)
        else:
            h2_items.append(row)

    # 3. Surface manual at-home checklist items & offline vendor integrations into Lane 1 (H1)
    for ah in campaigns.get("at_home_items") or []:
        h1_items.append(
            {
                "id": ah["id"],
                "kind": "at_home",
                "repo": "desk",
                "source": ah.get("source", "AT_HOME_PLANS.md"),
                "title": ah["title"],
                "status": "manual",
                "owner": "human",
                "reason": "at_home_checklist",
                "updated_utc": "",
            }
        )
    for seat_id, info in ((seat_health or {}).get("seats") or {}).items():
        if info.get("needs_human_recovery"):
            h1_items.append(
                {
                    "id": f"vendor-offline-{seat_id}",
                    "kind": "vendor_recovery",
                    "repo": str(info.get("vendor") or seat_id),
                    "title": f"Recover offline seat {seat_id} ({info.get('label', seat_id)})",
                    "next_step": str(info.get("human_recovery_hint") or ""),
                    "status": "offline",
                    "owner": "human",
                    "reason": "vendor_offline",
                    "updated_utc": str((seat_health or {}).get("utc") or ""),
                }
            )

    comms = list(bus_stats.get("recent_headers") or [])
    active_seats = sum(1 for s in seats if s.get("phase") == "active")
    triad: dict[str, Any] = {
        "schema_version": "harmonizer.orchestration_triad.v1",
        "lanes": {
            "human_action": {
                "code": "H1",
                "title": "ACTIVE HUMAN INTERVENTION REQUIRED",
                "default_collapsed": len(h1_items) == 0,
                "count": len(h1_items),
                "items": h1_items,
            },
            "human_directed_ai": {
                "code": "H2",
                "title": "AI EXECUTABLE · HUMAN DIRECTION & APPROVAL",
                "default_collapsed": len(h2_items) == 0,
                "count": len(h2_items),
                "items": h2_items,
                "hub_projects": list(campaigns.get("hub_projects") or []),
            },
            "ai_only": {
                "code": "A3",
                "title": "AI-TO-AI ONLY PLANS & COMMUNICATIONS",
                "default_collapsed": True,
                "count": len(a3_plans) + len(freezes) + len(comms),
                "plan_count": len(a3_plans),
                "freeze_count": len(freezes),
                "active_seat_count": active_seats,
                "seat_count": len(seats),
                "msgs_1h": int(bus_stats.get("msgs_1h") or 0),
                "msgs_24h": int(bus_stats.get("msgs_24h") or 0),
                "recent_links": list(bus_stats.get("recent_links") or []),
                "plans": a3_plans,
                "freezes": list(freezes),
                "seats": list(seats),
                "comms": comms,
                "seat_health": seat_health or {"seats": {}, "services": {}},
            },
        },
    }
    triad["dense_summary"] = format_triad_dense(triad)
    return triad


def _build_signal_graph(
    root: Path,
    seats: list[dict[str, Any]],
    freezes: list[dict[str, Any]],
    campaigns: dict[str, Any],
    free_cards: list[dict[str, Any]],
    bus_stats: dict[str, Any],
) -> dict[str, Any]:
    """Build 3-tier left->center->right living signal-flow knowledge graph for 60Hz HUD canvas."""
    now = datetime.now(UTC)

    def _recency_score(iso_utc: str, phase: str) -> float:
        if phase == "active":
            return 1.0
        if phase == "blocked":
            return 0.85
        try:
            dt = datetime.fromisoformat(iso_utc)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            age_min = max(0.0, (now - dt).total_seconds() / 60.0)
        except (ValueError, TypeError):
            return 0.2
        if age_min <= 15:
            return 0.78
        if age_min <= 60:
            return 0.55
        if age_min <= 360:
            return 0.35
        return 0.18

    by_seat: dict[str, dict[str, Any]] = {}
    for s in seats:
        sname = str(s.get("seat") or "").strip()
        if not sname:
            continue
        cur = by_seat.get(sname)
        score_new = _recency_score(str(s.get("updated_utc") or ""), str(s.get("phase") or ""))
        if cur is None or (s.get("phase") == "active" and cur.get("phase") != "active") or score_new > cur["_score"]:
            by_seat[sname] = {**s, "_score": score_new}

    boundaries: dict[str, dict[str, Any]] = {}

    def _ensure_boundary(bid: str, label: str) -> dict[str, Any]:
        if bid not in boundaries:
            boundaries[bid] = {
                "id": f"bnd:{bid}",
                "slug": bid,
                "label": label,
                "active_count": 0,
                "freeze_count": 0,
                "open_items": 0,
                "max_depth": "D0",
                "activity": 0.22,
                "color": "#38bdf8",
            }
        return boundaries[bid]

    depth_rank = {"D0": 0, "D1": 1, "D2": 2, "D3": 3, "D4": 4}
    agent_nodes: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []

    sorted_seats = sorted(
        by_seat.values(),
        key=lambda x: (x.get("phase") != "active", -x["_score"], x.get("seat", "")),
    )[:7]

    for s in sorted_seats:
        repo_id = hzm_paths.outbound_repo_id(str(s.get("repo_id") or "workspace"))
        bslug, blabel = _semantic_boundary_for_repo(repo_id)
        bnd = _ensure_boundary(bslug, blabel)
        phase = str(s.get("phase") or "idle")
        mode = str(s.get("mode") or "")
        role = str(s.get("role") or ("worker" if phase == "active" else "seat"))
        task = str(s.get("task") or s.get("knows_up_to") or "standby").strip()
        raw_depth = s.get("depth")
        if isinstance(raw_depth, int) and not isinstance(raw_depth, bool) and 0 <= raw_depth <= 4:
            depth = f"D{raw_depth}"
            depth_source = "explicit"
        else:
            depth = _infer_incursion_depth(mode, role, phase, task)
            depth_source = "inferred"
        act = round(float(s["_score"]), 2)
        col = _seat_signature_color(str(s.get("seat") or ""))

        if phase == "active":
            bnd["active_count"] += 1
        if depth_rank[depth] > depth_rank[bnd["max_depth"]]:
            bnd["max_depth"] = depth
        if act > bnd["activity"]:
            bnd["activity"] = act
            bnd["color"] = col

        aid = f"seat:{s['seat']}"
        agent_nodes.append(
            {
                "id": aid,
                "seat": str(s["seat"]),
                "role": role,
                "phase": phase,
                "depth": depth,
                "depth_source": depth_source,
                "repo_id": repo_id,
                "task": hzm_paths.redact_clip(task, 72, keep="head"),
                "color": col,
                "activity": act,
                "updated_utc": str(s.get("updated_utc") or ""),
            }
        )
        edges.append({"from": bnd["id"], "to": aid, "color": col, "intensity": act, "label": depth})

    for fr in freezes:
        sc = str(fr.get("scope") or "")
        bslug, blabel = (
            ("npg-project", "NPG Matrix & Research")
            if sc.startswith(("R", "NEW:"))
            else ("harmonizer-protocol", "HZM Control Plane")
        )
        bnd = _ensure_boundary(bslug, blabel)
        bnd["freeze_count"] += 1
        bnd["activity"] = max(bnd["activity"], 0.85)
    for it in (campaigns.get("board_items") or [])[:20]:
        bslug, blabel = _semantic_boundary_for_repo(str(it.get("repo") or "npg-project"))
        if bslug in boundaries or len(boundaries) < 5:
            bnd = _ensure_boundary(bslug, blabel)
            bnd["open_items"] += 1

    armed_free = [f for f in free_cards if f.get("ready")]
    free_calls = sum(int(f.get("calls_24h") or 0) for f in free_cards)
    if armed_free:
        fb = _ensure_boundary("free-swarm", f"Free Compute ({len(armed_free)}/{len(free_cards)})")
        fb["max_depth"] = "D2" if free_calls > 0 else "D1"
        fb["activity"] = round(min(1.0, 0.30 + 0.08 * min(free_calls, 8)), 2)
        fb["color"] = "#f59e0b"
        aid = "seat:free-swarm"
        agent_nodes.append(
            {
                "id": aid,
                "seat": "free-swarm",
                "role": "$0 workers",
                "phase": "active" if free_calls > 0 else "ready",
                "depth": "D1",
                "repo_id": "free-compute",
                "task": f"{len(armed_free)} armed vendors · {free_calls} calls (24h)",
                "color": "#f59e0b",
                "activity": fb["activity"],
                "updated_utc": hzm_paths.utc_now_str(),
            }
        )
        edges.append({"from": fb["id"], "to": aid, "color": "#f59e0b", "intensity": fb["activity"], "label": "D1"})

    boundary_list = sorted(
        boundaries.values(),
        key=lambda b: (-b["activity"], -b["active_count"], b["slug"]),
    )[:6]
    kept_b_ids = {b["id"] for b in boundary_list}
    root_edges = [
        {
            "from": "root:npg",
            "to": b["id"],
            "color": b["color"],
            "intensity": round(float(b["activity"]), 2),
            "label": b["max_depth"],
        }
        for b in boundary_list
    ]
    kept_agent_edges = [e for e in edges if e["from"] in kept_b_ids]
    kept_agent_ids = {e["to"] for e in kept_agent_edges}
    kept_agents = [a for a in agent_nodes if a["id"] in kept_agent_ids]

    max_depth = "D0"
    for b in boundary_list:
        if depth_rank[b["max_depth"]] > depth_rank[max_depth]:
            max_depth = b["max_depth"]

    root_activity = round(
        min(
            1.0,
            0.25
            + 0.15 * sum(1 for a in kept_agents if a["phase"] == "active")
            + 0.04 * min(int(bus_stats.get("msgs_1h") or 0), 10),
        ),
        2,
    )

    return {
        "root": {
            "id": "root:npg",
            "label": "NPG PROJECT",
            "sublabel": f"{root.name} · {len(boundary_list)} boundaries · {bus_stats.get('msgs_1h', 0)} msgs/1h",
            "depth": max_depth,
            "activity": root_activity,
            "color": "#14f1d9",
        },
        "boundaries": boundary_list,
        "agents": kept_agents,
        "edges": root_edges + kept_agent_edges,
        "interchange": {
            "msgs_1h": int(bus_stats.get("msgs_1h") or 0),
            "msgs_24h": int(bus_stats.get("msgs_24h") or 0),
            "recent_links": bus_stats.get("recent_links") or [],
            "active_depth_max": max_depth,
            "free_calls_24h": free_calls,
        },
    }


def _read_alloc_status_readonly(root: Path) -> dict[str, Any]:
    """Read alloc_watch status without mutating disk state on 3-second HUD polls."""
    try:
        return alloc_watch.get_status(root, refresh=False, read_only=True)
    except TypeError:
        return alloc_watch.get_status(root, refresh=False)


class _OnceSnapshot:
    """Reads projects.json at most once, on first use (cached scans never trigger a read)."""

    def __init__(self, root: Path) -> None:
        self._root = root
        self._snap: Any = None

    def get(self) -> Any:
        if self._snap is None:
            try:
                self._snap = hzm_paths.load_projects_index(self._root)
            except (OSError, ValueError, TypeError):
                self._snap = {}  # unreadable or malformed registry: nothing project-scoped is shown
        return self._snap


def collect_telemetry(root: Path, cache: _CacheBox | None = None) -> dict[str, Any]:
    """Assemble full real-time cockpit state (zero secrets, zero fabricated metrics)."""
    c = cache or _CacheBox()
    now_utc = hzm_paths.utc_now_str()

    # 1. Frontier alloc status via alloc_watch (strictly read-only on polling path)
    alloc_raw = _read_alloc_status_readonly(root)
    platforms_raw = alloc_raw.get("platforms") or {}

    # 2. Live CPU & GPU telemetry (cached 2.5s; zero-dep native CPU + nvidia-smi)
    cpu = c.get_or_compute("cpu", 2.5, lambda: _probe_system_cpu(c))
    gpu = c.get_or_compute("gpu", 2.5, _probe_nvidia_gpu)
    hw_history = c.record_sample(
        {
            "cpu_pct": cpu.get("util_pct") if cpu.get("available") else None,
            "gpu_pct": gpu.get("util_pct") if gpu.get("available") else None,
            "vram_pct": gpu.get("vram_used_pct") if gpu.get("available") else None,
        },
        min_interval_sec=2.0,
    )

    # 3. Seat flags, freezes & campaigns (cached 5s to keep 3s HUD polls low-mass)
    registry = _OnceSnapshot(root)  # one registry read per telemetry collection, shared by every scan
    seats = c.get_or_compute("seat_flags", 5.0, lambda: _scan_seat_flags(root, registry.get()))
    freezes = c.get_or_compute("active_freezes", 5.0, lambda: _scan_active_freezes(root))
    campaigns = c.get_or_compute("campaigns", 5.0, lambda: _scan_campaigns(root, registry.get()))
    live_calls = c.get_or_compute("live_calls", 3.0, lambda: _scan_live_calls(root))

    active_by_family: dict[str, int] = {}
    for s in seats:
        if s["phase"] == "active":
            fam = alloc_watch.normalize_platform(s["seat"])
            active_by_family[fam] = active_by_family.get(fam, 0) + 1

    frontier_cards: list[dict[str, Any]] = []
    for pid in ("google", "gemini_app", "openai", "anthropic", "local_oss"):
        meta = VENDOR_PALETTE[pid]
        info = platforms_raw.get(pid) or alloc_watch.evaluate_platform(
            alloc_watch._default_platform_entry(pid), {}, datetime.now(UTC)
        )
        est = info.get("est_remaining_pct")
        if pid == "local_oss":
            pct_val = gpu["vram_free_pct"] if gpu.get("available") else 100.0
            status = "LOCAL"
            anchored = True
        else:
            pct_val = float(est) if isinstance(est, (int, float)) else None
            status = str(info.get("status") or "UNKNOWN")
            anchored = info.get("anchor_pct") is not None

        frontier_cards.append(
            {
                "platform": pid,
                "label": meta["label"],
                "subtitle": meta["sub"],
                "badge": meta["badge"],
                "color": meta["color"],
                "status": status,
                "anchored": anchored,
                "est_remaining_pct": round(pct_val, 1) if pct_val is not None else None,
                "anchor_pct": info.get("anchor_pct"),
                "anchor_utc": info.get("anchor_utc"),
                "reset_utc": info.get("reset_utc"),
                "runs_last_5h": int(info.get("runs_last_5h") or 0),
                "runs_last_24h": int(info.get("runs_last_24h") or 0),
                "pct_per_run_est": float(info.get("pct_per_run_est") or 0.0),
                "throttled": bool(info.get("throttled", False)),
                "note": str(info.get("note") or ""),
                "active_seats": active_by_family.get(pid, 0),
                "gpu": gpu if pid == "local_oss" else None,
            }
        )

    # 4. Free-compute sub-model swarm pool (cached probe 12s + live usage.jsonl)
    def _probe_free() -> list[dict[str, Any]]:
        try:
            vault = free_swarm.resolve_vault_dir(root)
        except ValueError:
            vault = Path.home() / ".config" / "hzm-auth"
        out: list[dict[str, Any]] = []
        for spec in free_swarm.all_vendor_specs(vault):
            rv = free_swarm.resolve_vendor(spec.vendor_id, vault, probe_ollama=True)
            is_node = spec.vendor_id not in free_swarm.VENDOR_CATALOG
            out.append(
                {
                    "vendor": spec.vendor_id,
                    "display_name": spec.display_name,
                    "color": FREE_VENDOR_COLORS.get(spec.vendor_id, "#f59e0b" if is_node else "#38bdf8"),
                    "ready": rv.ready,
                    "is_community_node": is_node,
                    "hosting": spec.hosting,
                    "local_only_safe": spec.local_only_safe,
                    "data_policy": spec.data_policy,
                    "model": rv.select_model("default"),
                    "coder_model": rv.select_model("coder"),
                    "free_quota": spec.free_quota,
                    "installed_models": rv.installed_models,
                }
            )
        return out

    free_base = c.get_or_compute("free_vendors", 12.0, _probe_free)
    free_usage = c.get_or_compute("free_swarm_usage", 5.0, lambda: _scan_free_swarm_usage(24.0))
    free_cards: list[dict[str, Any]] = []
    total_free_calls_24h = 0
    total_free_tokens_24h = 0
    for item in free_base:
        vid = item["vendor"]
        u = free_usage.get(
            vid,
            {
                "ok": 0,
                "rate_limited": 0,
                "error": 0,
                "tokens": 0,
                "last_429_utc": "",
                "ratelimit": None,
                "ratelimit_utc": "",
            },
        )
        total_free_calls_24h += u["ok"]
        total_free_tokens_24h += u["tokens"]
        cap = FREE_DAILY_EST_CALLS.get(vid, 200)
        rl = u.get("ratelimit") if isinstance(u.get("ratelimit"), dict) else None
        quota_source = "est"
        if not item["ready"]:
            rel_pct = 0.0
            quota_source = "unarmed"
        elif cap <= 0:
            rel_pct = gpu["vram_free_pct"] if (vid == "ollama" and gpu.get("available")) else 100.0
            quota_source = "local"
        elif (
            rl
            and isinstance(rl.get("remaining_requests"), int)
            and isinstance(rl.get("limit_requests"), int)
            and rl["limit_requests"] > 0
        ):
            rel_pct = round(max(0.0, min(100.0, 100.0 * rl["remaining_requests"] / rl["limit_requests"])), 1)
            quota_source = "header"
        elif (
            rl
            and isinstance(rl.get("remaining_tokens"), int)
            and isinstance(rl.get("limit_tokens"), int)
            and rl["limit_tokens"] > 0
        ):
            rel_pct = round(max(0.0, min(100.0, 100.0 * rl["remaining_tokens"] / rl["limit_tokens"])), 1)
            quota_source = "header"
        else:
            rel_pct = round(max(0.0, 100.0 * (1.0 - (u["ok"] / cap))), 1)
        free_cards.append(
            {
                **item,
                "calls_24h": u["ok"],
                "rate_limits_24h": u["rate_limited"],
                "errors_24h": u["error"],
                "tokens_24h": u["tokens"],
                "last_429_utc": u["last_429_utc"],
                "est_daily_cap": cap,
                "est_remaining_pct": rel_pct,
                "quota_source": quota_source,
                "ratelimit": rl,
                "ratelimit_utc": u.get("ratelimit_utc") or "",
            }
        )

    # 5. Publish domains strip (cached 20s, offline probe only — zero network latency!)
    def _probe_pub() -> dict[str, Any]:
        try:
            vault = publish_gate.resolve_vault_dir(root)
            return publish_gate.probe_all_domains(vault, live=False)
        except (ValueError, OSError, subprocess.SubprocessError):
            return {"approval_mode": "unknown", "domains": []}

    pub_probe = c.get_or_compute("publish_probe", 20.0, _probe_pub)
    publish_rail = [
        {"domain": d["domain"], "status": d["status"], "shared": bool(d["shared_across_seats"])}
        for d in pub_probe.get("domains") or []
    ]

    beast_active = (
        any(s["phase"] == "active" and "beast" in s["mode"].lower() for s in seats)
        or sum(1 for s in seats if s["phase"] == "active") >= 2
        or total_free_calls_24h > 0
    )

    bus_stats = c.get_or_compute("bus_interchange", 5.0, lambda: _scan_bus_interchange(root, datetime.now(UTC), registry.get()))
    seat_health = c.get_or_compute(
        "seat_health",
        60.0,
        lambda: cross_invoke.probe_seat_health(root, include_services=True),
    )
    signal_graph = _build_signal_graph(root, seats, freezes, campaigns, free_cards, bus_stats)
    triad = _build_orchestration_triad(campaigns, seats, freezes, bus_stats, seat_health=seat_health)

    def _probe_goldwave() -> dict[str, Any]:
        gw_url = os.environ.get("HZM_GOLDWAVE_URL", "http://127.0.0.1:8788").rstrip("/")
        try:
            with urllib.request.urlopen(f"{gw_url}/api/status", timeout=0.15) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except (OSError, urllib.error.URLError, ValueError, TimeoutError):
            return {"online": False}

    goldwave_fabric = c.get_or_compute("goldwave_fabric", 5.0, _probe_goldwave)

    hint = alloc_watch.build_pro_conserve_hint(frontier_cards)
    pro_conserve = {
        "active": bool(hint),
        "threshold_pct": alloc_watch.PRO_CONSERVE_THRESHOLD_PCT,
        "low_seats": list(hint["low_seats"]) if hint else [],
        "tip": hint["tip"] if hint else "Prefer free_swarm --recall with verify_cmd for leaf work",
    }

    return {
        "utc": now_utc,
        "workspace_name": root.name,
        "beast_active": beast_active,
        "pro_conserve": pro_conserve,
        "active_seat_count": sum(1 for s in seats if s["phase"] == "active"),
        "blocked_seat_count": sum(1 for s in seats if s["phase"] == "blocked"),
        "frontier": frontier_cards,
        "free_swarm": {
            "armed_count": sum(1 for f in free_cards if f["ready"]),
            "total_count": len(free_cards),
            "calls_24h": total_free_calls_24h,
            "tokens_24h": total_free_tokens_24h,
            "vendors": free_cards,
        },
        "seats": seats,
        "live_calls": live_calls,
        "freezes": freezes,
        "campaigns": campaigns,
        "triad": triad,
        "seat_health": seat_health,
        "signal_graph": signal_graph,
        "goldwave_fabric": goldwave_fabric,
        "publish": {
            "approval_mode": pub_probe.get("approval_mode", "cooperative_hash"),
            "domains": publish_rail,
        },
        "gpu": gpu,
        "system": {
            "cpu": cpu,
            "gpu": gpu,
            "history": hw_history,
        },
        "alloc_files": {
            "markdown": str(alloc_watch.live_alloc_doc_path(root)),
            "json": str(hzm_paths.alloc_state_path(root)),
            "endpoint": "/api/alloc.md",
        },
    }


# ---------------------------------------------------------------------------
# Self-contained RGB Gaming-Spectrum HUD HTML (zero CDN dependencies!)
# ---------------------------------------------------------------------------

HUD_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>HARMONIZER // LIVE ALLOC HUD</title>
<style>
  :root {
    --bg: #06080f;
    --panel: rgba(13, 18, 32, 0.86);
    --panel-hi: rgba(20, 27, 48, 0.92);
    --border: rgba(148, 163, 184, 0.14);
    --text: #eef2ff;
    --muted: #8b9bb8;
    --teal: #14f1d9;
    --aqua: #38bdf8;
    --lavender: #c084fc;
    --rust: #d9533c;
    --emerald: #22c55e;
    --amber: #f59e0b;
    --mono: ui-monospace, "Cascadia Code", "JetBrains Mono", Consolas, monospace;
    --sans: "Segoe UI", system-ui, -apple-system, sans-serif;
  }
  * { box-sizing: border-box; }
  html, body {
    margin: 0; padding: 0; min-height: 100%;
    background:
      radial-gradient(900px 420px at 8% -5%, rgba(20, 241, 217, 0.11), transparent 60%),
      radial-gradient(850px 420px at 92% 0%, rgba(192, 132, 252, 0.11), transparent 60%),
      radial-gradient(700px 380px at 50% 105%, rgba(217, 83, 60, 0.10), transparent 60%),
      var(--bg);
    color: var(--text);
    font-family: var(--sans);
    -webkit-font-smoothing: antialiased;
  }
  .rgb-bar {
    height: 3px; width: 100%;
    background: linear-gradient(90deg, var(--teal), var(--aqua), var(--lavender), var(--rust), #ff6b2b, var(--emerald), var(--teal));
    background-size: 300% 100%;
    animation: rgbFlow 9s linear infinite;
  }
  body.stealth .rgb-bar { animation: none; opacity: 0.45; }
  @keyframes rgbFlow { 0% { background-position: 0% 50%; } 100% { background-position: 300% 50%; } }

  .wrap { max-width: 1620px; margin: 0 auto; padding: 14px 18px 28px; }

  /* Left-Side Hardware Telemetry Dock + Main Cockpit Shell */
  .hud-shell {
    display: grid; grid-template-columns: 186px minmax(0, 1fr); gap: 14px; align-items: start;
  }
  .hud-main { min-width: 0; }
  .sys-rail {
    position: sticky; top: 12px; display: flex; flex-direction: column; gap: 10px; min-width: 0;
  }
  @media (max-width: 980px) {
    .hud-shell { grid-template-columns: minmax(0, 1fr); }
    .sys-rail { position: static; display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; }
  }
  .hw-card {
    position: relative; overflow: hidden; border-radius: 13px; padding: 11px 12px;
    background: var(--panel); border: 1px solid var(--border);
    border-left: 3px solid var(--hw-accent, var(--aqua));
    min-width: 0;
  }
  .hw-head {
    display: flex; align-items: baseline; justify-content: space-between; gap: 6px;
    font-family: var(--mono); font-size: 10px; letter-spacing: 0.09em; color: var(--muted);
  }
  .hw-pct {
    font-family: var(--mono); font-size: 20px; font-weight: 800; line-height: 1.15;
    color: var(--hw-accent, var(--aqua)); margin: 4px 0 4px;
    text-shadow: 0 0 12px color-mix(in srgb, var(--hw-accent, var(--aqua)) 45%, transparent);
  }
  .hw-spark { width: 100%; height: 34px; display: block; margin: 2px 0 6px; }
  .hw-bar { height: 5px; border-radius: 99px; background: rgba(148,163,184,0.14); overflow: hidden; margin: 5px 0 4px; }
  .hw-bar-fill { height: 100%; border-radius: 99px; background: var(--hw-accent); box-shadow: 0 0 8px var(--hw-accent); transition: width 0.4s ease; }
  .hw-sub { font-family: var(--mono); font-size: 9.5px; color: var(--muted); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .hw-foot { font-family: var(--mono); font-size: 9px; color: rgba(139,155,184,0.65); text-align: center; letter-spacing: 0.06em; }
  @media (max-width: 980px) { .hw-foot { display: none; } }

  /* Top Command Header */
  .topbar {
    display: flex; align-items: center; justify-content: space-between; gap: 14px; flex-wrap: wrap;
    padding: 12px 16px; border-radius: 14px;
    background: var(--panel); border: 1px solid var(--border);
    box-shadow: 0 0 32px rgba(20, 241, 217, 0.06);
    margin-bottom: 14px;
  }
  .brand { display: flex; align-items: center; gap: 12px; }
  .pulse-dot {
    width: 11px; height: 11px; border-radius: 50%; background: var(--teal);
    box-shadow: 0 0 12px var(--teal), 0 0 24px rgba(20, 241, 217, 0.6);
    animation: pulse 2.2s ease-in-out infinite;
  }
  @keyframes pulse { 0%, 100% { opacity: 1; transform: scale(1); } 50% { opacity: 0.45; transform: scale(0.85); } }
  .title { font-family: var(--mono); font-size: 15px; font-weight: 700; letter-spacing: 0.12em; }
  .title span { color: var(--teal); }
  .meta-line { font-family: var(--mono); font-size: 11px; color: var(--muted); margin-top: 2px; }
  .controls { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  .pill {
    font-family: var(--mono); font-size: 11px; padding: 5px 10px; border-radius: 999px;
    border: 1px solid var(--border); background: rgba(255,255,255,0.03); color: var(--text);
    display: inline-flex; align-items: center; gap: 6px;
  }
  .pill.live { border-color: rgba(20, 241, 217, 0.45); color: var(--teal); }
  .pill.warn { border-color: rgba(245, 158, 11, 0.5); color: var(--amber); }
  button.btn {
    font-family: var(--mono); font-size: 11px; padding: 6px 11px; border-radius: 8px;
    border: 1px solid rgba(255,255,255,0.14); background: rgba(255,255,255,0.05);
    color: var(--text); cursor: pointer; transition: border-color 0.15s, background 0.15s, transform 0.1s;
  }
  button.btn:hover { background: rgba(255,255,255,0.10); border-color: var(--teal); }
  button.btn:active { transform: translateY(1px); }

  /* Section Headers */
  .sec-head {
    display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 6px;
    margin: 14px 2px 9px; font-family: var(--mono); font-size: 11px;
    letter-spacing: 0.12em; color: var(--muted); text-transform: uppercase;
  }

  /* Frontier Hero Grid */
  .frontier-grid {
    display: grid; grid-template-columns: repeat(5, minmax(0, 1fr)); gap: 12px;
  }
  @media (max-width: 1220px) { .frontier-grid { grid-template-columns: repeat(3, minmax(0, 1fr)); } }
  @media (max-width: 760px)  { .frontier-grid { grid-template-columns: repeat(1, minmax(0, 1fr)); } }

  .vcard {
    position: relative; overflow: hidden; border-radius: 14px; padding: 14px;
    background: var(--panel); border: 1px solid var(--border);
    transition: transform 0.18s ease, border-color 0.18s ease, box-shadow 0.18s ease;
  }
  .vcard::before {
    content: ""; position: absolute; inset: 0 0 auto 0; height: 2px;
    background: var(--accent, var(--teal));
    box-shadow: 0 0 14px var(--accent, var(--teal));
  }
  .vcard:hover {
    transform: translateY(-2px);
    border-color: color-mix(in srgb, var(--accent) 55%, transparent);
    box-shadow: 0 10px 28px rgba(0,0,0,0.45), 0 0 20px color-mix(in srgb, var(--accent) 16%, transparent);
  }
  .vcard-top { display: flex; justify-content: space-between; align-items: flex-start; gap: 8px; }
  .vname { font-size: 13px; font-weight: 700; letter-spacing: 0.02em; }
  .vsub { font-size: 10.5px; color: var(--muted); margin-top: 2px; }
  .vbadge {
    font-family: var(--mono); font-size: 10px; font-weight: 700; padding: 3px 7px; border-radius: 6px;
    color: var(--accent); border: 1px solid color-mix(in srgb, var(--accent) 45%, transparent);
    background: color-mix(in srgb, var(--accent) 12%, transparent);
    white-space: nowrap;
  }

  .gauge-row { display: flex; align-items: center; gap: 12px; margin: 12px 0 10px; }
  .ring-wrap { position: relative; width: 76px; height: 76px; flex-shrink: 0; }
  .ring-wrap svg { transform: rotate(-90deg); width: 76px; height: 76px; }
  .ring-bg { fill: none; stroke: rgba(148,163,184,0.14); stroke-width: 7; }
  .ring-fg {
    fill: none; stroke: var(--accent); stroke-width: 7; stroke-linecap: round;
    filter: drop-shadow(0 0 6px var(--accent));
    transition: stroke-dashoffset 0.55s ease;
  }
  .ring-val {
    position: absolute; inset: 0; display: flex; flex-direction: column;
    align-items: center; justify-content: center; font-family: var(--mono);
  }
  .ring-num { font-size: 16px; font-weight: 800; line-height: 1; }
  .ring-lbl { font-size: 9px; color: var(--muted); margin-top: 3px; letter-spacing: 0.06em; }

  .vstats { flex: 1; font-family: var(--mono); font-size: 11px; line-height: 1.55; color: var(--muted); }
  .vstats b { color: var(--text); font-weight: 600; }
  .status-chip {
    display: inline-block; font-size: 9.5px; font-weight: 700; padding: 1px 6px; border-radius: 4px;
    letter-spacing: 0.06em;
  }
  .st-OK, .st-LOCAL { background: rgba(34,197,94,0.16); color: #4ade80; }
  .st-WARN { background: rgba(245,158,11,0.18); color: #fbbf24; }
  .st-CRITICAL, .st-EXHAUSTED { background: rgba(239,68,68,0.22); color: #f87171; }
  .st-UNKNOWN { background: rgba(148,163,184,0.15); color: #cbd5e1; }

  .vcard-foot {
    display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 6px;
    padding-top: 8px; border-top: 1px solid rgba(148,163,184,0.10);
    font-family: var(--mono); font-size: 10px; color: var(--muted);
  }
  .quick-cal {
    display: flex; align-items: center; gap: 4px; flex-wrap: wrap;
    margin-bottom: 8px;
  }
  .qpill {
    font-family: var(--mono); font-size: 9.5px; font-weight: 700; padding: 2px 6px; border-radius: 5px;
    border: 1px solid rgba(148,163,184,0.22); background: rgba(255,255,255,0.04);
    color: var(--muted); cursor: pointer; transition: border-color 0.12s, color 0.12s, background 0.12s;
  }
  .qpill:hover {
    color: var(--text);
    border-color: color-mix(in srgb, var(--accent) 60%, transparent);
    background: color-mix(in srgb, var(--accent) 16%, transparent);
  }
  .cal-btn {
    font-family: var(--mono); font-size: 10px; padding: 3px 8px; border-radius: 6px;
    border: 1px solid color-mix(in srgb, var(--accent) 45%, transparent);
    background: color-mix(in srgb, var(--accent) 10%, transparent);
    color: var(--text); cursor: pointer;
  }
  .cal-btn:hover { background: color-mix(in srgb, var(--accent) 24%, transparent); }

  /* Dynamically Collapsible 3-Lane Project Management Triad */
  .triad-stack { display: flex; flex-direction: column; gap: 10px; margin-top: 14px; }
  .triad-human-grid {
    display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); gap: 12px; align-items: start;
  }
  @media (max-width: 980px) { .triad-human-grid { grid-template-columns: minmax(0, 1fr); } }

  .triad-pane {
    min-width: 0; overflow: hidden; border-radius: 14px;
    background: var(--panel); border: 1px solid var(--border);
    transition: border-color 0.2s ease, box-shadow 0.2s ease;
  }
  .triad-pane.lane-h1 { border-color: rgba(245, 158, 11, 0.34); box-shadow: 0 0 22px rgba(245, 158, 11, 0.06); }
  .triad-pane.lane-h2 { border-color: rgba(20, 241, 217, 0.28); }
  .triad-pane.lane-a3 { border-color: rgba(192, 132, 252, 0.22); }
  .triad-pane.collapsed .triad-body { display: none; }

  .triad-toggle {
    width: 100%; border: 0; cursor: pointer; text-align: left; color: var(--text);
    background: rgba(255, 255, 255, 0.025); padding: 11px 14px;
    display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap;
    font-family: var(--mono); font-size: 11.5px; font-weight: 700; letter-spacing: 0.07em;
  }
  .triad-toggle:hover { filter: brightness(1.16); }
  .triad-pane.lane-h1 .triad-toggle { background: linear-gradient(90deg, rgba(245,158,11,0.12), rgba(239,68,68,0.06)); }
  .triad-pane.lane-h2 .triad-toggle { background: linear-gradient(90deg, rgba(20,241,217,0.10), rgba(56,189,248,0.05)); }
  .triad-pane.lane-a3 .triad-toggle {
    padding: 8px 14px; font-size: 10.5px; color: var(--muted);
    background: linear-gradient(90deg, rgba(192,132,252,0.07), rgba(148,163,184,0.04));
  }
  .triad-pane.lane-a3:not(.collapsed) .triad-toggle { color: var(--text); }
  .triad-code {
    display: inline-block; padding: 1px 6px; border-radius: 5px; margin-right: 6px; font-size: 10px;
    background: rgba(255,255,255,0.08); border: 1px solid rgba(255,255,255,0.12);
  }
  .triad-meta { font-size: 10.5px; color: var(--muted); display: inline-flex; align-items: center; gap: 8px; }
  .triad-body { padding: 10px 14px 12px; border-top: 1px solid var(--border); }

  .a3-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 10px; }
  @media (max-width: 1100px) { .a3-grid { grid-template-columns: minmax(0, 1fr); } }
  .a3-col {
    min-width: 0; border-radius: 10px; padding: 10px 11px;
    background: rgba(255,255,255,0.02); border: 1px solid rgba(148,163,184,0.1);
  }
  .a3-subhead {
    display: flex; justify-content: space-between; align-items: center; gap: 6px;
    margin-bottom: 8px; font-family: var(--mono); font-size: 10.5px; font-weight: 700;
    letter-spacing: 0.07em; color: var(--muted);
  }
  .list-scroll { max-height: 290px; overflow-y: auto; padding-right: 4px; }
  .list-scroll.dense { max-height: 220px; }
  .list-scroll::-webkit-scrollbar { width: 5px; }
  .list-scroll::-webkit-scrollbar-thumb { background: rgba(148,163,184,0.22); border-radius: 4px; }

  .row-item {
    display: flex; align-items: flex-start; justify-content: space-between; gap: 10px;
    padding: 8px 10px; margin-bottom: 6px; border-radius: 9px;
    background: rgba(255,255,255,0.025); border: 1px solid rgba(148,163,184,0.09);
    border-left: 3px solid var(--row-accent, var(--teal));
  }
  .row-main { min-width: 0; flex: 1; }
  .row-title { font-size: 12.5px; font-weight: 600; color: var(--text); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .row-desc { font-size: 11px; color: var(--muted); margin-top: 2px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .row-right { text-align: right; font-family: var(--mono); font-size: 10px; color: var(--muted); flex-shrink: 0; }
  .tag {
    display: inline-block; font-family: var(--mono); font-size: 9.5px; font-weight: 700;
    padding: 2px 6px; border-radius: 5px; text-transform: uppercase; letter-spacing: 0.05em;
  }
  .tag-active { background: rgba(20,241,217,0.18); color: var(--teal); box-shadow: 0 0 10px rgba(20,241,217,0.2); }
  .tag-blocked { background: rgba(239,68,68,0.2); color: #f87171; }
  .tag-idle { background: rgba(148,163,184,0.14); color: #94a3b8; }

  .hub-chips { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 10px; padding-top: 10px; border-top: 1px solid rgba(148,163,184,0.1); }
  .hub-chip {
    font-family: var(--mono); font-size: 10px; padding: 3px 8px; border-radius: 6px;
    background: rgba(255,255,255,0.04); border: 1px solid rgba(148,163,184,0.14); color: #cbd5e1;
  }
  .hub-chip span { color: var(--teal); }

  /* Expandable Beast Mode Free Sub-Models Drawer */
  .beast-drawer {
    margin-top: 14px; border-radius: 14px; overflow: hidden;
    background: var(--panel);
    border: 1px solid rgba(192, 132, 252, 0.28);
    box-shadow: 0 0 28px rgba(192, 132, 252, 0.08);
  }
  .beast-toggle {
    width: 100%; border: 0; background: linear-gradient(90deg, rgba(20,241,217,0.09), rgba(192,132,252,0.10), rgba(217,83,60,0.09));
    color: var(--text); padding: 12px 16px; cursor: pointer;
    display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 8px; text-align: left;
    font-family: var(--mono); font-size: 12px; font-weight: 700; letter-spacing: 0.09em;
  }
  .beast-toggle:hover { filter: brightness(1.15); }
  .beast-body { display: none; padding: 12px 16px 16px; border-top: 1px solid var(--border); }
  .beast-drawer.open .beast-body { display: block; }
  .free-grid {
    display: grid; grid-template-columns: repeat(auto-fill, minmax(235px, 1fr)); gap: 10px;
  }
  .fcard {
    border-radius: 10px; padding: 10px 12px;
    background: rgba(255,255,255,0.028); border: 1px solid rgba(148,163,184,0.12);
    border-top: 2px solid var(--faccent);
  }
  .fcard.unarmed { opacity: 0.50; filter: grayscale(0.35); }
  .fhead { display: flex; justify-content: space-between; align-items: center; font-family: var(--mono); font-size: 11.5px; font-weight: 700; }
  .fmodel { font-family: var(--mono); font-size: 10px; color: var(--muted); margin: 4px 0 8px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .bar-track { height: 6px; border-radius: 99px; background: rgba(148,163,184,0.14); overflow: hidden; margin-bottom: 6px; }
  .bar-fill { height: 100%; border-radius: 99px; background: var(--faccent); box-shadow: 0 0 8px var(--faccent); transition: width 0.45s ease; }
  .fmeta { display: flex; justify-content: space-between; font-family: var(--mono); font-size: 10px; color: var(--muted); }

  /* Publish Channels Bottom Rail */
  .pub-rail {
    margin-top: 12px; padding: 10px 14px; border-radius: 12px;
    background: var(--panel); border: 1px solid var(--border);
    display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap;
    font-family: var(--mono); font-size: 10.5px;
  }
  .pub-chips { display: flex; flex-wrap: wrap; gap: 6px; }
  .pchip {
    padding: 3px 8px; border-radius: 6px; border: 1px solid rgba(148,163,184,0.18);
    display: inline-flex; align-items: center; gap: 5px;
  }
  .led { width: 7px; height: 7px; border-radius: 50%; display: inline-block; }
  .led-ready { background: #22c55e; box-shadow: 0 0 8px #22c55e; }
  .led-intent_only { background: #38bdf8; box-shadow: 0 0 8px #38bdf8; }
  .led-other { background: #64748b; }

  /* Calibration Modal */
  .modal-bg {
    position: fixed; inset: 0; background: rgba(3,5,12,0.78); backdrop-filter: blur(5px);
    display: none; align-items: center; justify-content: center; z-index: 50;
  }
  .modal-bg.open { display: flex; }
  .modal {
    width: 360px; max-width: 92vw; border-radius: 14px; padding: 18px;
    background: #0d1324; border: 1px solid rgba(20,241,217,0.4);
    box-shadow: 0 20px 60px rgba(0,0,0,0.7);
  }
  .modal h3 { margin: 0 0 6px; font-family: var(--mono); font-size: 14px; }
  .modal p { margin: 0 0 12px; font-size: 11.5px; color: var(--muted); }
  .field { margin-bottom: 10px; }
  .field label { display: block; font-family: var(--mono); font-size: 11px; color: var(--muted); margin-bottom: 4px; }
  .field input[type="range"] { width: 100%; accent-color: var(--teal); }
  .field input[type="number"] {
    width: 100%; padding: 7px 9px; border-radius: 7px; font-family: var(--mono);
    background: #070b16; color: var(--text); border: 1px solid var(--border);
  }
  .modal-actions { display: flex; justify-content: flex-end; gap: 8px; margin-top: 14px; }

  /* Living Signal-Flow Knowledge Graph (hzm-viz 60Hz Canvas) */
  .flow-panel {
    margin-top: 14px; border-radius: 14px; overflow: hidden;
    background: var(--panel); border: 1px solid rgba(20, 241, 217, 0.24);
    box-shadow: 0 0 28px rgba(20, 241, 217, 0.06);
  }
  .flow-head {
    display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 8px;
    padding: 10px 14px; border-bottom: 1px solid var(--border);
    font-family: var(--mono); font-size: 11px; letter-spacing: 0.08em;
  }
  .flow-legend { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; font-size: 10px; color: var(--muted); }
  .flow-dot { display: inline-block; width: 8px; height: 8px; border-radius: 50%; margin-right: 4px; vertical-align: middle; }
  .flow-wrap { position: relative; width: 100%; height: 310px; background: radial-gradient(circle at 18% 50%, rgba(20,241,217,0.06), transparent 55%), rgba(5,8,16,0.75); }
  #flowCanvas { width: 100%; height: 100%; display: block; }
  .flow-tip {
    position: absolute; pointer-events: none; display: none; z-index: 5;
    max-width: 310px; padding: 8px 10px; border-radius: 9px;
    background: rgba(8, 12, 24, 0.96); border: 1px solid rgba(20, 241, 217, 0.45);
    font-family: var(--mono); font-size: 10.5px; line-height: 1.45; color: var(--text);
    box-shadow: 0 8px 24px rgba(0,0,0,0.65);
  }
  .mode-pills { display: flex; gap: 6px; margin-bottom: 8px; }
  .mpill {
    font-family: var(--mono); font-size: 10px; padding: 4px 8px; border-radius: 6px;
    border: 1px solid var(--border); background: rgba(255,255,255,0.04); color: var(--muted); cursor: pointer;
  }
  .mpill.active { border-color: var(--teal); color: var(--teal); background: rgba(20,241,217,0.12); }
</style>
</head>
<body>
<div class="rgb-bar"></div>
<div class="wrap">
  <header class="topbar">
    <div class="brand">
      <div class="pulse-dot" id="pulseDot"></div>
      <div>
        <div class="title">HARMONIZER // <span>LIVE ALLOC HUD</span></div>
        <div class="meta-line" id="metaLine">connecting to local cockpit telemetry...</div>
      </div>
    </div>
    <div class="controls">
      <span class="pill warn" id="conservePill" style="display:none;" title="Frontier seat below 25% — prefer free_swarm --recall with verify_cmd">PRO_CONSERVE</span>
      <span class="pill live" id="activePill">0 ACTIVE SEATS</span>
      <span class="pill" id="gpuPill">GPU: --</span>
      <span class="pill" id="inboxPill">INBOX: --</span>
      <a class="pill" id="allocFilePill" href="/api/alloc.md" target="_blank" rel="noopener" style="text-decoration:none;border-color:rgba(56,189,248,0.4);color:var(--aqua);" title="Live calibrated alloc file for seat self-monitoring (audit_lane/LIVE_ALLOC.md)">LIVE_ALLOC.md ↗</a>
      <button class="btn" id="themeBtn" title="Toggle RGB animation">RGB: SPECTRUM</button>
      <button class="btn" id="refreshBtn">REFRESH</button>
    </div>
  </header>

  <div class="hud-shell">
    <aside class="sys-rail" id="sysRail" aria-label="Live CPU and GPU utilization">
      <div class="hw-card" style="--hw-accent:var(--aqua)">
        <div class="hw-head"><span>CPU LOAD</span><span id="cpuCores">--C</span></div>
        <div class="hw-pct" id="cpuPct">--%</div>
        <svg class="hw-spark" id="cpuSpark" viewBox="0 0 160 34" preserveAspectRatio="none"></svg>
        <div class="hw-bar"><div class="hw-bar-fill" id="memBar" style="width:0%"></div></div>
        <div class="hw-sub" id="memSub">RAM -- / -- GB</div>
      </div>
      <div class="hw-card" style="--hw-accent:var(--emerald)">
        <div class="hw-head"><span>GPU LOAD</span><span id="gpuTemp">--°C</span></div>
        <div class="hw-pct" id="gpuPct">--%</div>
        <svg class="hw-spark" id="gpuSpark" viewBox="0 0 160 34" preserveAspectRatio="none"></svg>
        <div class="hw-bar"><div class="hw-bar-fill" id="vramBar" style="width:0%"></div></div>
        <div class="hw-sub" id="vramSub">VRAM -- / -- GB</div>
      </div>
      <div class="hw-foot">LIVE SYS · 0-DEP</div>
    </aside>

    <div class="hud-main">
      <div class="sec-head" style="margin-top:0">
        <span>FRONTIER VENDOR ALLOCATIONS · LIVE POOLS &amp; HARDWARE</span>
        <span id="allocHint">1-tap 5h presets or CALIBRATE % for exact anchor</span>
      </div>
      <section class="frontier-grid" id="frontierGrid"></section>

      <section class="flow-panel" id="flowPanel" aria-label="Living signal-flow knowledge graph">
        <div class="flow-head">
          <span>🌐 LIVING SIGNAL-FLOW GRAPH // <span style="color:var(--teal)" id="flowStats">NPG → BOUNDARIES → AGENTS</span></span>
          <div class="flow-legend">
            <span><span class="flow-dot" style="background:#14f1d9"></span>NEON</span>
            <span><span class="flow-dot" style="background:#c084fc"></span>MIRA</span>
            <span><span class="flow-dot" style="background:#d9533c"></span>CLAUDE</span>
            <span><span class="flow-dot" style="background:#22c55e"></span>PIP</span>
            <span><span class="flow-dot" style="background:#f59e0b"></span>FREE SWARM</span>
            <button class="btn" id="fpsBtn" type="button" style="padding:3px 8px;font-size:10px;" title="Canvas visual refresh rate (backend stays light 3s cached)">60 Hz</button>
          </div>
        </div>
        <div class="flow-wrap">
          <canvas id="flowCanvas"></canvas>
          <div class="flow-tip" id="flowTip"></div>
        </div>
      </section>

      <section class="triad-stack" id="pmTriad" aria-label="3-Lane Orchestration Triad">
        <div class="triad-human-grid">
          <div class="triad-pane lane-h1" id="paneHuman">
            <button class="triad-toggle" id="toggleHuman" type="button" aria-expanded="true">
              <span><span class="triad-code" style="color:var(--amber)">H1</span>ACTIVE HUMAN INTERVENTION REQUIRED</span>
              <span class="triad-meta"><span id="humanCount" style="color:var(--amber)">--</span><span id="humanChev">▴</span></span>
            </button>
            <div class="triad-body">
              <div class="list-scroll" id="humanList"></div>
            </div>
          </div>

          <div class="triad-pane lane-h2" id="paneDirected">
            <button class="triad-toggle" id="toggleDirected" type="button" aria-expanded="true">
              <span><span class="triad-code" style="color:var(--teal)">H2</span>AI EXECUTABLE · HUMAN DIRECTION &amp; APPROVAL</span>
              <span class="triad-meta"><span id="campCount" style="color:var(--teal)">--</span><span id="directedChev">▴</span></span>
            </button>
            <div class="triad-body">
              <div class="list-scroll" id="campaignList"></div>
              <div class="hub-chips" id="hubChips"></div>
            </div>
          </div>
        </div>

        <div class="triad-pane lane-a3 collapsed" id="paneAiOnly">
          <button class="triad-toggle" id="toggleAiOnly" type="button" aria-expanded="false">
            <span><span class="triad-code" style="color:var(--lavender)">A3</span>AI-TO-AI ONLY PLANS &amp; COMMUNICATIONS</span>
            <span class="triad-meta"><span id="aiOnlySummary" style="color:var(--lavender)">-- · CLICK TO EXPAND</span><span id="aiOnlyChev">▾</span></span>
          </button>
          <div class="triad-body">
            <div class="a3-grid">
              <div class="a3-col">
                <div class="a3-subhead"><span>AI PLANS &amp; LOCKS</span><span id="aiPlanCount" style="color:var(--lavender)">--</span></div>
                <div class="list-scroll dense" id="aiPlanList"></div>
              </div>
              <div class="a3-col">
                <div class="a3-subhead"><span>LIVE SEAT RADAR</span><span id="seatCount" style="color:var(--lavender)">--</span></div>
                <div class="list-scroll dense" id="seatList"></div>
              </div>
              <div class="a3-col">
                <div class="a3-subhead"><span>AI-TO-AI BUS HEADERS</span><span id="aiBusCount" style="color:var(--aqua)">--</span></div>
                <div class="list-scroll dense" id="aiBusList"></div>
              </div>
            </div>
            <div class="hub-chips" id="wakeStrip" style="align-items:center;justify-content:space-between;">
              <div class="pub-chips" id="wakeChips"></div>
              <div style="display:flex;gap:6px;flex-wrap:wrap;">
                <button class="qpill" type="button" onclick="recoverLocal('reprobe')" title="Re-discover installed vendor CLIs (e.g. after Codex Desktop updates)">REPROBE CLIS</button>
                <button class="qpill" type="button" onclick="recoverLocal('ollama')" title="Restart local Ollama server (:11434) if offline">WAKE OLLAMA</button>
                <button class="qpill" type="button" onclick="recoverLocal('goldwave')" title="Restart local Goldwave memory daemon (:8788) if offline">WAKE GOLDWAVE</button>
              </div>
            </div>
          </div>
        </div>
      </section>

      <section class="pub-rail" id="goldwaveBar" style="margin-top:12px;border-color:rgba(20,241,217,0.28);">
        <span style="color:var(--teal);font-weight:700;">🌊 GOLDWAVE FABRIC // 6-TIER MEMORY</span>
        <div class="pub-chips" id="gwChips"><span class="pchip"><span class="led led-other"></span>OFFLINE</span></div>
        <span style="color:var(--muted)" id="gwMeta">gw_recall.py --start</span>
      </section>

      <section class="beast-drawer" id="beastDrawer">
        <button class="beast-toggle" id="beastToggle" type="button">
          <span>⚡ BEAST MODE // FREE-COMPUTE SUB-MODEL SWARM POOL</span>
          <span id="beastSummary">-- / -- ARMED · CLICK TO EXPAND ▾</span>
        </button>
        <div class="beast-body">
          <div style="font-family:var(--mono);font-size:10.5px;color:var(--muted);margin-bottom:10px;">
            Live vendor HTTP rate-limit headers (<code>HDR</code>) override estimated 24h free caps automatically after any <code>hzm-swarm</code> call (Ollama = unlimited local GPU).
          </div>
          <div class="free-grid" id="freeGrid"></div>
        </div>
      </section>

      <footer class="pub-rail">
        <span style="color:var(--muted)">PUBLISH CHANNELS</span>
        <div class="pub-chips" id="pubChips"></div>
        <span style="color:var(--muted)" id="pollInfo">3s loop · auto-paused when hidden</span>
      </footer>
    </div>
  </div>
</div>

<div class="modal-bg" id="calModal">
  <div class="modal">
    <h3 id="calTitle">Calibrate Vendor</h3>
    <p>Saves straight into <code>audit_lane/alloc_state.json</code> + <code>audit_lane/LIVE_ALLOC.md</code> so every AI seat self-monitors your real quota &amp; burn budget.</p>
    <div class="field">
      <div class="mode-pills">
        <button class="mpill active" id="calModeLeft" type="button">% REMAINING</button>
        <button class="mpill" id="calModeUsed" type="button">% USED (auto-invert · Claude UI)</button>
      </div>
      <label id="calPctLabel">Remaining Allocation: <b id="calPctOut" style="color:var(--teal)">100%</b></label>
      <input type="range" id="calRange" min="0" max="100" step="1" value="100">
      <div id="calInvertHint" style="font-family:var(--mono);font-size:10px;color:var(--amber);margin-top:4px;display:none;"></div>
    </div>
    <div class="field">
      <label>Window resets in (hours, optional — e.g. 5 for 5h bucket)</label>
      <input type="number" id="calReset" min="0.1" max="168" step="0.5" placeholder="5">
    </div>
    <div class="field">
      <label>Burn / problem budget note (optional — seats read this in LIVE_ALLOC.md)</label>
      <input type="text" id="calNote" maxlength="120" placeholder="e.g. burn up to 30% on R38, save rest for audit" style="width:100%;padding:7px 9px;border-radius:7px;font-family:var(--mono);background:#070b16;color:var(--text);border:1px solid var(--border);">
    </div>
    <div class="modal-actions">
      <button class="btn" id="calCancel" type="button">CANCEL</button>
      <button class="btn" id="calSave" type="button" style="border-color:var(--teal);color:var(--teal)">SAVE ANCHOR</button>
    </div>
  </div>
</div>

<script>
const CSRF_TOKEN = "__CSRF_TOKEN__";
const SEAT_COLORS = {
  neon: "#14f1d9", agy: "#14f1d9", gemini: "#38bdf8",
  mira: "#c084fc", codex: "#c084fc", openai: "#c084fc",
  claude: "#d9533c", "claude-og": "#d9533c", "claude-campaign": "#d9533c",
  pip: "#22c55e", local: "#22c55e", ollama: "#22c55e"
};
let activeCalPlatform = null;
let calInputMode = "remaining"; // "remaining" | "used"
const userToggledPanes = {}; // remembers explicit clicks on paneHuman / paneDirected / paneAiOnly
let latestFlowGraph = null;
let flowTargetFps = 60;
const FLOW_FPS_CYCLE = [60, 30, 15, 5, 0];
let flowNodesLayout = [];
let flowHoverNode = null;
let flowLastFrameTs = 0;
let flowPhase = 0;

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, m => ({ "&":"&amp;","<":"&lt;",">":"&gt;","\"":"&quot;","'":"&#39;" }[m]));
}

function fmtRelTime(iso) {
  if (!iso) return "—";
  const dt = Date.parse(iso);
  if (Number.isNaN(dt)) return iso;
  const diff = Math.round((Date.now() - dt) / 1000);
  if (diff < 0) {
    const m = Math.round(-diff / 60);
    return m < 60 ? `in ${m}m` : `in ${(m/60).toFixed(1)}h`;
  }
  if (diff < 60) return `${diff}s ago`;
  if (diff < 3600) return `${Math.round(diff/60)}m ago`;
  return `${(diff/3600).toFixed(1)}h ago`;
}

function seatColor(name) {
  const k = String(name || "").toLowerCase();
  for (const [pref, col] of Object.entries(SEAT_COLORS)) {
    if (k === pref || k.startsWith(pref + "-")) return col;
  }
  return "#38bdf8";
}

function renderFrontier(cards) {
  const grid = document.getElementById("frontierGrid");
  const circ = 2 * Math.PI * 30;
  grid.innerHTML = cards.map(c => {
    const pct = c.est_remaining_pct;
    const shownPct = pct === null ? "—" : `${Math.round(pct)}%`;
    const offset = pct === null ? circ * 0.75 : circ * (1 - Math.max(0, Math.min(100, pct)) / 100);
    const dashStyle = pct === null ? `stroke-dasharray="4 6"` : `stroke-dasharray="${circ.toFixed(1)}" stroke-dashoffset="${offset.toFixed(1)}"`;
    let statsHtml = "";
    if (c.platform === "local_oss" && c.gpu && c.gpu.available) {
      statsHtml = `
        <div><span class="status-chip st-LOCAL">LIVE GPU</span></div>
        <div>VRAM: <b>${(c.gpu.vram_used_mib/1024).toFixed(1)} / ${(c.gpu.vram_total_mib/1024).toFixed(0)} GB</b></div>
        <div>Load: <b>${c.gpu.util_pct}%</b> · <b>${c.gpu.temp_c}°C</b></div>
        <div>Seats active: <b>${c.active_seats}</b></div>`;
    } else {
      const resetTxt = c.reset_utc ? fmtRelTime(c.reset_utc) : "not set";
      const noteLine = c.note ? `<div style="color:var(--aqua);overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="${esc(c.note)}">Note: <b>${esc(c.note)}</b></div>` : "";
      statsHtml = `
        <div><span class="status-chip st-${esc(c.status)}">${esc(c.status)}</span></div>
        <div>Runs: <b>${c.runs_last_5h}</b> (5h) · <b>${c.runs_last_24h}</b> (24h)</div>
        <div>Reset: <b>${esc(resetTxt)}</b></div>
        <div>Active seats: <b>${c.active_seats}</b></div>
        ${noteLine}`;
    }
    const footLeft = c.platform === "local_oss"
      ? (c.gpu && c.gpu.available ? esc(c.gpu.name) : "Unlimited local")
      : (c.anchored ? `anchored ${fmtRelTime(c.anchor_utc)}` : "unanchored · click calibrate");
    const quickRow = c.platform === "local_oss"
      ? ""
      : `<div class="quick-cal">
          <span style="font-family:var(--mono);font-size:9px;color:var(--muted);margin-right:2px;">5H TAP:</span>
          ${[100, 75, 50, 25, 0].map(v => `<button class="qpill" type="button" onclick="quickCal('${esc(c.platform)}',${v},5)">${v}%</button>`).join("")}
        </div>`;
    const calBtn = c.platform === "local_oss"
      ? `<span style="color:var(--emerald)">∞ LOCAL</span>`
      : `<button class="cal-btn" type="button" onclick="openCal('${esc(c.platform)}','${esc(c.label)}',${pct ?? 100})">CALIBRATE %</button>`;
    return `
      <article class="vcard" style="--accent:${esc(c.color)}">
        <div class="vcard-top">
          <div><div class="vname">${esc(c.label)}</div><div class="vsub">${esc(c.subtitle)}</div></div>
          <span class="vbadge">${esc(c.badge)}</span>
        </div>
        <div class="gauge-row">
          <div class="ring-wrap">
            <svg viewBox="0 0 76 76">
              <circle class="ring-bg" cx="38" cy="38" r="30"/>
              <circle class="ring-fg" cx="38" cy="38" r="30" ${dashStyle}/>
            </svg>
            <div class="ring-val">
              <span class="ring-num">${shownPct}</span>
              <span class="ring-lbl">${c.platform === "local_oss" ? "VRAM" : (c.anchored ? "AVAIL" : "SET %")}</span>
            </div>
          </div>
          <div class="vstats">${statsHtml}</div>
        </div>
        ${quickRow}
        <div class="vcard-foot"><span>${footLeft}</span>${calBtn}</div>
      </article>`;
  }).join("");
}

function applyPaneCollapsed(paneId, btnId, chevId, shouldCollapse) {
  const pane = document.getElementById(paneId);
  const btn = document.getElementById(btnId);
  const chev = document.getElementById(chevId);
  if (!pane) return;
  pane.classList.toggle("collapsed", !!shouldCollapse);
  if (btn) btn.setAttribute("aria-expanded", shouldCollapse ? "false" : "true");
  if (chev) chev.textContent = shouldCollapse ? "▾" : "▴";
}

function toggleTriadPane(paneId, btnId, chevId) {
  const pane = document.getElementById(paneId);
  if (!pane) return;
  const nextCollapsed = !pane.classList.contains("collapsed");
  userToggledPanes[paneId] = nextCollapsed;
  applyPaneCollapsed(paneId, btnId, chevId, nextCollapsed);
}

function renderTriad(data) {
  const triad = data.triad || {};
  const lanes = triad.lanes || {};
  const h1 = lanes.human_action || { items: [], count: 0, default_collapsed: true };
  const h2 = lanes.human_directed_ai || { items: [], count: 0, hub_projects: [], default_collapsed: true };
  const a3 = lanes.ai_only || { plans: [], freezes: [], seats: [], comms: [], plan_count: 0, freeze_count: 0, active_seat_count: 0, seat_count: 0, msgs_1h: 0, msgs_24h: 0, default_collapsed: true };

  // Dynamic auto-collapse unless user explicitly toggled a pane
  if (userToggledPanes.paneHuman === undefined) {
    applyPaneCollapsed("paneHuman", "toggleHuman", "humanChev", !!h1.default_collapsed);
  }
  if (userToggledPanes.paneDirected === undefined) {
    applyPaneCollapsed("paneDirected", "toggleDirected", "directedChev", !!h2.default_collapsed);
  }
  if (userToggledPanes.paneAiOnly === undefined) {
    applyPaneCollapsed("paneAiOnly", "toggleAiOnly", "aiOnlyChev", true); // Always starts densely collapsed
  }

  // Lane 1 (H1): Active Human Intervention Required
  const h1List = document.getElementById("humanList");
  document.getElementById("humanCount").textContent = h1.count ? `${h1.count} NEED YOU` : "0 · ALL CLEAR";
  if (h1List) {
    h1List.innerHTML = (h1.items || []).length
      ? h1.items.map(it => {
          const isUrgent = it.status === "blocked" || it.kind === "seat_blocked" || it.kind === "inbox";
          const accent = isUrgent ? "#ef4444" : "#f59e0b";
          const tcls = isUrgent ? "tag-blocked" : "tag-active";
          const sub = [it.repo || it.source || "", it.id || "", it.blocked_on || it.next_step || it.lane_reason || ""].filter(Boolean).join(" · ");
          return `<div class="row-item" style="--row-accent:${accent}">
            <div class="row-main">
              <div class="row-title">${esc(it.title)}</div>
              <div class="row-desc" title="${esc(sub)}">${esc(sub)}</div>
            </div>
            <div class="row-right"><span class="tag ${tcls}">${esc(it.status || it.kind)}</span><div>${fmtRelTime(it.updated_utc)}</div></div>
          </div>`;
        }).join("")
      : `<div style="font-family:var(--mono);font-size:11px;color:var(--muted);padding:8px 4px;">Nothing waiting on active human intervention.</div>`;
  }

  // Lane 2 (H2): AI Executable with Human Direction & Approval
  const h2List = document.getElementById("campaignList");
  document.getElementById("campCount").textContent = `${h2.count || 0} READY FOR GO`;
  if (h2List) {
    h2List.innerHTML = (h2.items || []).length
      ? h2.items.map(it => {
          const sub = [it.repo, it.id, it.next_step || `owner: ${it.owner}`].filter(Boolean).join(" · ");
          return `<div class="row-item" style="--row-accent:${seatColor(it.owner)}">
            <div class="row-main">
              <div class="row-title">${esc(it.title)}</div>
              <div class="row-desc" title="${esc(sub)}">${esc(sub)}</div>
            </div>
            <div class="row-right"><span class="tag tag-idle">${esc(it.status)}</span><div>${fmtRelTime(it.updated_utc)}</div></div>
          </div>`;
        }).join("")
      : `<div style="font-family:var(--mono);font-size:11px;color:var(--muted);padding:8px 4px;">No queued AI-executable items awaiting direction.</div>`;
  }
  const hubs = h2.hub_projects || (data.campaigns && data.campaigns.hub_projects) || [];
  document.getElementById("hubChips").innerHTML = hubs.map(h =>
    `<span class="hub-chip"><span>${esc(h.slug)}</span> · ${esc(h.status)}</span>`
  ).join("");

  // Lane 3 (A3): AI-to-AI Only Plans & Communications (densely collapsed by default)
  const a3Open = !document.getElementById("paneAiOnly")?.classList.contains("collapsed");
  document.getElementById("aiOnlySummary").textContent =
    `${(data.live_calls || []).filter(r => r.active).length ? `${(data.live_calls || []).filter(r => r.active).length} CALLS LIVE · ` : ""}${a3.plan_count || 0} PLANS · ${a3.active_seat_count || 0}/${a3.seat_count || 0} SEATS · ${a3.freeze_count || 0} LOCKS · ${a3.msgs_24h || 0} MSGS (24H) · ${a3Open ? "COLLAPSE" : "EXPAND"}`;
  document.getElementById("aiPlanCount").textContent = `${a3.plan_count || 0}P · ${a3.freeze_count || 0}L`;

  const aiPlanEl = document.getElementById("aiPlanList");
  if (aiPlanEl) {
    let pHtml = "";
    for (const f of (a3.freezes || [])) {
      pHtml += `<div class="row-item" style="--row-accent:${seatColor(f.seat)}">
        <div class="row-main">
          <div class="row-title">🔒 ${esc(f.scope)}</div>
          <div class="row-desc">Lock held by ${esc(f.seat)}</div>
        </div>
        <div class="row-right"><span class="tag tag-active">${f.ttl_min !== null ? f.ttl_min + "m" : "LOCK"}</span></div>
      </div>`;
    }
    for (const it of (a3.plans || [])) {
      const who = it.for_seat || it.owner || "ai";
      pHtml += `<div class="row-item" style="--row-accent:${seatColor(who)}">
        <div class="row-main">
          <div class="row-title">${esc(it.title)}</div>
          <div class="row-desc">${esc(it.repo)} · ${esc(it.id)} · ${esc(who)}</div>
        </div>
        <div class="row-right"><span class="tag tag-idle">${esc(it.status)}</span><div>${fmtRelTime(it.updated_utc)}</div></div>
      </div>`;
    }
    aiPlanEl.innerHTML = pHtml || `<div style="font-family:var(--mono);font-size:10.5px;color:var(--muted);padding:6px 2px;">No internal AI plans or active locks.</div>`;
  }

  renderSeats(a3.seats || data.seats || [], data.live_calls || []);

  const busEl = document.getElementById("aiBusList");
  document.getElementById("aiBusCount").textContent = `${a3.msgs_1h || 0}/1H · ${a3.msgs_24h || 0}/24H`;
  if (busEl) {
    busEl.innerHTML = (a3.comms || []).length
      ? a3.comms.map(m => `<div class="row-item" style="--row-accent:${seatColor(m.from)}">
          <div class="row-main">
            <div class="row-title"><span style="color:${seatColor(m.from)}">${esc(m.from)}</span> → ${esc(m.channel)}</div>
            <div class="row-desc" title="${esc(m.subject)}">${esc(m.subject)}</div>
          </div>
          <div class="row-right"><span class="tag tag-idle">${esc(m.kind)}</span><div>${fmtRelTime(m.utc)}</div></div>
        </div>`).join("")
      : `<div style="font-family:var(--mono);font-size:10.5px;color:var(--muted);padding:6px 2px;">No seat-to-seat bus messages in last 24h.</div>`;
  }

  const wakeEl = document.getElementById("wakeChips");
  if (wakeEl) {
    const sh = (a3.seat_health && a3.seat_health.seats) || {};
    wakeEl.innerHTML = Object.entries(sh).map(([k, v]) => {
      const lcls = v.state === "ONLINE" ? "led-ready" : (v.state === "CLI_READY" || v.state === "DEGRADED_FALLBACK") ? "led-intent_only" : "led-other";
      return `<span class="pchip" title="${esc(v.human_recovery_hint || "")}"><span class="led ${lcls}"></span>${esc(k.toUpperCase())} ${esc(v.state)} (${esc(v.active_driver)})</span>`;
    }).join("");
  }
}

function renderCampaigns(data) { renderTriad(data); }

function fmtSecs(v) {
  const n = Math.max(0, Math.floor(Number(v) || 0));
  return n >= 60 ? `${Math.floor(n / 60)}m${String(n % 60).padStart(2, "0")}s` : `${n}s`;
}

function renderLiveCalls(calls) {
  return calls.map(r => {
    const col = seatColor(r.to_seat || "");
    const tcls = r.active ? "tag-active" : (r.state === "done" ? "tag-idle" : "tag-blocked");
    const desc = r.active && r.output_bytes
      ? `${r.output_lines || 0} lines · ${r.output_bytes} bytes · last output ${fmtRelTime(r.last_output_utc)}`
      : (r.error_kind ? `${r.error_kind} · ${r.run_id}` : r.run_id);
    return `<div class="row-item" style="--row-accent:${col}" title="hzm runs ${esc(r.run_id)}">
      <div class="row-main">
        <div class="row-title">CALL ${esc(r.from_seat || "?")} → <span style="color:${col}">${esc(r.to_seat || "?")}</span> · ${esc(r.role || "")}</div>
        <div class="row-desc">${esc(desc)}</div>
      </div>
      <div class="row-right"><span class="tag ${tcls}">${esc(r.state)}</span><div>${fmtSecs(r.elapsed_sec)} / ${fmtSecs(r.timeout_sec)}</div></div>
    </div>`;
  }).join("");
}

function renderSeats(seats, calls) {
  calls = calls || [];
  const list = document.getElementById("seatList");
  const active = seats.filter(s => s.phase === "active").length;
  const liveCalls = calls.filter(r => r.active).length;
  document.getElementById("seatCount").textContent = `${active} ACTIVE · ${seats.length} TRACKED${liveCalls ? ` · ${liveCalls} CALLS` : ""}`;
  const callHtml = renderLiveCalls(calls);
  if (!seats.length) {
    list.innerHTML = callHtml + `<div style="font-family:var(--mono);font-size:11px;color:var(--muted);padding:10px 4px;">No seat flags recorded yet.</div>`;
    return;
  }
  list.innerHTML = callHtml + seats.map(s => {
    const col = seatColor(s.seat);
    const tcls = s.phase === "active" ? "tag-active" : s.phase === "blocked" ? "tag-blocked" : "tag-idle";
    return `<div class="row-item" style="--row-accent:${col}">
      <div class="row-main">
        <div class="row-title"><span style="color:${col}">${esc(s.seat)}</span> @ ${esc(s.repo_id)} ${s.mode ? `· ${esc(s.mode)}` : ""}</div>
        <div class="row-desc">${esc(s.task || s.knows_up_to)}</div>
      </div>
      <div class="row-right"><span class="tag ${tcls}">${esc(s.phase)}</span><div>${fmtRelTime(s.updated_utc)}</div></div>
    </div>`;
  }).join("");
}

function renderFreeSwarm(fs) {
  const open = document.getElementById("beastDrawer").classList.contains("open");
  document.getElementById("beastSummary").textContent =
    `${fs.armed_count}/${fs.total_count} ARMED · ${fs.calls_24h} CALLS / ${fs.tokens_24h.toLocaleString()} TOK (24H) · ${open ? "COLLAPSE ▴" : "EXPAND ▾"}`;
  document.getElementById("freeGrid").innerHTML = (fs.vendors || []).map(v => {
    let capTxt = v.est_daily_cap <= 0 ? "∞ LOCAL" : `${v.calls_24h}/${v.est_daily_cap} est`;
    if (v.quota_source === "header" && v.ratelimit) {
      if (typeof v.ratelimit.remaining_requests === "number" && typeof v.ratelimit.limit_requests === "number") {
        capTxt = `<span style="color:var(--teal)">${v.ratelimit.remaining_requests}/${v.ratelimit.limit_requests} req · HDR</span>`;
      } else if (typeof v.ratelimit.remaining_tokens === "number" && typeof v.ratelimit.limit_tokens === "number") {
        capTxt = `<span style="color:var(--teal)">${Math.round(v.ratelimit.remaining_tokens/1000)}k/${Math.round(v.ratelimit.limit_tokens/1000)}k tok · HDR</span>`;
      }
    }
    const badge = !v.ready ? "UNARMED" : (v.rate_limits_24h > 0 ? `429×${v.rate_limits_24h}` : (v.quota_source === "header" ? "LIVE HDR" : (v.is_community_node ? "DONOR NODE" : "READY")));
    return `<div class="fcard ${v.ready ? "" : "unarmed"}" style="--faccent:${esc(v.color)}">
      <div class="fhead"><span style="color:${esc(v.color)}">${esc(v.vendor.toUpperCase())}</span><span>${badge}</span></div>
      <div class="fmodel" title="${esc(v.model)}">${esc(v.model)}</div>
      <div class="bar-track"><div class="bar-fill" style="width:${Math.max(0, Math.min(100, v.est_remaining_pct))}%"></div></div>
      <div class="fmeta"><span>${capTxt}</span><span>${v.tokens_24h.toLocaleString()} tok · ${v.local_only_safe ? "LOCAL" : "PUBLIC"}</span></div>
    </div>`;
  }).join("");
}

function renderSpark(svgId, values, color) {
  const svg = document.getElementById(svgId);
  if (!svg) return;
  const pts = values.filter(v => typeof v === "number" && !Number.isNaN(v));
  if (!pts.length) {
    svg.innerHTML = `<line x1="0" y1="30" x2="160" y2="30" stroke="rgba(148,163,184,0.22)" stroke-width="1.2" stroke-dasharray="3 3"/>`;
    return;
  }
  const arr = pts.length === 1 ? [pts[0], pts[0]] : pts;
  const w = 160, h = 34, pad = 3;
  const coords = arr.map((v, i) => {
    const x = (i / (arr.length - 1)) * w;
    const y = h - pad - (Math.max(0, Math.min(100, v)) / 100) * (h - pad * 2);
    return `${x.toFixed(1)},${y.toFixed(1)}`;
  });
  const area = `0,${h} ${coords.join(" ")} ${w},${h}`;
  svg.innerHTML = `
    <polygon points="${area}" fill="${color}" fill-opacity="0.14"/>
    <polyline points="${coords.join(" ")}" fill="none" stroke="${color}" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>`;
}

function renderSystemRail(sys, gpu) {
  const cpu = (sys && sys.cpu) || {};
  const hist = (sys && sys.history) || [];
  document.getElementById("cpuCores").textContent = cpu.cores ? `${cpu.cores}T` : "--";
  document.getElementById("cpuPct").textContent = cpu.available ? `${Math.round(cpu.util_pct)}%` : "N/A";
  if (typeof cpu.mem_pct === "number") {
    document.getElementById("memBar").style.width = `${Math.max(0, Math.min(100, cpu.mem_pct))}%`;
    document.getElementById("memSub").textContent = `RAM ${cpu.mem_used_gb}/${cpu.mem_total_gb} GB (${Math.round(cpu.mem_pct)}%)`;
  } else {
    document.getElementById("memSub").textContent = "RAM N/A";
  }
  renderSpark("cpuSpark", hist.map(h => h.cpu_pct), "#38bdf8");

  if (gpu && gpu.available) {
    document.getElementById("gpuTemp").textContent = `${gpu.temp_c}°C`;
    document.getElementById("gpuPct").textContent = `${gpu.util_pct}%`;
    document.getElementById("vramBar").style.width = `${Math.max(0, Math.min(100, gpu.vram_used_pct))}%`;
    document.getElementById("vramSub").textContent = `VRAM ${(gpu.vram_used_mib/1024).toFixed(1)}/${(gpu.vram_total_mib/1024).toFixed(0)} GB`;
  } else {
    document.getElementById("gpuTemp").textContent = "N/A";
    document.getElementById("gpuPct").textContent = "N/A";
    document.getElementById("vramSub").textContent = "No NVIDIA GPU";
  }
  renderSpark("gpuSpark", hist.map(h => h.gpu_pct), "#22c55e");
}

function renderPublish(pub) {
  document.getElementById("pubChips").innerHTML = (pub.domains || []).map(d => {
    const lcls = d.status === "ready" ? "led-ready" : d.status === "intent_only" ? "led-intent_only" : "led-other";
    return `<span class="pchip"><span class="led ${lcls}"></span>${esc(d.domain)}</span>`;
  }).join("");
}

function renderGoldwaveFabric(gw) {
  const chips = document.getElementById("gwChips");
  const meta = document.getElementById("gwMeta");
  if (!chips || !meta) return;
  if (!gw || !gw.online) {
    chips.innerHTML = `<span class="pchip"><span class="led led-other"></span>OFFLINE (127.0.0.1:8788)</span>`;
    meta.textContent = "python -B tools/gw_recall.py --start";
    return;
  }
  const t = gw.tiers || {};
  const m = gw.metrics || {};
  const rec = t.gdrive_receptor || {};
  const recLed = rec.state === "synced" || rec.state === "active" ? "led-ready" : "led-intent_only";
  const recTxt = rec.state ? `CLOUD ${String(rec.state).toUpperCase()}${rec.blobs_synced ? ` (${rec.blobs_synced})` : ""}` : "CLOUD STANDBY";
  chips.innerHTML = [
    `<span class="pchip"><span class="led led-ready"></span>L3 WAVE ${esc(t.l3_wave_kb)} KB</span>`,
    `<span class="pchip"><span class="led led-ready"></span>HOT NVMe ${esc(t.c_nvme_mb)} MB / ${esc(t.c_nvme_cap_gb)} GB</span>`,
    `<span class="pchip"><span class="led led-ready"></span>COLD ${esc(t.d_cold_mb)} MB (${esc(t.d_free_gb)} GB free)</span>`,
    `<span class="pchip"><span class="led ${recLed}"></span>${esc(recTxt)}</span>`,
  ].join("");
  const savedK = m.est_tokens_saved ? `~${(m.est_tokens_saved / 1e6).toFixed(1)}M corpus-size proxy` : "0 proxy";
  meta.textContent = `${gw.num_chunks || 0} chunks · ${m.queries_served || 0}q · avg ${m.avg_latency_ms || 0} ms · ${savedK}`;
}

async function refresh() {
  if (document.hidden) return;
  try {
    const resp = await fetch("/api/state", { cache: "no-store" });
    if (!resp.ok) return;
    const data = await resp.json();
    document.getElementById("metaLine").textContent =
      `workspace=${data.workspace_name} · utc=${data.utc} · approval=${data.publish.approval_mode}`;
    const cp = document.getElementById("conservePill");
    const pc = data.pro_conserve || {};
    if (cp) {
      if (pc.active) {
        cp.style.display = "inline-flex";
        const low = (pc.low_seats || []).join(", ");
        cp.textContent = `PRO_CONSERVE (${low})`;
        cp.title = `${pc.tip || "Prefer free_swarm --recall"} · low: ${low}`;
      } else {
        cp.style.display = "none";
      }
    }
    const ap = document.getElementById("activePill");
    ap.textContent = `${data.active_seat_count} ACTIVE · ${data.blocked_seat_count} BLOCKED`;
    const gp = document.getElementById("gpuPill");
    gp.textContent = data.gpu && data.gpu.available
      ? `GPU ${(data.gpu.vram_used_mib/1024).toFixed(1)}/${(data.gpu.vram_total_mib/1024).toFixed(0)}GB · ${data.gpu.util_pct}%`
      : "GPU: N/A";
    const ip = document.getElementById("inboxPill");
    const inb = (data.campaigns && data.campaigns.inbox) || {};
    ip.textContent = `INBOX: ${inb.state || "N/A"}${inb.directive_count ? ` (${inb.directive_count} dir)` : ""}`;
    ip.className = "pill" + (inb.state === "PENDING" ? " warn" : "");

    const afp = document.getElementById("allocFilePill");
    if (afp && data.alloc_files && data.alloc_files.markdown) {
      afp.title = `Live calibrated alloc file: ${data.alloc_files.markdown}`;
    }

    renderSystemRail(data.system || {}, data.gpu || {});
    renderFrontier(data.frontier || []);
    updateFlowGraph(data.signal_graph || null);
    renderTriad(data);
    renderGoldwaveFabric(data.goldwave_fabric || {});
    renderFreeSwarm(data.free_swarm || {});
    renderPublish(data.publish || {});
  } catch (_) {}
}

function updateFlowGraph(graph) {
  latestFlowGraph = graph;
  const st = document.getElementById("flowStats");
  if (!graph || !st) return;
  const ic = graph.interchange || {};
  st.textContent = `${ic.msgs_1h || 0} MSGS/1H · ${ic.msgs_24h || 0} MSGS/24H · MAX ${ic.active_depth_max || "D0"} · ${ic.free_calls_24h || 0} FREE CALLS`;
  if (flowTargetFps === 0) drawFlowFrame(performance.now());
}

function drawFlowFrame(ts) {
  const canvas = document.getElementById("flowCanvas");
  if (!canvas || !latestFlowGraph) return;
  const dpr = Math.min(window.devicePixelRatio || 1, 2);
  const w = canvas.clientWidth || 900;
  const h = canvas.clientHeight || 310;
  if (canvas.width !== Math.round(w * dpr) || canvas.height !== Math.round(h * dpr)) {
    canvas.width = Math.round(w * dpr);
    canvas.height = Math.round(h * dpr);
  }
  const ctx = canvas.getContext("2d");
  if (!ctx) return;
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, w, h);

  const g = latestFlowGraph;
  const bnds = g.boundaries || [];
  const agents = g.agents || [];
  const edges = g.edges || [];
  const xRoot = Math.max(92, w * 0.11);
  const xBnd = w * 0.44;
  const xAgent = Math.min(w - 135, w * 0.78);
  const pos = {};
  flowNodesLayout = [];

  pos[g.root.id] = { x: xRoot, y: h * 0.5, r: 22, data: g.root, kind: "root" };
  flowNodesLayout.push(pos[g.root.id]);

  bnds.forEach((b, i) => {
    const y = ((i + 0.5) / Math.max(1, bnds.length)) * (h - 40) + 20;
    pos[b.id] = { x: xBnd, y, r: 14 + b.activity * 5, data: b, kind: "boundary" };
    flowNodesLayout.push(pos[b.id]);
  });

  agents.forEach((a, i) => {
    const y = ((i + 0.5) / Math.max(1, agents.length)) * (h - 36) + 18;
    pos[a.id] = { x: xAgent, y, r: 11 + a.activity * 6, data: a, kind: "agent" };
    flowNodesLayout.push(pos[a.id]);
  });

  const stealth = document.body.classList.contains("stealth");
  const t = stealth ? 0 : flowPhase;

  for (const e of edges) {
    const p1 = pos[e.from], p2 = pos[e.to];
    if (!p1 || !p2) continue;
    const hot = Math.max(0.15, Math.min(1.0, Number(e.intensity || 0.25)));
    const hovered = flowHoverNode && (flowHoverNode.data.id === e.from || flowHoverNode.data.id === e.to);
    const alpha = hovered ? 0.92 : (0.18 + hot * 0.55);
    const c1x = p1.x + (p2.x - p1.x) * 0.48;
    const c2x = p1.x + (p2.x - p1.x) * 0.52;

    ctx.save();
    ctx.beginPath();
    ctx.moveTo(p1.x, p1.y);
    ctx.bezierCurveTo(c1x, p1.y, c2x, p2.y, p2.x, p2.y);
    ctx.strokeStyle = e.color || "#14f1d9";
    ctx.globalAlpha = alpha;
    ctx.lineWidth = hovered ? 3.0 : (1.1 + hot * 2.2);
    if (hot > 0.6 && !stealth) {
      ctx.shadowColor = e.color || "#14f1d9";
      ctx.shadowBlur = 10 * hot;
    }
    ctx.stroke();

    if (!stealth) {
      const count = hot >= 0.8 ? 3 : (hot >= 0.45 ? 2 : 1);
      const speed = 0.22 + hot * 0.68;
      for (let k = 0; k < count; k++) {
        const u = ((t * speed) + (k / count)) % 1.0;
        const mu = 1 - u;
        const px = mu*mu*mu*p1.x + 3*mu*mu*u*c1x + 3*mu*u*u*c2x + u*u*u*p2.x;
        const py = mu*mu*mu*p1.y + 3*mu*mu*u*p1.y + 3*mu*u*u*p2.y + u*u*u*p2.y;
        ctx.beginPath();
        ctx.arc(px, py, 2.2 + hot * 2.4, 0, Math.PI * 2);
        ctx.fillStyle = "#ffffff";
        ctx.globalAlpha = 0.45 + hot * 0.55;
        ctx.shadowColor = e.color || "#14f1d9";
        ctx.shadowBlur = 12;
        ctx.fill();
      }
    }
    ctx.restore();
  }

  for (const node of flowNodesLayout) {
    const d = node.data;
    const hot = Math.max(0.15, Math.min(1.0, Number(d.activity || 0.25)));
    const col = d.color || "#14f1d9";
    const pulse = stealth ? 1 : (1 + Math.sin(t * (2.5 + hot * 4.5)) * 0.08 * hot);
    const rr = node.r * pulse;

    ctx.save();
    ctx.beginPath();
    ctx.arc(node.x, node.y, rr + 5 + hot * 6, 0, Math.PI * 2);
    ctx.fillStyle = col;
    ctx.globalAlpha = 0.08 + hot * 0.16;
    ctx.fill();

    ctx.beginPath();
    ctx.arc(node.x, node.y, rr, 0, Math.PI * 2);
    ctx.fillStyle = "#0a1020";
    ctx.globalAlpha = 0.96;
    ctx.fill();
    ctx.lineWidth = 2.2;
    ctx.strokeStyle = col;
    ctx.shadowColor = col;
    ctx.shadowBlur = stealth ? 0 : (8 + hot * 14);
    ctx.stroke();
    ctx.restore();

    ctx.save();
    ctx.font = "700 10px ui-monospace, Consolas, monospace";
    ctx.fillStyle = col;
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillText(d.depth || d.max_depth || "D0", node.x, node.y);

    if (node.kind === "root") {
      ctx.font = "700 11px ui-monospace, Consolas, monospace";
      ctx.fillStyle = "#eef2ff";
      ctx.fillText(d.label || "NPG PROJECT", node.x, node.y + rr + 14);
      ctx.font = "10px ui-monospace, Consolas, monospace";
      ctx.fillStyle = "#8b9bb8";
      ctx.fillText(d.sublabel || "", node.x, node.y + rr + 27);
    } else if (node.kind === "boundary") {
      ctx.textAlign = "center";
      ctx.font = "600 10.5px Segoe UI, system-ui, sans-serif";
      ctx.fillStyle = "#eef2ff";
      const lockTag = d.freeze_count > 0 ? " 🔒" : "";
      ctx.fillText(`${d.label}${lockTag}`, node.x, node.y - rr - 8);
    } else {
      ctx.textAlign = "left";
      ctx.font = "700 11px ui-monospace, Consolas, monospace";
      ctx.fillStyle = col;
      const head = `${String(d.seat || "").toUpperCase()} · ${d.role || "seat"} [${d.phase}]`;
      ctx.fillText(head, node.x + rr + 10, node.y - 6);
      ctx.font = "10px Segoe UI, system-ui, sans-serif";
      ctx.fillStyle = "#b8c7e0";
      const taskTxt = (d.task || "").length > 42 ? (d.task || "").slice(0, 41) + "…" : (d.task || "");
      ctx.fillText(taskTxt, node.x + rr + 10, node.y + 8);
    }
    ctx.restore();
  }
}

function flowLoop(ts) {
  requestAnimationFrame(flowLoop);
  if (document.hidden || flowTargetFps <= 0) return;
  const minDt = 1000 / flowTargetFps;
  if (ts - flowLastFrameTs < minDt) return;
  const dt = Math.min(0.1, (ts - (flowLastFrameTs || ts)) / 1000);
  flowLastFrameTs = ts;
  flowPhase += dt;
  drawFlowFrame(ts);
}
requestAnimationFrame(flowLoop);

const flowCanvasEl = document.getElementById("flowCanvas");
const flowTipEl = document.getElementById("flowTip");
if (flowCanvasEl && flowTipEl) {
  flowCanvasEl.addEventListener("mousemove", ev => {
    const rect = flowCanvasEl.getBoundingClientRect();
    const mx = ev.clientX - rect.left, my = ev.clientY - rect.top;
    let hit = null;
    for (const n of flowNodesLayout) {
      if (Math.hypot(mx - n.x, my - n.y) <= n.r + 12) { hit = n; break; }
    }
    flowHoverNode = hit;
    if (!hit) { flowTipEl.style.display = "none"; return; }
    const d = hit.data;
    if (hit.kind === "agent") {
      flowTipEl.innerHTML = `<b style="color:${esc(d.color)}">${esc(d.seat.toUpperCase())}</b> (${esc(d.role)} · ${esc(d.depth)} · ${esc(d.phase)})<br>Repo: ${esc(d.repo_id)}<br>${esc(d.task)}<br><span style="color:var(--muted)">Updated ${fmtRelTime(d.updated_utc)}</span>`;
    } else if (hit.kind === "boundary") {
      flowTipEl.innerHTML = `<b style="color:${esc(d.color)}">${esc(d.label)}</b> (${esc(d.max_depth)})<br>Active seats: ${d.active_count} · Freezes: ${d.freeze_count} · Open items: ${d.open_items}`;
    } else {
      flowTipEl.innerHTML = `<b style="color:var(--teal)">${esc(d.label)}</b><br>${esc(d.sublabel)}`;
    }
    flowTipEl.style.display = "block";
    flowTipEl.style.left = `${Math.min(rect.width - 280, Math.max(8, mx + 14))}px`;
    flowTipEl.style.top = `${Math.min(rect.height - 90, Math.max(8, my - 10))}px`;
  });
  flowCanvasEl.addEventListener("mouseleave", () => { flowHoverNode = null; flowTipEl.style.display = "none"; });
}
document.getElementById("fpsBtn")?.addEventListener("click", e => {
  const idx = (FLOW_FPS_CYCLE.indexOf(flowTargetFps) + 1) % FLOW_FPS_CYCLE.length;
  flowTargetFps = FLOW_FPS_CYCLE[idx];
  e.target.textContent = flowTargetFps > 0 ? `${flowTargetFps} Hz` : "STATIC";
  drawFlowFrame(performance.now());
});

function syncCalReadout() {
  const val = Number(document.getElementById("calRange").value);
  const lbl = document.getElementById("calPctLabel");
  const hint = document.getElementById("calInvertHint");
  document.getElementById("calModeLeft").classList.toggle("active", calInputMode === "remaining");
  document.getElementById("calModeUsed").classList.toggle("active", calInputMode === "used");
  if (calInputMode === "used") {
    const rem = Math.max(0, Math.min(100, 100 - val));
    lbl.innerHTML = `Vendor UI % USED: <b id="calPctOut" style="color:var(--amber)">${val}% used</b>`;
    hint.style.display = "block";
    hint.textContent = `Auto-inverted: saves ${rem}% REMAINING into alloc_watch & LIVE_ALLOC.md`;
  } else {
    lbl.innerHTML = `Remaining Allocation: <b id="calPctOut" style="color:var(--teal)">${val}%</b>`;
    hint.style.display = "none";
  }
}

window.quickCal = async function(platform, pct, resetHours) {
  const resp = await fetch("/api/anchor", {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-HZM-Token": CSRF_TOKEN },
    body: JSON.stringify({ platform, remaining_pct: pct, reset_in_hours: resetHours }),
  });
  if (resp.ok) await refresh();
};

window.recoverLocal = async function(target) {
  const resp = await fetch("/api/recover", {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-HZM-Token": CSRF_TOKEN },
    body: JSON.stringify({ target }),
  });
  if (resp.ok) await refresh();
};

window.openCal = function(platform, label, currentPct) {
  activeCalPlatform = platform;
  document.getElementById("calTitle").textContent = `Calibrate ${label}`;
  const rng = document.getElementById("calRange");
  calInputMode = platform === "anthropic" ? "used" : "remaining";
  const cur = Math.round(currentPct);
  rng.value = calInputMode === "used" ? Math.max(0, Math.min(100, 100 - cur)) : cur;
  syncCalReadout();
  document.getElementById("calReset").value = "";
  const noteEl = document.getElementById("calNote");
  if (noteEl) noteEl.value = "";
  document.getElementById("calModal").classList.add("open");
};

document.getElementById("calModeLeft").addEventListener("click", () => {
  if (calInputMode === "remaining") return;
  const rng = document.getElementById("calRange");
  rng.value = Math.max(0, Math.min(100, 100 - Number(rng.value)));
  calInputMode = "remaining";
  syncCalReadout();
});
document.getElementById("calModeUsed").addEventListener("click", () => {
  if (calInputMode === "used") return;
  const rng = document.getElementById("calRange");
  rng.value = Math.max(0, Math.min(100, 100 - Number(rng.value)));
  calInputMode = "used";
  syncCalReadout();
});
document.getElementById("calRange").addEventListener("input", () => syncCalReadout());
document.getElementById("calCancel").addEventListener("click", () => {
  document.getElementById("calModal").classList.remove("open");
});
document.getElementById("calSave").addEventListener("click", async () => {
  if (!activeCalPlatform) return;
  const rawVal = Number(document.getElementById("calRange").value);
  const pct = calInputMode === "used" ? Math.max(0, Math.min(100, 100 - rawVal)) : rawVal;
  const resetRaw = document.getElementById("calReset").value.trim();
  const noteRaw = (document.getElementById("calNote")?.value || "").trim();
  const payload = { platform: activeCalPlatform, remaining_pct: pct };
  if (resetRaw) payload.reset_in_hours = Number(resetRaw);
  if (noteRaw) payload.note = noteRaw;
  const resp = await fetch("/api/anchor", {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-HZM-Token": CSRF_TOKEN },
    body: JSON.stringify(payload),
  });
  if (resp.ok) {
    document.getElementById("calModal").classList.remove("open");
    await refresh();
  }
});

document.getElementById("toggleHuman")?.addEventListener("click", () => toggleTriadPane("paneHuman", "toggleHuman", "humanChev"));
document.getElementById("toggleDirected")?.addEventListener("click", () => toggleTriadPane("paneDirected", "toggleDirected", "directedChev"));
document.getElementById("toggleAiOnly")?.addEventListener("click", () => {
  toggleTriadPane("paneAiOnly", "toggleAiOnly", "aiOnlyChev");
  refresh();
});
document.getElementById("beastToggle").addEventListener("click", () => {
  document.getElementById("beastDrawer").classList.toggle("open");
  refresh();
});
document.getElementById("refreshBtn").addEventListener("click", () => refresh());
document.getElementById("themeBtn").addEventListener("click", e => {
  document.body.classList.toggle("stealth");
  e.target.textContent = document.body.classList.contains("stealth") ? "RGB: STEALTH" : "RGB: SPECTRUM";
});
document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });

refresh();
setInterval(refresh, 3000);
</script>
</body>
</html>
"""


def _is_allowed_host_header(raw_host: str | None) -> bool:
    """Strictly validate HTTP Host header against ALLOWED_LOOPBACK_HOSTS to block DNS rebinding."""
    if not raw_host:
        return False
    val = raw_host.strip()
    if not val or any(ch in val for ch in (" ", "\t", "\r", "\n", ",", "@", "/")):
        return False
    if val.startswith("["):
        end = val.find("]")
        if end < 0:
            return False
        host_part = val[1:end].lower()
        rest = val[end + 1 :]
        if rest:
            if not rest.startswith(":") or not rest[1:].isdigit():
                return False
            port_num = int(rest[1:])
            if not (1 <= port_num <= 65535):
                return False
    elif val.count(":") == 1:
        host_part, port_str = val.rsplit(":", 1)
        host_part = host_part.lower()
        if not port_str.isdigit() or not (1 <= int(port_str) <= 65535):
            return False
    else:
        host_part = val.lower()
    return host_part in ALLOWED_LOOPBACK_HOSTS


def make_handler(
    root: Path,
    csrf_token: str,
    cache: _CacheBox,
    *,
    instance_id: str = "",
    shutdown_token: str = "",
    shutdown_cb: Callable[[], None] | None = None,
) -> type[http.server.BaseHTTPRequestHandler]:
    html_bytes = HUD_HTML.replace("__CSRF_TOKEN__", csrf_token).encode("utf-8")

    class _HUDHandler(http.server.BaseHTTPRequestHandler):
        def _write_body(self, code: int, content_type: str, raw: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Type", f"{content_type}; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _send_json(self, code: int, payload: dict[str, Any]) -> None:
            # Every JSON endpoint leaves through sanitize_payload (the one outbound choke point).
            self._write_body(code, "application/json",
                             json.dumps(sanitize_payload(payload), ensure_ascii=False).encode("utf-8"))

        def _send_text(self, code: int, content_type: str, text: str) -> None:
            self._write_body(code, content_type, hzm_paths.redact_secrets(text).encode("utf-8"))

        def _check_host(self) -> bool:
            if not _is_allowed_host_header(self.headers.get("Host")):
                self._send_json(403, {"error": "forbidden Host header"})
                return False
            return True

        def do_GET(self) -> None:
            if not self._check_host():
                return
            path = urllib.parse.urlsplit(self.path).path
            if path in ("/", "/index.html"):
                self._write_body(200, "text/html", html_bytes)  # static page shell; data comes via /api
                return
            if path == "/api/health":
                self._send_json(
                    200,
                    {
                        "app": HUD_APP_ID,
                        "instance_id": instance_id,
                        "pid": os.getpid(),
                        "root": str(root),
                    },
                )
                return
            if path == "/api/state":
                self._send_json(200, collect_telemetry(root, cache=cache))
                return
            if path == "/api/graph":
                tel = collect_telemetry(root, cache=cache)
                self._send_json(200, {"utc": tel["utc"], "signal_graph": tel["signal_graph"]})
                return
            if path == "/api/triad":
                tel = collect_telemetry(root, cache=cache)
                qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                if qs.get("format", [""])[0].lower() == "text":
                    self._send_text(200, "text/plain", str(tel["triad"].get("dense_summary") or "") + "\n")
                    return
                self._send_json(
                    200,
                    {
                        "utc": tel["utc"],
                        "workspace_name": tel["workspace_name"],
                        "triad": tel["triad"],
                    },
                )
                return
            if path == "/api/alloc.md":
                snap = alloc_watch.write_live_snapshot(root)
                self._send_text(200, "text/markdown", str(snap.get("markdown") or ""))
                return
            self._send_json(404, {"error": "not found"})

        def do_POST(self) -> None:
            if not self._check_host():
                return
            path = urllib.parse.urlsplit(self.path).path
            if path == "/api/shutdown":
                supplied = (self.headers.get("X-HZM-Shutdown-Token") or "").strip()
                if not shutdown_token or not hmac.compare_digest(supplied, shutdown_token):
                    self._send_json(403, {"error": "invalid shutdown token"})
                    return
                self._send_json(
                    200,
                    {"status": "shutting_down", "instance_id": instance_id, "pid": os.getpid()},
                )
                if shutdown_cb is not None:
                    threading.Thread(target=shutdown_cb, daemon=True).start()
                return
            if path == "/api/recover":
                supplied = (self.headers.get("X-HZM-Token") or "").strip()
                if not hmac.compare_digest(supplied, csrf_token):
                    self._send_json(403, {"error": "invalid CSRF token"})
                    return
                try:
                    length = int(self.headers.get("Content-Length") or "0")
                    if length <= 0 or length > 2048:
                        raise ValueError("Invalid body length")
                    body = json.loads(self.rfile.read(length).decode("utf-8"))
                    target = str(body.get("target") or "").strip().lower()
                    if target not in ("reprobe", "ollama", "goldwave"):
                        raise ValueError(f"Unsupported HUD recovery target: {target!r}")
                    res = cross_invoke.recover_local_service(root, target)
                    # Clear cached seat_health so next poll reflects fresh state immediately
                    with cache._lock:
                        cache._items.pop("seat_health", None)
                        cache._items.pop("goldwave_fabric", None)
                except (ValueError, TypeError, KeyError) as exc:
                    self._send_json(400, {"error": hzm_paths.cli_error_text(exc)})
                    return
                self._send_json(200, res)
                return
            if path != "/api/anchor":
                self._send_json(404, {"error": "not found"})
                return
            supplied = (self.headers.get("X-HZM-Token") or "").strip()
            if not hmac.compare_digest(supplied, csrf_token):
                self._send_json(403, {"error": "invalid CSRF token"})
                return
            try:
                length = int(self.headers.get("Content-Length") or "0")
                if length <= 0 or length > 8192:
                    raise ValueError("Invalid body length")
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                platform = str(body.get("platform") or "").strip()
                pct = float(body.get("remaining_pct"))
                reset_h = body.get("reset_in_hours")
                note = hzm_paths.redact_clip(str(body.get("note") or "").strip(), 120, keep="head")
                res = alloc_watch.set_anchor(
                    root,
                    platform=platform,
                    remaining_pct=pct,
                    reset_in_hours=float(reset_h) if reset_h is not None else None,
                    note=note,
                    source="cockpit_hud",
                )
            except (ValueError, TypeError, KeyError) as exc:
                self._send_json(400, {"error": hzm_paths.cli_error_text(exc)})
                return
            self._send_json(200, res)

        def log_message(self, format: str, *args: Any) -> None:
            return

    return _HUDHandler


def _pid_file(root: Path) -> Path:
    return root / "audit_lane" / "cockpit_hud.pid"


def _url_host(host: str) -> str:
    return f"[{host}]" if ":" in host and not host.startswith("[") else host


def _is_port_live(host: str, port: int, timeout: float = 0.4) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _probe_hud_health(host: str, port: int, timeout: float = 0.6) -> dict[str, Any] | None:
    """Return verified HUD health dict from ``GET /api/health``, or ``None`` if unreachable/non-HUD."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    url = f"http://{_url_host(host)}:{port}/api/health"
    try:
        with opener.open(url, timeout=timeout) as resp:
            if getattr(resp, "status", 200) != 200:
                return None
            data = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError, TypeError):
        return None
    if not isinstance(data, dict) or data.get("app") != HUD_APP_ID:
        return None
    return data


def _request_hud_shutdown(host: str, port: int, shutdown_token: str, timeout: float = 1.5) -> bool:
    """Send token-authenticated ``POST /api/shutdown`` to a verified loopback HUD instance."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(
        f"http://{_url_host(host)}:{port}/api/shutdown",
        data=b"",
        headers={"X-HZM-Shutdown-Token": shutdown_token},
        method="POST",
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            if getattr(resp, "status", 200) != 200:
                return False
            data = json.loads(resp.read().decode("utf-8"))
            return isinstance(data, dict) and data.get("status") == "shutting_down"
    except (urllib.error.URLError, OSError, ValueError, TypeError):
        return False


def _write_pid_file(
    root: Path,
    pid: int,
    host: str,
    port: int,
    *,
    instance_id: str = "",
    shutdown_token: str = "",
) -> None:
    pf = _pid_file(root)
    pf.parent.mkdir(parents=True, exist_ok=True)
    if pf.is_symlink():
        return
    hzm_paths.atomic_write_json(
        pf,
        {
            "app": HUD_APP_ID,
            "pid": pid,
            "host": host,
            "port": port,
            "instance_id": instance_id,
            "shutdown_token": shutdown_token,
            "utc": hzm_paths.utc_now_str(),
        },
    )
    if os.name != "nt":
        try:
            os.chmod(pf, 0o600)
        except OSError:
            pass


def _stop_daemon_detailed(root: Path, *, wait_timeout: float = 3.0) -> tuple[int, str]:
    """Stop a verified HUD instance via ``POST /api/shutdown``; never blindly kills an unverified PID."""
    pf = _pid_file(root)
    if not pf.is_file() or pf.is_symlink():
        print("Harmonizer HUD is not tracked as running (no PID file).")
        return 0, "not_running"
    try:
        info = json.loads(pf.read_text(encoding="utf-8"))
        pid = int(info.get("pid") or 0)
        host = str(info.get("host") or "").strip().lower()
        port = int(info.get("port") or 0)
        instance_id = str(info.get("instance_id") or "").strip()
        shutdown_token = str(info.get("shutdown_token") or "").strip()
    except (OSError, ValueError, TypeError, AttributeError):
        pid, host, port, instance_id, shutdown_token = 0, "", 0, "", ""

    if pid <= 0 or port <= 0 or host not in ALLOWED_LOOPBACK_HOSTS or not instance_id or not shutdown_token:
        print(
            f"error: stale or unverified HUD PID file at {pf} (missing instance identity/token); "
            "refused blind PID termination.",
            file=sys.stderr,
        )
        return 1, "stale_identity"

    health = _probe_hud_health(host, port, timeout=0.6)
    if (
        health is None
        or str(health.get("instance_id") or "") != instance_id
        or int(health.get("pid") or -1) != pid
    ):
        print(
            f"error: HUD identity mismatch on {host}:{port} (saved pid={pid}, instance={instance_id[:8]}); "
            f"refused blind PID termination. Remove stale {pf} after confirming no HUD is running.",
            file=sys.stderr,
        )
        return 1, "stale_identity"

    if not _request_hud_shutdown(host, port, shutdown_token, timeout=1.5):
        print(
            f"error: verified HUD at {host}:{port} (pid={pid}) rejected or failed shutdown request.",
            file=sys.stderr,
        )
        return 1, "shutdown_failed"

    deadline = time.monotonic() + wait_timeout
    while time.monotonic() < deadline:
        cur = _probe_hud_health(host, port, timeout=0.3)
        if cur is None or str(cur.get("instance_id") or "") != instance_id:
            try:
                if pf.is_file() and json.loads(pf.read_text(encoding="utf-8")).get("instance_id") == instance_id:
                    pf.unlink(missing_ok=True)
            except (OSError, ValueError):
                pass
            print(f"Stopped Harmonizer Live Alloc HUD (pid={pid}, instance={instance_id[:8]}).")
            return 0, "stopped"
        time.sleep(0.08)

    print(
        f"error: HUD at {host}:{port} (pid={pid}) did not finish shutting down within {wait_timeout:.1f}s.",
        file=sys.stderr,
    )
    return 1, "shutdown_failed"


def _stop_daemon(root: Path, *, wait_timeout: float = 3.0) -> int:
    code, _status = _stop_daemon_detailed(root, wait_timeout=wait_timeout)
    return code


def _pick_silent_python() -> str:
    if os.name == "nt":
        sibling = Path(sys.executable).with_name("pythonw.exe")
        if sibling.is_file():
            return str(sibling)
        found = shutil.which("pythonw")
        if found:
            return found
    return sys.executable


def _terminate_child(proc: subprocess.Popen[Any]) -> None:
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=1.5)
    except (OSError, subprocess.TimeoutExpired):
        try:
            proc.kill()
            proc.wait(timeout=1.0)
        except (OSError, subprocess.TimeoutExpired):
            pass


_HUD_SCRIPT_RE = re.compile(r"""(?:^|[\s"'\\/])cockpit_hud\.py(?:$|[\s"'])""", re.IGNORECASE)
_PYTHON_EXE_RE = re.compile(r"^(?:pythonw?|py|uv)(?:\d+(?:\.\d+)*)?(?:\.exe)?$", re.IGNORECASE)


def _is_cockpit_hud_cmdline(cmdline: str) -> bool:
    """Return True only when an OS command line clearly runs ``cockpit_hud.py`` via Python."""
    text = (cmdline or "").strip()
    if not text or not _HUD_SCRIPT_RE.search(text):
        return False
    if text.startswith('"'):
        end_quote = text.find('"', 1)
        exe_token = text[1:end_quote] if end_quote > 1 else text.strip('"')
        rest = text[end_quote + 1 :] if end_quote > 1 else ""
    else:
        parts = text.split(None, 1)
        exe_token = parts[0]
        rest = parts[1] if len(parts) > 1 else ""
    exe_name = Path(exe_token).name
    if not _PYTHON_EXE_RE.fullmatch(exe_name):
        return False
    return not re.search(r"(?:^|\s)-m\s+(?:pytest|unittest)(?:\s|$)", rest, re.IGNORECASE)


def _get_process_cmdline(pid: int) -> str | None:
    """Return the OS command line for ``pid`` (excluding self), or ``None`` if unavailable."""
    if pid <= 0 or pid == os.getpid():
        return None
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}').CommandLine",
                ],
                capture_output=True,
                text=True,
                timeout=4.0,
                creationflags=flags,
                check=False,
            )
            if proc.returncode == 0:
                out = (proc.stdout or "").strip()
                return out or None
        except (OSError, subprocess.TimeoutExpired):
            return None
        return None
    proc_cmdline = Path(f"/proc/{int(pid)}/cmdline")
    try:
        if proc_cmdline.is_file():
            raw = proc_cmdline.read_bytes()
            parts = [p.decode("utf-8", errors="replace") for p in raw.split(b"\x00") if p]
            return " ".join(parts) if parts else None
    except OSError:
        pass
    try:
        proc = subprocess.run(
            ["ps", "-p", str(int(pid)), "-o", "args="],
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
        if proc.returncode == 0:
            out = (proc.stdout or "").strip()
            return out or None
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None


def _is_verified_hud_process(pid: int) -> bool:
    """Return True only if ``pid`` is a live OS process running ``cockpit_hud.py``."""
    if pid <= 0 or pid == os.getpid():
        return False
    cmdline = _get_process_cmdline(pid)
    return _is_cockpit_hud_cmdline(cmdline or "")


def _host_matches_bind_addr(host: str, bind_addr: str) -> bool:
    h = host.strip().lower().strip("[]")
    b = bind_addr.strip().lower().strip("[]")
    if b in ("0.0.0.0", "::", "*"):
        return True
    if h == "localhost":
        return b in ("127.0.0.1", "::1", "localhost")
    return b == h


def _find_listening_pids(host: str, port: int) -> list[int]:
    """Return non-self PIDs currently listening on ``(host, port)``."""
    pids: list[int] = []
    seen: set[int] = set()
    self_pid = os.getpid()
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.run(
                ["netstat", "-ano"],
                capture_output=True,
                text=True,
                timeout=4.0,
                creationflags=flags,
                check=False,
            )
            if proc.returncode == 0:
                for line in (proc.stdout or "").splitlines():
                    parts = line.split()
                    if len(parts) < 5 or parts[0].upper() != "TCP" or parts[3].upper() != "LISTENING":
                        continue
                    local = parts[1]
                    if ":" not in local:
                        continue
                    addr_part, port_part = local.rsplit(":", 1)
                    if port_part != str(int(port)) or not _host_matches_bind_addr(host, addr_part):
                        continue
                    try:
                        pid = int(parts[4])
                    except ValueError:
                        continue
                    if pid > 0 and pid != self_pid and pid not in seen:
                        seen.add(pid)
                        pids.append(pid)
        except (OSError, subprocess.TimeoutExpired):
            return []
        return pids

    try:
        proc = subprocess.run(
            ["lsof", "-nP", f"-iTCP:{int(port)}", "-sTCP:LISTEN", "-t"],
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
        if proc.returncode == 0:
            for line in (proc.stdout or "").splitlines():
                try:
                    pid = int(line.strip())
                except ValueError:
                    continue
                if pid > 0 and pid != self_pid and pid not in seen:
                    seen.add(pid)
                    pids.append(pid)
    except (OSError, subprocess.TimeoutExpired):
        return []
    return pids


def _terminate_verified_hud_pid(pid: int, *, wait_timeout: float = 3.0) -> bool:
    """Terminate ``pid`` by PID strictly after verifying it is a ``cockpit_hud.py`` process."""
    if not _is_verified_hud_process(pid):
        return False
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            subprocess.run(
                ["taskkill", "/PID", str(int(pid)), "/T", "/F"],
                capture_output=True,
                text=True,
                timeout=5.0,
                creationflags=flags,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return False
    else:
        try:
            os.kill(int(pid), signal.SIGTERM)
        except ProcessLookupError:
            return True
        except OSError:
            return False
        half = time.monotonic() + min(wait_timeout * 0.5, 1.5)
        while time.monotonic() < half:
            if _get_process_cmdline(pid) is None:
                return True
            time.sleep(0.08)
        try:
            os.kill(int(pid), signal.SIGKILL)
        except ProcessLookupError:
            return True
        except OSError:
            pass

    deadline = time.monotonic() + wait_timeout
    while time.monotonic() < deadline:
        if _get_process_cmdline(pid) is None:
            return True
        time.sleep(0.08)
    return _get_process_cmdline(pid) is None


def _wait_for_port_free(host: str, port: int, *, wait_timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + wait_timeout
    while time.monotonic() < deadline:
        if not _is_port_live(host, port, timeout=0.25):
            return True
        time.sleep(0.08)
    return not _is_port_live(host, port, timeout=0.25)


def _read_pid_file_info(root: Path) -> dict[str, Any]:
    pf = _pid_file(root)
    if not pf.is_file() or pf.is_symlink():
        return {}
    try:
        raw = json.loads(pf.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _replace_running_hud(
    root: Path,
    host: str,
    port: int,
    *,
    wait_timeout: float = 3.0,
) -> tuple[bool, list[int], str]:
    """Stop or terminate any verified running HUD instance so a fresh launch can replace it.

    Returns ``(ok, stopped_pids, error_message)``. Refuses to terminate any non-HUD listener.
    """
    saved = _read_pid_file_info(root)
    saved_pid = int(saved.get("pid") or 0) if str(saved.get("pid") or "").isdigit() else 0
    saved_host = str(saved.get("host") or "").strip().lower()
    saved_port = int(saved.get("port") or 0) if str(saved.get("port") or "").isdigit() else 0
    saved_inst = str(saved.get("instance_id") or "").strip()
    saved_token = str(saved.get("shutdown_token") or "").strip()
    stopped_pids: list[int] = []

    def _record(pid: int) -> None:
        if pid > 0 and pid not in stopped_pids:
            stopped_pids.append(pid)

    def _clear_pid_file(expected_pid: int = 0, expected_inst: str = "") -> None:
        pf = _pid_file(root)
        if not pf.is_file() or pf.is_symlink():
            return
        try:
            cur = json.loads(pf.read_text(encoding="utf-8"))
            if not isinstance(cur, dict):
                return
            cur_pid_raw = str(cur.get("pid") or "")
            cur_pid = int(cur_pid_raw) if cur_pid_raw.isdigit() else 0
            if (expected_inst and str(cur.get("instance_id") or "") == expected_inst) or (
                expected_pid and cur_pid == expected_pid
            ):
                pf.unlink(missing_ok=True)
        except (OSError, ValueError, TypeError):
            pass

    existing = _probe_hud_health(host, port, timeout=0.5)
    if existing is not None:
        existing_pid = int(existing.get("pid") or 0)
        existing_inst = str(existing.get("instance_id") or "").strip()
        graceful_done = False
        if (
            saved_token
            and saved_inst
            and saved_inst == existing_inst
            and _request_hud_shutdown(host, port, saved_token, timeout=1.5)
            and _wait_for_port_free(host, port, wait_timeout=min(wait_timeout, 2.0))
        ):
            graceful_done = True
            _record(existing_pid)
            _clear_pid_file(expected_pid=existing_pid, expected_inst=existing_inst)
        if not graceful_done:
            candidates: list[int] = []
            if existing_pid > 0:
                candidates.append(existing_pid)
            for lpid in _find_listening_pids(host, port):
                if lpid not in candidates:
                    candidates.append(lpid)
            for cpid in candidates:
                if _terminate_verified_hud_pid(cpid, wait_timeout=wait_timeout):
                    _record(cpid)
                    _clear_pid_file(expected_pid=cpid, expected_inst=existing_inst)
            if not _wait_for_port_free(host, port, wait_timeout=wait_timeout):
                return (
                    False,
                    stopped_pids,
                    f"error: running HUD on {host}:{port} (pid={existing_pid}) could not be stopped.",
                )
    elif _is_port_live(host, port, timeout=0.4):
        candidates = list(_find_listening_pids(host, port))
        if saved_pid > 0 and saved_port == port and saved_pid not in candidates:
            candidates.append(saved_pid)
        verified = [cpid for cpid in candidates if _is_verified_hud_process(cpid)]
        if not verified:
            return (
                False,
                [],
                f"error: port {host}:{port} is already occupied by a non-HUD listener; refusing to launch.",
            )
        for cpid in verified:
            if _terminate_verified_hud_pid(cpid, wait_timeout=wait_timeout):
                _record(cpid)
                _clear_pid_file(expected_pid=cpid)
        if not _wait_for_port_free(host, port, wait_timeout=wait_timeout):
            return (
                False,
                stopped_pids,
                f"error: previous HUD on {host}:{port} did not release port within {wait_timeout:.1f}s.",
            )

    # Also stop any tracked verified HUD for this root running on another port or before port bind.
    if saved_pid > 0 and saved_pid not in stopped_pids and _is_verified_hud_process(saved_pid):
        stopped_other = False
        if (
            saved_host in ALLOWED_LOOPBACK_HOSTS
            and saved_port > 0
            and saved_inst
            and saved_token
        ):
            other_health = _probe_hud_health(saved_host, saved_port, timeout=0.4)
            if (
                other_health is not None
                and str(other_health.get("instance_id") or "") == saved_inst
                and _request_hud_shutdown(saved_host, saved_port, saved_token, timeout=1.5)
            ):
                _wait_for_port_free(saved_host, saved_port, wait_timeout=min(wait_timeout, 2.0))
                stopped_other = True
        if not stopped_other:
            stopped_other = _terminate_verified_hud_pid(saved_pid, wait_timeout=wait_timeout)
        if stopped_other:
            _record(saved_pid)
            _clear_pid_file(expected_pid=saved_pid, expected_inst=saved_inst)

    return True, stopped_pids, ""


def _spawn_detached(
    root: Path,
    host: str,
    port: int,
    *,
    open_browser: bool,
    wait_timeout: float = 4.5,
) -> int:
    url = f"http://{_url_host(host)}:{port}/"
    ok, stopped_pids, err_msg = _replace_running_hud(root, host, port, wait_timeout=min(wait_timeout, 3.0))
    if not ok:
        print(err_msg, file=sys.stderr)
        return 1
    if stopped_pids:
        pid_str = ", ".join(str(p) for p in stopped_pids)
        print(f"Stopped previous Harmonizer Live Alloc HUD (pid={pid_str}).")

    instance_id = secrets.token_hex(12)
    shutdown_token = secrets.token_urlsafe(24)
    exe = _pick_silent_python()
    cmd = [
        exe,
        "-B",
        str(Path(__file__).resolve()),
        "--root",
        str(root),
        "--host",
        host,
        "--port",
        str(port),
        "--no-browser",
        "--foreground",
    ]
    child_env = os.environ.copy()
    child_env[ENV_INSTANCE_ID] = instance_id
    child_env[ENV_SHUTDOWN_TOKEN] = shutdown_token
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
        "env": child_env,
    }
    if os.name == "nt":
        flags = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
        kwargs["creationflags"] = flags
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, **kwargs)
    deadline = time.monotonic() + wait_timeout
    confirmed: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            print(f"error: background HUD exited early (code {proc.returncode}).", file=sys.stderr)
            return 1
        health = _probe_hud_health(host, port, timeout=0.35)
        if health is not None and str(health.get("instance_id") or "") == instance_id:
            confirmed = health
            break
        time.sleep(0.1)
    if confirmed is None:
        _terminate_child(proc)
        print(
            f"error: background HUD did not answer /api/health with matching instance identity within "
            f"{wait_timeout:.1f}s; terminated unready child.",
            file=sys.stderr,
        )
        return 1
    confirmed_pid = int(confirmed.get("pid") or proc.pid)
    print(f"Harmonizer Live Alloc HUD running silently in background at {url} (pid={confirmed_pid})")
    if open_browser:
        webbrowser.open(url)
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="cockpit_hud.py",
        description="Live RGB Gaming-Spectrum AI Allocation & Campaign HUD (loopback-only).",
    )
    ap.add_argument("--root", default=None, help="Workspace root (default: HZM_ROOT or auto-discover).")
    ap.add_argument("--host", default=DEFAULT_HOST, help="Loopback bind host (default: 127.0.0.1).")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT, help="Port to listen on (default: 8787).")
    ap.add_argument("--no-browser", action="store_true", help="Do not auto-open browser tab on start.")
    ap.add_argument("--once", action="store_true", help="Print live JSON telemetry snapshot once and exit.")
    ap.add_argument("--triad", action="store_true", help="Print dense 3-lane orchestration triad (H1/H2/A3) and exit.")
    ap.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output for --triad.")
    ap.add_argument("--detach", action="store_true", help="Launch silently in the background and return.")
    ap.add_argument("--foreground", "--fg", action="store_true", help="Run in the current foreground console.")
    ap.add_argument("--stop", action="store_true", help="Stop the background HUD daemon.")
    ap.add_argument("--restart", action="store_true", help="Restart the silent background HUD daemon.")
    return ap


def main(argv: list[str] | None = None) -> int:
    hzm_paths.use_utf8_output()
    ap = build_parser()
    args = ap.parse_args(argv)
    root = hzm_paths.discover_root(args.root)

    if args.once:
        print(json.dumps(sanitize_payload(collect_telemetry(root)), indent=2, ensure_ascii=False))
        return 0

    if args.triad:
        tel = collect_telemetry(root)
        if args.as_json:
            print(json.dumps(sanitize_payload({"utc": tel["utc"], "workspace_name": tel["workspace_name"], "triad": tel["triad"]}), indent=2, ensure_ascii=False))
        else:
            print(tel["triad"]["dense_summary"])
        return 0

    if args.stop:
        return _stop_daemon(root)

    host = args.host.strip().lower()
    if host not in ALLOWED_LOOPBACK_HOSTS:
        print(f"error: refusing non-loopback host {args.host!r}; HUD is strictly local.", file=sys.stderr)
        return 2

    if args.restart:
        stop_code, stop_status = _stop_daemon_detailed(root)
        if stop_code != 0 or stop_status in ("stale_identity", "shutdown_failed"):
            return 1
        time.sleep(0.15)
        return _spawn_detached(root, host, args.port, open_browser=not args.no_browser)

    if args.detach and not args.foreground:
        return _spawn_detached(root, host, args.port, open_browser=not args.no_browser)

    csrf = secrets.token_urlsafe(24)
    instance_id = (os.environ.get(ENV_INSTANCE_ID) or "").strip() or secrets.token_hex(12)
    shutdown_token = (os.environ.get(ENV_SHUTDOWN_TOKEN) or "").strip() or secrets.token_urlsafe(24)
    cache = _CacheBox()
    server_box: list[http.server.ThreadingHTTPServer] = []

    def _shutdown_server() -> None:
        if server_box:
            server_box[0].shutdown()

    server = http.server.ThreadingHTTPServer(
        (host, args.port),
        make_handler(
            root,
            csrf,
            cache,
            instance_id=instance_id,
            shutdown_token=shutdown_token,
            shutdown_cb=_shutdown_server,
        ),
    )
    server_box.append(server)
    actual_port = int(server.server_address[1])
    _write_pid_file(
        root,
        os.getpid(),
        host,
        actual_port,
        instance_id=instance_id,
        shutdown_token=shutdown_token,
    )
    url = f"http://{_url_host(host)}:{actual_port}/"
    print(f"Harmonizer Live Alloc HUD running at {url} (Ctrl+C to stop)")
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        pf = _pid_file(root)
        try:
            if pf.is_file():
                saved = json.loads(pf.read_text(encoding="utf-8"))
                if saved.get("instance_id") == instance_id:
                    pf.unlink(missing_ok=True)
        except (OSError, ValueError):
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
