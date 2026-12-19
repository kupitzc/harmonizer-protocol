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

import hashlib
import json
import math
import os
import re
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hzm_paths import (
    InputRefusedError,
    _identifier_is_clean,
    atomic_write_json,
    file_lock,
    has_forbidden_text,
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

_DROP = object()
_ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})?$")
RUN_ID_RE = re.compile(r"^run_\d{8}T\d{6}Z_[a-z0-9][a-z0-9_-]{0,63}_to_[a-z0-9][a-z0-9_-]{0,63}_[0-9a-f]{8}$")
_ID_RE = re.compile(r"^[a-z0-9_][a-z0-9._-]{0,127}$")
_TOKEN_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
SUMMARY_STATES = (*ACTIVE_STATES, *TERMINAL_STATES, "stale", "unknown", "empty")
KILL_SCOPES = ("job", "taskkill", "pgid")
_MAX_INT = 2**53


def _clean_id(value: Any, pattern: re.Pattern[str] = _ID_RE) -> Any:
    """IDs are pattern-checked and forbidden-content-checked; anything else is dropped, never echoed."""
    if isinstance(value, str) and pattern.fullmatch(value) and _identifier_is_clean(value):
        return value
    return _DROP


def _enum(*allowed: Any):
    def check(value: Any) -> Any:
        return value if isinstance(value, str) and value in allowed else _DROP
    return check


def _int(*, signed: bool = False):
    def check(value: Any) -> Any:
        if isinstance(value, bool) or not isinstance(value, int):
            return _DROP
        return value if (signed or value >= 0) and abs(value) < _MAX_INT else _DROP
    return check


def _num(value: Any) -> Any:
    # Bound before any float conversion: a huge int (10**350) would overflow math.isfinite.
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return _DROP
    if isinstance(value, int):
        return value if 0 <= value < _MAX_INT else _DROP
    return value if math.isfinite(value) and 0 <= value < _MAX_INT else _DROP


_MAX_INT_DIGITS = 18


def _parse_int(text: str) -> int | None:
    digits = text.lstrip("-")
    return int(text) if len(digits) <= _MAX_INT_DIGITS else None


def _parse_float(text: str) -> float | None:
    if len(text) > 64:
        return None
    val = float(text)
    return val if math.isfinite(val) else None


def bounded_json_loads(text: str) -> Any:
    """json.loads with bounded numbers: an integer longer than 18 digits, a non-finite or overlong
    float, and NaN/Infinity all parse as None, so no number in untrusted output can raise."""
    return json.loads(text, parse_int=_parse_int, parse_float=_parse_float, parse_constant=lambda _c: None)


def bounded_number(value: Any) -> int | float | None:
    """The shared bounded-number check: a finite, non-negative int or float below 2**53, else None."""
    out = _num(value)
    return None if out is _DROP else out


def _bool(value: Any) -> Any:
    return value if isinstance(value, bool) else _DROP


def _ts(value: Any) -> Any:
    return value if isinstance(value, str) and _ISO_RE.fullmatch(value) else _DROP


def _run_id(value: Any) -> Any:
    return _clean_id(value, RUN_ID_RE)


def _token(value: Any) -> Any:
    return _clean_id(value, _TOKEN_RE)


