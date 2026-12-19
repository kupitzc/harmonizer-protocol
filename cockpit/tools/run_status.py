#!/usr/bin/env python3
"""Live lifecycle status for cross-seat calls (harmonizer.run_status.v1).

Each ``hzm call`` run directory (``.hzm/runs/<run_id>/``) gets a ``status.json`` that moves
through ``queued -> started -> working -> done | timeout | failed`` (plus ``queued_manual`` and
``dispatched_async`` for mailbox and async drivers). While the driver runs, a heartbeat thread
rewrites it every ``HZM_CALL_HEARTBEAT_SEC`` seconds (default 30) with elapsed seconds and output
*counters* (bytes, lines, last-output time). ``receipt.json`` is unchanged and still written at the end.

Leak-proof by construction: status.json never carries driver output or free-text errors. Every
write and every read goes through ``sanitize_status``, which keeps only allowlisted keys holding
IDs, enums, numbers and timestamps, redacts every remaining string, and fails closed if the
serialized document still matches a forbidden pattern.

Readers (``hzm runs``, the cockpit HUD) only read files; they never touch a running driver.
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hzm_paths import (
    atomic_write_json,
    has_forbidden_text,
    redact_clip,
    redact_secrets,
    runs_dir,
    utc_now_str,
)

STATUS_SCHEMA = "harmonizer.run_status.v1"
DEFAULT_HEARTBEAT_SEC = 30.0
ACTIVE_STATES = ("queued", "started", "working")
TERMINAL_STATES = ("done", "timeout", "failed", "queued_manual", "dispatched_async")
RECEIPT_TO_STATE = {
    "COMPLETED": "done",
    "TIMEOUT": "timeout",
    "FAILED": "failed",
    "QUEUED_MANUAL": "queued_manual",
    "DISPATCHED_ASYNC": "dispatched_async",
}
ERROR_KINDS = ("timeout", "interrupted", "driver_exit", "driver_error", "no_reply", "policy_refusal")
MAX_FIELD_CHARS = 160

# The only keys status.json may hold. Values must be str/int/float/bool/None (strings are clipped
# and redacted); "history" and "cleanup" have fixed inner shapes.
_SCALAR_KEYS = frozenset({
    "schema_version", "run_id", "from_seat", "to_seat", "repo_id", "role", "mode", "driver", "channel",
    "request_msg_id", "reply_msg_id", "timeout_sec", "started_utc", "heartbeat_sec", "state", "heartbeats",
    "heartbeat_utc", "elapsed_sec", "updated_utc", "pid", "kill_scope", "contained", "output_bytes",
    "output_lines", "last_output_utc", "receipt_status", "exit_code", "driver_elapsed_ms", "finished_utc",
    "error_kind", "bus_rejected", "withheld",
    *(f"{st}_utc" for st in (*ACTIVE_STATES, *TERMINAL_STATES)),
})
_CLEANUP_KEYS = ("ok", "scope", "contained", "main_exited", "tree_verified")


def redact_text(text: Any) -> str:
    """Alias of the shared ``hzm_paths.redact_secrets`` (kept for callers of this module)."""
    return redact_secrets(text)


def _scalar(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return redact_clip(str(value), MAX_FIELD_CHARS, keep="head")


def sanitize_status(doc: dict[str, Any]) -> dict[str, Any]:
    """The single choke point for status documents (used on every write and every read)."""
    out: dict[str, Any] = {}
    for key, value in doc.items():
        if key in _SCALAR_KEYS and not isinstance(value, (dict, list)):
            out[key] = _scalar(value)
        elif key == "history" and isinstance(value, list):
            out[key] = [{"state": _scalar(h.get("state")), "utc": _scalar(h.get("utc"))}
                        for h in value if isinstance(h, dict)]
        elif key == "cleanup" and isinstance(value, dict):
            out[key] = {k: _scalar(value.get(k)) for k in _CLEANUP_KEYS if k in value}
    if has_forbidden_text(json.dumps(out, ensure_ascii=False)):
        # Fail closed: nothing that still matches a forbidden pattern ever reaches disk or a reader.
        return {"schema_version": STATUS_SCHEMA, "state": out.get("state") if out.get("state") in
                (*ACTIVE_STATES, *TERMINAL_STATES) else "unknown", "withheld": "forbidden_text"}
    return out


def write_status(path: Path, doc: dict[str, Any]) -> None:
    """The only function that writes status.json."""
    safe = sanitize_status(doc)
    for _ in range(3):
        try:
            atomic_write_json(path, safe)
            return
        except OSError:  # Windows: a reader may briefly hold the file open.
            time.sleep(0.05)


def heartbeat_interval() -> float:
    raw = os.environ.get("HZM_CALL_HEARTBEAT_SEC", "")
    try:
        val = float(raw) if raw else DEFAULT_HEARTBEAT_SEC
    except ValueError:
        val = DEFAULT_HEARTBEAT_SEC
    return max(0.05, val)


def _parse_utc(text: str | None) -> float | None:
    if not text:
        return None
    try:
        return datetime.fromisoformat(str(text)).timestamp()
    except ValueError:
        return None


def output_stats(paths: list[Path]) -> dict[str, Any]:
    """Byte count, line count and last-write time of the driver's logs; never their content."""
    total = 0
    lines = 0
    last_mtime = 0.0
    for path in paths:
        try:
            st = path.stat()
        except OSError:
            continue
        total += st.st_size
        last_mtime = max(last_mtime, st.st_mtime)
        try:
            with path.open("rb") as handle:
                for chunk in iter(lambda h=handle: h.read(65536), b""):
                    lines += chunk.count(b"\n")
        except OSError:
            continue
    last = datetime.fromtimestamp(last_mtime, UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if total else None
    return {"output_bytes": total, "output_lines": lines, "last_output_utc": last}


class RunTracker:
    """Writes ``status.json`` for one run; safe to call from the main and heartbeat threads."""

    def __init__(self, run_dir: Path, base: dict[str, Any]) -> None:
        self.path = run_dir / "status.json"
        self._lock = threading.Lock()
        self._t0 = time.monotonic()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.doc: dict[str, Any] = {
            "schema_version": STATUS_SCHEMA,
            **base,
            "state": None,
            "history": [],
            "heartbeats": 0,
            "heartbeat_sec": heartbeat_interval(),
            "elapsed_sec": 0.0,
            "output_bytes": 0,
            "output_lines": 0,
        }

    def set(self, state: str | None = None, **fields: Any) -> None:
        with self._lock:
            now = utc_now_str()
            if state and state != self.doc.get("state"):
                self.doc["state"] = state
                self.doc["history"].append({"state": state, "utc": now})
                self.doc[f"{state}_utc"] = now
            self.doc.update(fields)
            self.doc["elapsed_sec"] = round(time.monotonic() - self._t0, 1)
            self.doc["updated_utc"] = now
            self._write()

    def _write(self) -> None:
        write_status(self.path, self.doc)

    def start_heartbeat(self, tail_paths: list[Path]) -> None:
        interval = float(self.doc["heartbeat_sec"])

        def _beat() -> None:
            while not self._stop.wait(interval):
                self.set(
                    "working",
                    heartbeats=int(self.doc.get("heartbeats", 0)) + 1,
                    heartbeat_utc=utc_now_str(),
                    **output_stats(tail_paths),
                )

        self._thread = threading.Thread(target=_beat, name="hzm-call-heartbeat", daemon=True)
        self._thread.start()

    def stop_heartbeat(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def summarize_run(run_dir: Path, now: float | None = None) -> dict[str, Any]:
    """Return one run's live summary from status.json, falling back to receipt/request for older runs."""
    now = time.time() if now is None else now
    raw_status = _read_json(run_dir / "status.json")
    status = sanitize_status(raw_status) if raw_status is not None else None
    receipt = _read_json(run_dir / "receipt.json")
    request = _read_json(run_dir / "request.json") or {}
    src = status or receipt or request
    out: dict[str, Any] = {
        "run_id": run_dir.name,
        "from_seat": src.get("from_seat"),
        "to_seat": src.get("to_seat"),
        "repo_id": src.get("repo_id"),
        "role": src.get("role"),
        "driver": src.get("driver") or (src.get("adapter") or {}).get("driver"),
        "timeout_sec": src.get("timeout_sec"),
        "channel": src.get("channel"),
        "started_utc": src.get("started_utc") or request.get("started_utc"),
        "heartbeat_utc": (status or {}).get("heartbeat_utc"),
        "output_bytes": (status or {}).get("output_bytes"),
        "output_lines": (status or {}).get("output_lines"),
        "last_output_utc": (status or {}).get("last_output_utc"),
        "error_kind": (status or {}).get("error_kind"),
        "has_status": status is not None,
    }
    if status is not None:
        state = str(status.get("state") or "unknown")
    elif receipt is not None:
        state = RECEIPT_TO_STATE.get(str(receipt.get("status")), str(receipt.get("status") or "unknown").lower())
    elif request:
        state = "unknown"
    else:
        state = "empty"
    # A receipt is final even if a crash left status.json mid-flight.
    if receipt is not None and state in ACTIVE_STATES:
        state = RECEIPT_TO_STATE.get(str(receipt.get("status")), state)
    if receipt is not None and isinstance(receipt.get("elapsed_ms"), (int, float)):
        elapsed = float(receipt["elapsed_ms"]) / 1000.0
    elif state in ACTIVE_STATES:
        started = _parse_utc(out["started_utc"])
        elapsed = max(0.0, now - started) if started else float((status or {}).get("elapsed_sec") or 0.0)
    else:
        elapsed = float((status or {}).get("elapsed_sec") or 0.0)
    out["elapsed_sec"] = round(elapsed, 1)
    if receipt is not None:
        out["exit_code"] = receipt.get("exit_code")
        out["finished_utc"] = receipt.get("finished_utc")
    # Flag a run whose driver died without a receipt: no heartbeat for 3 intervals and past its timeout.
    if state in ACTIVE_STATES:
        last_beat = _parse_utc(out["heartbeat_utc"]) or _parse_utc((status or {}).get("updated_utc"))
        timeout = float(out["timeout_sec"] or 0)
        quiet = (now - last_beat) if last_beat else elapsed
        # Judge staleness by the writer's interval (stored in status.json), not the reader's setting.
        try:
            beat = float((status or {}).get("heartbeat_sec") or DEFAULT_HEARTBEAT_SEC)
        except (TypeError, ValueError):
            beat = DEFAULT_HEARTBEAT_SEC
        if quiet > 3 * beat and elapsed > timeout + 60:
            state = "stale"
    out["state"] = state
    out["active"] = state in ACTIVE_STATES
    return {k: (_scalar(v) if not isinstance(v, (dict, list)) else None) for k, v in out.items()}


def _run_dirs(root: Path) -> list[Path]:
    base = runs_dir(root)
    if not base.is_dir():
        return []
    return sorted((p for p in base.iterdir() if p.is_dir() and p.name.startswith("run_")),
                  key=lambda p: p.name, reverse=True)


def list_active_runs(root: Path, *, include_stale: bool = False) -> list[dict[str, Any]]:
    """Every unfinished run, however many newer runs completed: checks all dirs, reads only receipt-less ones."""
    now = time.time()
    out: list[dict[str, Any]] = []
    for d in _run_dirs(root):
        if (d / "receipt.json").exists() or not (d / "status.json").exists():
            continue
        row = summarize_run(d, now)
        if row["active"] or (include_stale and row["state"] == "stale"):
            out.append(row)
    return out


def list_runs(root: Path, *, limit: int = 15, active_only: bool = False) -> list[dict[str, Any]]:
    if active_only:
        return list_active_runs(root)[:limit]
    now = time.time()
    return [summarize_run(d, now) for d in _run_dirs(root)[:limit]]


def _fmt_secs(val: Any) -> str:
    try:
        secs = int(float(val))
    except (TypeError, ValueError):
        return "-"
    return f"{secs // 60}m{secs % 60:02d}s" if secs >= 60 else f"{secs}s"


def format_runs_table(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return "No cross-seat runs found."
    lines = [f"{'STATE':<16} {'ELAPSED':>8} / {'TIMEOUT':<7} {'FROM->TO':<20} {'ROLE':<9} RUN_ID"]
    for r in rows:
        pair = f"{r.get('from_seat') or '?'}->{r.get('to_seat') or '?'}"
        lines.append(
            f"{r['state']:<16} {_fmt_secs(r.get('elapsed_sec')):>8} / {_fmt_secs(r.get('timeout_sec')):<7} "
            f"{pair:<20} {r.get('role') or '-'!s:<9} {r['run_id']}"
        )
        if r.get("active") and r.get("output_bytes"):
            lines.append(f"{'':<16}   output: {r.get('output_lines') or 0} lines, {r['output_bytes']} bytes, "
                         f"last at {r.get('last_output_utc') or '-'}")
    return "\n".join(lines)


def format_run_detail(row: dict[str, Any], status: dict[str, Any] | None) -> str:
    keys = ("run_id", "state", "from_seat", "to_seat", "repo_id", "role", "driver", "channel",
            "started_utc", "heartbeat_utc", "finished_utc", "exit_code")
    lines = [f"{k:<15} {row.get(k)}" for k in keys if row.get(k) is not None]
    lines.append(f"{'elapsed':<15} {_fmt_secs(row.get('elapsed_sec'))} of {_fmt_secs(row.get('timeout_sec'))}")
    if row.get("output_bytes") is not None:
        lines.append(f"{'output':<15} {row.get('output_lines') or 0} lines, {row.get('output_bytes')} bytes, "
                     f"last at {row.get('last_output_utc') or '-'}")
    if row.get("error_kind"):
        lines.append(f"{'error kind':<15} {row['error_kind']}")
    for h in (status or {}).get("history", []):
        lines.append(f"  {h.get('utc')}  {h.get('state')}")
    return "\n".join(lines)


def read_status(root: Path, run_id: str) -> tuple[dict[str, Any], dict[str, Any] | None]:
    if not run_id.startswith("run_") or any(c in run_id for c in "/\\") or ".." in run_id:
        raise ValueError(f"Invalid run_id {run_id!r}")
    run_dir = runs_dir(root) / run_id
    if not run_dir.is_dir():
        raise ValueError(f"No run directory for {run_id!r}")
    status = _read_json(run_dir / "status.json")
    return summarize_run(run_dir), (sanitize_status(status) if status is not None else None)


__all__ = [
    "ACTIVE_STATES",
    "RECEIPT_TO_STATE",
    "STATUS_SCHEMA",
    "TERMINAL_STATES",
    "RunTracker",
    "format_run_detail",
    "format_runs_table",
    "heartbeat_interval",
    "list_active_runs",
    "list_runs",
    "output_stats",
    "read_status",
    "redact_text",
    "sanitize_status",
    "summarize_run",
    "write_status",
]
