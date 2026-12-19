#!/usr/bin/env python3
"""Live lifecycle status for cross-seat calls (harmonizer.run_status.v1).

Each ``hzm call`` run directory (``.hzm/runs/<run_id>/``) gets a ``status.json`` that moves
through ``queued -> started -> working -> done | timeout | failed`` (plus ``queued_manual`` and
``dispatched_async`` for mailbox and async drivers). While the driver runs, a heartbeat thread
rewrites it every ``HZM_CALL_HEARTBEAT_SEC`` seconds (default 30) with elapsed seconds and the
last line of partial driver output. ``receipt.json`` is unchanged and still written at the end.

Readers (``hzm runs``, the cockpit HUD) only read files; they never touch a running driver.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from hzm_paths import FORBIDDEN_PATTERNS, atomic_write_json, runs_dir, utc_now_str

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
LAST_LINE_CHARS = 200
TAIL_BYTES = 8192


_ESCAPE_FOLDS = (("\\u005c", "\\"), ("\\u005C", "\\"), ("\\u002f", "/"), ("\\u002F", "/"), ("\\/", "/"))
_MULTI_BACKSLASH_RE = re.compile(r"\\{2,}")


def _fold_escapes(text: str) -> str:
    """Undo JSON/unicode escaping of path separators so escaped home paths match the patterns."""
    for old, new in _ESCAPE_FOLDS:
        text = text.replace(old, new)
    return _MULTI_BACKSLASH_RE.sub(lambda _m: "\\", text)


def redact_text(text: str) -> str:
    """Mask anything check_safe_text would refuse (home paths, local_private, keys, tokens).

    Matching runs on a copy with separator escapes folded (``C:\\\\Users\\\\x`` -> ``C:\\Users\\x``), so JSON
    driver output cannot slip a home path past the patterns. Returns the redacted original text.
    """
    out = str(text or "")
    folded = _fold_escapes(out)
    for pat, label in FORBIDDEN_PATTERNS:
        if pat.search(folded):
            # Redact on the folded form: it is the only form the patterns can see.
            out = folded = pat.sub(f"<REDACTED:{label.replace(' ', '_')}>", folded)
    return out


def redact_tree(value: Any) -> Any:
    """Recursively redact every string in a JSON-like value (keys included)."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, list):
        return [redact_tree(v) for v in value]
    if isinstance(value, dict):
        return {redact_text(str(k)): redact_tree(v) for k, v in value.items()}
    return value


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


def tail_last_line(paths: list[Path]) -> str:
    """Return the last non-empty line across the given files (first file that has one wins)."""
    for path in paths:
        try:
            size = path.stat().st_size
        except OSError:
            continue
        if size <= 0:
            continue
        try:
            with path.open("rb") as handle:
                handle.seek(max(0, size - TAIL_BYTES))
                chunk = handle.read().decode("utf-8", errors="replace")
        except OSError:
            continue
        for line in reversed(chunk.replace("\r", "\n").split("\n")):
            line = line.strip()
            if line:
                # Redact the whole line before trimming so a cut cannot split a secret past the pattern.
                return redact_text(line)[-LAST_LINE_CHARS:]
    return ""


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
            "last_output_line": "",
        }

    def set(self, state: str | None = None, **fields: Any) -> None:
        with self._lock:
            now = utc_now_str()
            if state and state != self.doc.get("state"):
                self.doc["state"] = state
                self.doc["history"].append({"state": state, "utc": now})
                self.doc[f"{state}_utc"] = now
            self.doc.update(redact_tree(fields))
            self.doc["elapsed_sec"] = round(time.monotonic() - self._t0, 1)
            self.doc["updated_utc"] = now
            self._write()

    def _write(self) -> None:
        for _ in range(3):
            try:
                atomic_write_json(self.path, self.doc)
                return
            except OSError:  # Windows: a reader may briefly hold the file open.
                time.sleep(0.05)

    def start_heartbeat(self, tail_paths: list[Path]) -> None:
        interval = float(self.doc["heartbeat_sec"])

        def _beat() -> None:
            while not self._stop.wait(interval):
                self.set(
                    "working",
                    heartbeats=int(self.doc.get("heartbeats", 0)) + 1,
                    heartbeat_utc=utc_now_str(),
                    last_output_line=tail_last_line(tail_paths) or self.doc.get("last_output_line", ""),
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
    status = _read_json(run_dir / "status.json")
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
        "last_output_line": (status or {}).get("last_output_line", ""),
        "heartbeat_utc": (status or {}).get("heartbeat_utc"),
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
    return redact_tree(out)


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
        if r.get("active") and r.get("last_output_line"):
            lines.append(f"{'':<16}   last: {r['last_output_line'][:110]}")
    return "\n".join(lines)


def format_run_detail(row: dict[str, Any], status: dict[str, Any] | None) -> str:
    keys = ("run_id", "state", "from_seat", "to_seat", "repo_id", "role", "driver", "channel",
            "started_utc", "heartbeat_utc", "finished_utc", "exit_code")
    lines = [f"{k:<15} {row.get(k)}" for k in keys if row.get(k) is not None]
    lines.append(f"{'elapsed':<15} {_fmt_secs(row.get('elapsed_sec'))} of {_fmt_secs(row.get('timeout_sec'))}")
    if row.get("last_output_line"):
        lines.append(f"{'last output':<15} {row['last_output_line']}")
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
    return summarize_run(run_dir), (redact_tree(status) if status is not None else None)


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
    "read_status",
    "redact_text",
    "summarize_run",
    "tail_last_line",
]