# The only keys status.json (and a summary row) may hold, each with its type/enum check. A value that
# fails its check is dropped on its own; the rest of the document survives.
_FIELD_CHECKS: dict[str, Any] = {
    "schema_version": _enum(STATUS_SCHEMA),
    "run_id": _run_id,
    "from_seat": _clean_id, "to_seat": _clean_id, "repo_id": _clean_id, "channel": _clean_id,
    "request_msg_id": _clean_id, "reply_msg_id": _clean_id,
    "role": _token, "mode": _token, "driver": _token,
    "state": _enum(*SUMMARY_STATES),
    "receipt_status": _enum(*RECEIPT_TO_STATE),
    "error_kind": _enum(*ERROR_KINDS),
    "kill_scope": _enum(*KILL_SCOPES),
    "withheld": _enum("forbidden_text"),
    "timeout_sec": _int(), "heartbeats": _int(), "pid": _int(), "output_bytes": _int(),
    "output_lines": _int(), "driver_elapsed_ms": _int(), "exit_code": _int(signed=True),
    "heartbeat_sec": _num, "elapsed_sec": _num,
    "contained": _bool, "bus_rejected": _bool, "active": _bool, "has_status": _bool,
    "started_utc": _ts, "heartbeat_utc": _ts, "updated_utc": _ts, "last_output_utc": _ts, "finished_utc": _ts,
    **{f"{st}_utc": _ts for st in (*ACTIVE_STATES, *TERMINAL_STATES)},
}
_CLEANUP_CHECKS: dict[str, Any] = {"ok": _bool, "scope": _enum(*KILL_SCOPES), "contained": _bool,
                                   "main_exited": _bool, "tree_verified": _bool}
_STATUS_ONLY_KEYS = frozenset({"active", "has_status"})


def redact_text(text: Any) -> str:
    """Alias of the shared ``hzm_paths.redact_secrets`` (kept for callers of this module)."""
    return redact_secrets(text)


def _typed(doc: dict[str, Any], checks: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in doc.items():
        check = checks.get(key)
        if check is None or value is None:
            if check is not None:
                out[key] = None
            continue
        val = check(value)
        if val is not _DROP:
            out[key] = val
    return out


def sanitize_status(doc: dict[str, Any]) -> dict[str, Any]:
    """The single choke point for status documents (used on every write and every read).

    Allowlisted keys only, each type- and enum-checked; a bad value drops that key, not the document.
    Strings are only ever IDs, enums or ISO timestamps, so no free text can pass.
    """
    if not isinstance(doc, dict):
        return {"schema_version": STATUS_SCHEMA, "state": "unknown"}
    out = _typed({k: v for k, v in doc.items() if k not in _STATUS_ONLY_KEYS}, _FIELD_CHECKS)
    hist = doc.get("history")
    if isinstance(hist, list):
        out["history"] = [h for h in (_typed(x, {"state": _FIELD_CHECKS["state"], "utc": _ts})
                                      for x in hist[:64] if isinstance(x, dict)) if h.get("state")]
    cleanup = doc.get("cleanup")
    if isinstance(cleanup, dict):
        out["cleanup"] = _typed(cleanup, _CLEANUP_CHECKS)
    if has_forbidden_text(json.dumps(out, ensure_ascii=False)):
        # Belt and braces: unreachable with the typed checks above, kept as a final fail-closed gate.
        return {"schema_version": STATUS_SCHEMA, "state": out.get("state", "unknown"), "withheld": "forbidden_text"}
    return out


def withhold_run_id(name: str) -> str:
    """A run directory name that is not a well-formed, clean run ID is shown only as a hash."""
    if _run_id(name) is not _DROP:
        return name
    return "<withheld:" + hashlib.sha256(name.encode("utf-8", "replace")).hexdigest()[:12] + ">"


def write_status(path: Path, doc: dict[str, Any]) -> bool:
    """The only function that writes status.json.

    The read-check-replace runs under a lock file, so two writers cannot interleave. Once the file
    holds a terminal state, its state never changes again (no terminal -> active, no terminal ->
    other terminal); field-only updates that keep the same terminal state are still written.
    Returns False when the write was refused or could not be made.
    """
    safe = sanitize_status(doc)
    try:
        with file_lock(path.with_name(path.name + ".lock"), timeout_sec=5.0, stale_sec=30.0):
            # Only a truly missing file counts as new. A file that exists but cannot be read or
            # parsed might hold a terminal state, so the write is refused.
            if path.exists() or path.is_symlink():
                try:
                    current = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    return False
                if not isinstance(current, dict):
                    return False
            else:
                current = None
            cur_state = current.get("state") if current is not None else None
            if cur_state in TERMINAL_STATES and safe.get("state") != cur_state:
                return False
            for _ in range(3):
                try:
                    atomic_write_json(path, safe)
                    return True
                except OSError:  # Windows: a reader may briefly hold the file open.
                    time.sleep(0.05)
    except (OSError, TimeoutError):
        return False
    return False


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
            if self.doc.get("state") in TERMINAL_STATES and state is not None and state != self.doc.get("state"):
                return  # terminal is final: no late heartbeat, scan or second verdict changes it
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

        thread = threading.Thread(target=_beat, name="hzm-call-heartbeat", daemon=True)
        thread.start()  # if this raises, no thread is recorded, so stop_heartbeat never joins it
        self._thread = thread

    def stop_heartbeat(self) -> None:
        """Safe to call at any time: joins only a thread that actually started."""
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None and thread.ident is not None:
            thread.join(timeout=5)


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
        "driver": src.get("driver") or (src.get("adapter") if isinstance(src.get("adapter"), dict) else {}).get("driver"),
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
    # Type-check before any arithmetic: a legacy receipt/request with a malformed field loses that field only.
    out = _typed(out, _FIELD_CHECKS)
    for key in ("timeout_sec", "started_utc", "heartbeat_utc"):
        out.setdefault(key, None)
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
    if receipt is not None and _num(receipt.get("elapsed_ms")) is not _DROP:
        elapsed = float(receipt["elapsed_ms"]) / 1000.0
    elif state in ACTIVE_STATES:
        started = _parse_utc(out["started_utc"])
        elapsed = max(0.0, now - started) if started else float((status or {}).get("elapsed_sec") or 0.0)
    else:
        elapsed = float((status or {}).get("elapsed_sec") or 0.0)
    if not math.isfinite(elapsed):
        elapsed = 0.0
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
        beat = float((status or {}).get("heartbeat_sec") or DEFAULT_HEARTBEAT_SEC)
        if quiet > 3 * beat and elapsed > timeout + 60:
            state = "stale"
    out["state"] = state
    out["active"] = state in ACTIVE_STATES
    # Same typed checks as status.json (legacy receipts/requests included); run_id is hashed if malformed.
    row = _typed(out, _FIELD_CHECKS)
    row["run_id"] = withhold_run_id(run_dir.name)
    row.setdefault("state", "unknown")
    row.setdefault("active", False)
    return row


def _safe_summary(run_dir: Path, now: float) -> dict[str, Any]:
    """One malformed run can never take the whole listing down: it degrades to an 'unknown' row."""
    try:
        return summarize_run(run_dir, now)
    except Exception:  # noqa: BLE001 - a reader must survive any file content; the row says 'unknown'.
        return {"run_id": withhold_run_id(run_dir.name), "state": "unknown", "active": False, "has_status": False}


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
        row = _safe_summary(d, now)
        if row["active"] or (include_stale and row["state"] == "stale"):
            out.append(row)
    return out


def list_runs(root: Path, *, limit: int = 15, active_only: bool = False) -> list[dict[str, Any]]:
    if active_only:
        return list_active_runs(root)[:limit]
    now = time.time()
    return [_safe_summary(d, now) for d in _run_dirs(root)[:limit]]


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
    if _run_id(run_id) is _DROP:
        raise InputRefusedError("Invalid run_id (expected run_<UTC>_<seat>_to_<seat>_<hex8>, clean IDs only)")
    run_dir = runs_dir(root) / run_id
    if not run_dir.is_dir():
        raise ValueError(f"No run directory for {run_id}")
    status = _read_json(run_dir / "status.json")
    return summarize_run(run_dir), (sanitize_status(status) if status is not None else None)


__all__ = [
    "ACTIVE_STATES",
    "RECEIPT_TO_STATE",
    "RUN_ID_RE",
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
    "withhold_run_id",
    "write_status",
]
