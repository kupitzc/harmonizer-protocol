#!/usr/bin/env python3
"""Lightweight atomic cell/row freeze coordinator for Harmonizer Take Matrices.

Implements the local cooperative lease mechanics described in HZP-0003 so
multiple seats (e.g., Neon, Mira, Claude) can edit disjoint cells, rows, or
new drop-in rows concurrently without stepping on each other or colliding on
aliased source files.

Exit codes (aligned with HZP-0001 / hzm check):
  0 = PASS / clear / acquired / thawed
  1 = FAIL (invalid scope or path error)
  2 = CLI usage error
  4 = CONFLICT (active non-expired freeze held by another seat overlaps)

Usage:
  python matrix_freeze.py freeze --seat neon --scope R29.T1 --ttl 60 --note "polish T1"
  python matrix_freeze.py check  --seat mira --scope R29.T3
  python matrix_freeze.py status
  python matrix_freeze.py thaw   --seat neon --scope R29.T1
  python matrix_freeze.py thaw   --seat neon --all
"""

from __future__ import annotations

import argparse
import hashlib
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import posixpath
import re
import sys
import time
from typing import Iterator

SCHEMA_VERSION = "harmonizer.matrix_freeze.v1"
LOCK_STALE_SECONDS = 15.0
LOCK_TIMEOUT_SECONDS = 5.0
DEFAULT_TTL_MINUTES = 60
MAX_TTL_MINUTES = 1440

EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_CLI = 2
EXIT_CONFLICT = 4

CELL_RE = re.compile(r"^r(\d+)[·.\-:/]t(\d+)$", re.IGNORECASE)
ROW_RE = re.compile(r"^r(\d+)$", re.IGNORECASE)
TIER_RE = re.compile(r"^t(\d+)$", re.IGNORECASE)
NEW_RE = re.compile(r"^new:([a-z0-9][a-z0-9._-]{0,80})$", re.IGNORECASE)
SINGLETON_RE = re.compile(r"^singleton:([a-z0-9][a-z0-9._-]{1,64})$", re.IGNORECASE)
FILE_PREFIX_RE = re.compile(r"^file:(.+)$", re.IGNORECASE)
SEAT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")

COORD_ROW_RE = re.compile(
    r"^\|\s*(R\d+·T\d+)\s*\|\s*[^|]*\|\s*[^|]*\|\s*[^|]*\|\s*[^|]*\|\s*[^|]*\|\s*([^|\s][^|]*?)\s*\|$"
)


def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc(raw: str) -> datetime:
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def discover_workspace_root(explicit_root: str | None = None) -> Path:
    if explicit_root:
        return Path(explicit_root).expanduser().resolve()
    env_root = os.environ.get("HZM_ROOT")
    if env_root:
        return Path(env_root).expanduser().resolve()
    here = Path(__file__).resolve()
    for cand in (here.parent.parent, Path.cwd().resolve(), *Path.cwd().resolve().parents):
        if (cand / "projects.json").is_file() or (cand / "audit_lane").is_dir():
            return cand
    return here.parent.parent


def discover_coords_path(root: Path, explicit_coords: str | None = None) -> Path | None:
    if explicit_coords:
        p = Path(explicit_coords).expanduser()
        if not p.is_absolute():
            p = (root / p).resolve()
        return p if p.is_file() else None
    env_coords = os.environ.get("HZM_MATRIX_COORDS")
    if env_coords:
        p = Path(env_coords).expanduser()
        if not p.is_absolute():
            p = (root / p).resolve()
        return p if p.is_file() else None
    registry = root / "projects.json"
    if registry.is_file():
        projects = json.loads(registry.read_text(encoding="utf-8-sig"))["projects"]
        entries = [p for p in projects if "matrix_coords" in p]
        if len(entries) > 1:
            raise ValueError("Set --coords to select one map for this lease directory.")
        if entries:
            entry = entries[0]
            if str(entry.get("visibility", "")).strip().lower() not in ("private", "commercial", "public"):
                raise ValueError("Register coordinate maps only for explicitly accessible projects.")
            base = (root / entry["path"]).resolve()
            rel = _normalize_safe_rel_path(entry["matrix_coords"])
            path = base / rel
            if path.resolve() != path:
                raise ValueError("Use the physical location of the coordinate map.")
            return path
    cand = root / "MATRIX_COORDINATES.md"
    return cand if cand.is_file() else None


def default_freeze_dir(root: Path, explicit_dir: str | None = None) -> Path:
    if explicit_dir:
        p = Path(explicit_dir).expanduser()
        return p if p.is_absolute() else (root / p)
    env_dir = os.environ.get("HZM_FREEZE_DIR")
    if env_dir:
        p = Path(env_dir).expanduser()
        return p if p.is_absolute() else (root / p)
    return root / "audit_lane" / "matrix_freezes"


@dataclass(frozen=True)
class ParsedScope:
    kind: str  # cell | row | tier | new | singleton | file
    canonical: str
    row: int | None = None
    tier: int | None = None
    key: str | None = None


def _normalize_safe_rel_path(raw: str) -> str:
    s = raw.strip().replace("\\", "/")
    if not s or s.startswith("/") or re.match(r"^[A-Za-z]:", s):
        raise ValueError(f"FILE scope must be a safe relative path, got: {raw!r}")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in s):
        raise ValueError(f"FILE scope contains control characters: {raw!r}")
    parts = [p for p in s.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        raise ValueError(f"FILE scope must not escape root: {raw!r}")
    return posixpath.normpath("/".join(parts))


def parse_scope(raw: str) -> ParsedScope:
    text = raw.strip()
    if not text:
        raise ValueError("Empty scope is not allowed.")
    m = CELL_RE.match(text)
    if m:
        r, t = int(m.group(1)), int(m.group(2))
        if r < 1 or t < 1:
            raise ValueError(f"Invalid matrix cell coordinate: {raw!r}")
        return ParsedScope(kind="cell", canonical=f"R{r}·T{t}", row=r, tier=t)
    m = ROW_RE.match(text)
    if m:
        r = int(m.group(1))
        if r < 1:
            raise ValueError(f"Invalid matrix row coordinate: {raw!r}")
        return ParsedScope(kind="row", canonical=f"R{r}", row=r)
    m = TIER_RE.match(text)
    if m:
        t = int(m.group(1))
        if t < 1:
            raise ValueError(f"Invalid matrix tier coordinate: {raw!r}")
        return ParsedScope(kind="tier", canonical=f"T{t}", tier=t)
    m = NEW_RE.match(text)
    if m:
        slug = m.group(1).lower()
        return ParsedScope(kind="new", canonical=f"NEW:{slug}", key=slug)
    m = SINGLETON_RE.match(text)
    if m:
        name = m.group(1).lower()
        return ParsedScope(kind="singleton", canonical=f"SINGLETON:{name}", key=name)
    m = FILE_PREFIX_RE.match(text)
    if m:
        rel = _normalize_safe_rel_path(m.group(1))
        return ParsedScope(kind="file", canonical=f"FILE:{rel}", key=rel.lower())
    raise ValueError(
        f"Unrecognized scope {raw!r}. Use R#·T# (or R#.T#), R#, T#, NEW:<slug>, SINGLETON:<name>, or FILE:<rel/path>."
    )


def scopes_overlap(a: ParsedScope, b: ParsedScope) -> bool:
    if a.canonical.lower() == b.canonical.lower():
        return True
    if a.kind == "cell" and b.kind == "row":
        return a.row == b.row
    if a.kind == "row" and b.kind == "cell":
        return a.row == b.row
    if a.kind == "cell" and b.kind == "tier":
        return a.tier == b.tier
    if a.kind == "tier" and b.kind == "cell":
        return a.tier == b.tier
    if (a.kind == "row" and b.kind == "tier") or (a.kind == "tier" and b.kind == "row"):
        return True
    return False


def load_coords_map(coords_path: Path | None) -> dict[str, str]:
    """Return { 'R12·T3': 'normalized/source/path.md' } from MATRIX_COORDINATES.md."""
    if not coords_path or not coords_path.is_file():
        return {}
    mapping: dict[str, str] = {}
    for line in coords_path.read_text(encoding="utf-8", errors="replace").splitlines():
        m = COORD_ROW_RE.match(line.strip())
        if not m:
            if re.match(r"^\|\s*R\d+", line.strip(), re.I):
                raise ValueError(f"Malformed coordinate in {coords_path}")
            continue
        coord = parse_scope(m.group(1)).canonical
        src = m.group(2).strip().replace("\\", "/")
        if coord in mapping or src in ("–", "-", "?"):
            raise ValueError(f"Duplicate coordinate or undefined source for {coord}")
        mapping[coord] = _normalize_safe_rel_path(src)
    return mapping


def resolve_scope_files(scopes: list[ParsedScope], coords_map: dict[str, str]) -> list[str]:
    files: set[str] = set()
    for sc in scopes:
        if sc.kind == "cell":
            src = coords_map.get(sc.canonical)
            if src:
                files.add(src)
        elif sc.kind == "row":
            prefix = f"R{sc.row}·T"
            for coord, src in coords_map.items():
                if coord.startswith(prefix):
                    files.add(src)
        elif sc.kind == "tier":
            suffix = f"·T{sc.tier}"
            for coord, src in coords_map.items():
                if coord.endswith(suffix):
                    files.add(src)
        elif sc.kind == "file" and sc.key:
            files.add(sc.canonical[len("FILE:"):])
    return sorted(files)


def checked_mapping(coords_path: Path | None, scopes: list[ParsedScope]) -> dict[str, str]:
    """A coordinate without its source cannot safely participate in alias checks."""
    coords = [s for s in scopes if s.kind in {"cell", "tier", "row"}]
    if not coords and not any(s.kind == "file" for s in scopes):
        return {}
    mapping = load_coords_map(coords_path)
    for scope in coords:
        if not resolve_scope_files([scope], mapping):
            raise ValueError(f"Cannot resolve {scope.canonical}. Check --coords or reserve NEW:<slug>.")
    return mapping


@contextmanager
def freeze_dir_lock(freeze_dir: Path) -> Iterator[None]:
    """Serialize stale marker recovery as well as writes on the shared local disk.

    The OS releases this advisory lock if a worker dies. Keep its inode stable.
    The exclusive marker is retained for compatibility with older workers.
    """
    freeze_dir.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + LOCK_TIMEOUT_SECONDS
    with (freeze_dir / ".freeze.guard").open("a+b") as guard:
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    guard.seek(0)
                    msvcrt.locking(guard.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except (BlockingIOError, PermissionError):
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out waiting for freeze guard: {freeze_dir}")
                time.sleep(0.05)
        with _exclusive_marker(freeze_dir):
            yield


@contextmanager
def _exclusive_marker(freeze_dir: Path) -> Iterator[None]:
    lock_path = freeze_dir / ".freeze.lock"
    deadline = time.monotonic() + LOCK_TIMEOUT_SECONDS
    acquired = False
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                payload = json.dumps({"pid": os.getpid(), "acquired_utc": format_utc(utc_now())})
                os.write(fd, payload.encode("utf-8"))
            finally:
                os.close(fd)
            acquired = True
            break
        except FileExistsError:
            try:
                age = time.time() - lock_path.stat().st_mtime
                if age > LOCK_STALE_SECONDS:
                    lock_path.unlink(missing_ok=True)
                    continue
            except FileNotFoundError:
                continue
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out waiting for freeze lock: {lock_path}")
            time.sleep(0.05)
    try:
        yield
    finally:
        if acquired:
            lock_path.unlink(missing_ok=True)


def leases_dir(freeze_dir: Path) -> Path:
    return freeze_dir / "leases"


def load_leases(freeze_dir: Path, as_of: datetime) -> tuple[list[tuple[Path, dict]], list[tuple[Path, dict]]]:
    """Return (active_leases, expired_leases) evaluated half-open: [created_utc, expires_utc)."""
    ldir = leases_dir(freeze_dir)
    if not ldir.is_dir():
        return [], []
    active: list[tuple[Path, dict]] = []
    expired: list[tuple[Path, dict]] = []
    for p in sorted(ldir.glob("*.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("schema_version") != SCHEMA_VERSION:
                raise ValueError("unknown schema")
            _validate_seat(data["seat"])
            if not isinstance(data["scopes"], list) or not data["scopes"]:
                raise ValueError("missing scopes")
            for scope in data["scopes"]:
                parse_scope(scope)
            if not isinstance(data["resolved_files"], list):
                raise ValueError("invalid resolved files")
            for src in data["resolved_files"]:
                _normalize_safe_rel_path(src)
            exp = parse_utc(data["expires_utc"])
            created = parse_utc(data["created_utc"])
            if exp <= created:
                raise ValueError("invalid validity interval")
        except (KeyError, TypeError, AttributeError, ValueError) as exc:
            raise ValueError(f"Invalid freeze record {p.name}. Inspect before continuing.") from exc
        if created <= as_of < exp:
            active.append((p, data))
        elif exp <= as_of:
            expired.append((p, data))
    return active, expired


def find_conflicts(
    seat: str,
    req_scopes: list[ParsedScope],
    req_files: list[str],
    active_leases: list[tuple[Path, dict]],
    coords_map: dict[str, str],
) -> list[dict]:
    req_files_lower = {f.lower(): f for f in req_files}
    conflicts: list[dict] = []
    for _path, lease in active_leases:
        owner = str(lease.get("seat", "")).lower()
        if owner == seat.lower():
            continue
        lease_parsed: list[ParsedScope] = []
        for s in lease.get("scopes", []):
            try:
                lease_parsed.append(parse_scope(s))
            except ValueError:
                continue
        scope_hits: list[tuple[str, str]] = []
        for rs in req_scopes:
            for ls in lease_parsed:
                if scopes_overlap(rs, ls):
                    scope_hits.append((rs.canonical, ls.canonical))

        # Re-resolve against current coords map AND include stored resolved_files so aliasing is always caught.
        lease_files = set(lease.get("resolved_files", [])) | set(resolve_scope_files(lease_parsed, coords_map))
        file_hits = sorted(
            req_files_lower[lf.lower()]
            for lf in lease_files
            if lf.lower() in req_files_lower
        )
        if scope_hits or file_hits:
            conflicts.append({
                "lease_id": lease.get("lease_id"),
                "owner_seat": lease.get("seat"),
                "owner_scopes": lease.get("scopes", []),
                "expires_utc": lease.get("expires_utc"),
                "note": lease.get("note", ""),
                "overlapping_scopes": [f"{a} <-> {b}" for a, b in scope_hits],
                "overlapping_files": file_hits,
            })
    return conflicts


def _make_lease_id(seat: str, scopes: list[ParsedScope]) -> str:
    # Human-readable prefixes can collide after punctuation folding or truncation.
    keys = sorted({s.canonical.lower() for s in scopes})
    digest = hashlib.sha256(json.dumps(keys).encode()).hexdigest()[:20]
    slug = re.sub(r"[^a-z0-9]+", "-", keys[0]).strip("-")
    return f"{seat}__{slug}"[:74] + "__" + digest


def _validate_seat(seat: str) -> str:
    s = seat.strip().lower()
    if not SEAT_RE.match(s):
        raise ValueError(f"Invalid seat name {seat!r} (use lowercase alphanumeric, '-' or '_').")
    return s


def cmd_check(args: argparse.Namespace, root: Path, fdir: Path, coords_path: Path | None) -> int:
    try:
        seat = _validate_seat(args.seat)
        req_scopes = [parse_scope(s) for s in args.scope]
        as_of = parse_utc(args.as_of) if args.as_of else utc_now()
    except ValueError as exc:
        return _emit({"status": "FAIL", "error": str(exc)}, args.json, EXIT_FAIL)

    coords_map = checked_mapping(coords_path, req_scopes)
    req_files = resolve_scope_files(req_scopes, coords_map)
    active, _ = load_leases(fdir, as_of)
    conflicts = find_conflicts(seat, req_scopes, req_files, active, coords_map)
    payload = {
        "schema_version": SCHEMA_VERSION,
        "status": "CONFLICT" if conflicts else "PASS",
        "seat": seat,
        "scopes": [s.canonical for s in req_scopes],
        "resolved_files": req_files,
        "as_of": format_utc(as_of),
        "conflicts": conflicts,
    }
    return _emit(payload, args.json, EXIT_CONFLICT if conflicts else EXIT_PASS)


def cmd_freeze(args: argparse.Namespace, root: Path, fdir: Path, coords_path: Path | None) -> int:
    try:
        seat = _validate_seat(args.seat)
        req_scopes = [parse_scope(s) for s in args.scope]
        ttl = int(args.ttl)
        if ttl < 1 or ttl > MAX_TTL_MINUTES:
            raise ValueError(f"--ttl must be between 1 and {MAX_TTL_MINUTES} minutes.")
        now = parse_utc(args.as_of) if args.as_of else utc_now()
    except ValueError as exc:
        return _emit({"status": "FAIL", "error": str(exc)}, args.json, EXIT_FAIL)

    with freeze_dir_lock(fdir):
        if not args.as_of:
            now = utc_now()
        coords_map = checked_mapping(coords_path, req_scopes)
        req_files = resolve_scope_files(req_scopes, coords_map)
        active, expired = load_leases(fdir, now)
        for p, _ in expired:
            p.unlink(missing_ok=True)
        conflicts = find_conflicts(seat, req_scopes, req_files, active, coords_map)
        if conflicts:
            payload = {
                "schema_version": SCHEMA_VERSION,
                "status": "CONFLICT",
                "seat": seat,
                "scopes": [s.canonical for s in req_scopes],
                "resolved_files": req_files,
                "conflicts": conflicts,
            }
            return _emit(payload, args.json, EXIT_CONFLICT)

        # Idempotent renewal: merge/replace any existing lease by the SAME seat with identical canonical scope set.
        req_set = {s.canonical.lower() for s in req_scopes}
        ldir = leases_dir(fdir)
        ldir.mkdir(parents=True, exist_ok=True)
        lease_id = _make_lease_id(seat, req_scopes)
        lease_path = ldir / f"{lease_id}.json"
        for p, existing in active:
            if existing["seat"].lower() == seat and {parse_scope(s).canonical.lower() for s in existing["scopes"]} == req_set:
                lease_path = p
                lease_id = existing.get("lease_id", lease_id)
                req_files = sorted(set(req_files).union(existing["resolved_files"]))
                break
        else:
            if lease_path.exists():
                raise ValueError("Lease path already occupied. Check clock and lease state.")

        record = {
            "schema_version": SCHEMA_VERSION,
            "lease_id": lease_id,
            "seat": seat,
            "scopes": [s.canonical for s in req_scopes],
            "resolved_files": req_files,
            "created_utc": format_utc(now),
            "expires_utc": format_utc(now + timedelta(minutes=ttl)),
            "git_branch": args.branch,
            "worktree": args.worktree,
            "note": args.note or "",
        }
        tmp = lease_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp, lease_path)

    return _emit({"status": "PASS", "action": "frozen", "lease": record}, args.json, EXIT_PASS)


def cmd_thaw(args: argparse.Namespace, root: Path, fdir: Path, coords_path: Path | None) -> int:
    try:
        seat = _validate_seat(args.seat)
        req_scopes = [parse_scope(s) for s in (args.scope or [])]
        if not args.all and not req_scopes:
            raise ValueError("Specify --scope <...> or --all to thaw.")
        if args.force and not (args.reason and args.reason.strip()):
            raise ValueError("--force requires a non-empty --reason.")
        if args.force and args.all:
            raise ValueError("Specify exact scopes to force a thaw. --all is owner-only.")
        now = parse_utc(args.as_of) if args.as_of else utc_now()
    except ValueError as exc:
        return _emit({"status": "FAIL", "error": str(exc)}, args.json, EXIT_FAIL)

    removed: list[str] = []
    req_canon = {s.canonical.lower() for s in req_scopes}
    with freeze_dir_lock(fdir):
        active, expired = load_leases(fdir, now)
        selected = []
        for p, lease in active:
            owner = str(lease.get("seat", "")).lower()
            if owner != seat and not args.force:
                continue
            lease_scopes = {parse_scope(s).canonical.lower() for s in lease["scopes"]}
            if not args.all and lease_scopes & req_canon and not lease_scopes <= req_canon:
                raise ValueError("Partial thaw would release unrelated scopes. Specify the entire bundle.")
            if args.all or lease_scopes <= req_canon:
                selected.append((p, lease))
        for p, _ in expired:
            p.unlink(missing_ok=True)
        for p, lease in selected:
            p.unlink(missing_ok=True)
            removed.append(str(lease.get("lease_id", p.stem)))

    return _emit(
        {
            "schema_version": SCHEMA_VERSION,
            "status": "PASS",
            "action": "thawed",
            "seat": seat,
            "removed": removed,
        },
        args.json,
        EXIT_PASS,
    )


def cmd_status(args: argparse.Namespace, root: Path, fdir: Path, coords_path: Path | None) -> int:
    try:
        as_of = parse_utc(args.as_of) if args.as_of else utc_now()
    except ValueError as exc:
        return _emit({"status": "FAIL", "error": str(exc)}, args.json, EXIT_FAIL)
    active, expired = load_leases(fdir, as_of)
    leases = []
    for _p, data in active:
        exp = parse_utc(data["expires_utc"])
        rem_min = max(0, int((exp - as_of).total_seconds() // 60))
        leases.append({**data, "remaining_minutes": rem_min})
    payload = {
        "schema_version": SCHEMA_VERSION,
        "status": "PASS",
        "as_of": format_utc(as_of),
        "freeze_dir": str(fdir),
        "coords_path": str(coords_path) if coords_path else None,
        "active_count": len(leases),
        "expired_count": len(expired),
        "leases": leases,
    }
    return _emit(payload, args.json, EXIT_PASS)


def cmd_prune(args: argparse.Namespace, root: Path, fdir: Path, coords_path: Path | None) -> int:
    try:
        now = parse_utc(args.as_of) if args.as_of else utc_now()
    except ValueError as exc:
        return _emit({"status": "FAIL", "error": str(exc)}, args.json, EXIT_FAIL)
    pruned: list[str] = []
    with freeze_dir_lock(fdir):
        _active, expired = load_leases(fdir, now)
        for p, data in expired:
            p.unlink(missing_ok=True)
            pruned.append(str(data.get("lease_id", p.stem)))
    return _emit({"status": "PASS", "pruned": pruned}, args.json, EXIT_PASS)


def _emit(payload: dict, as_json: bool, code: int) -> int:
    if as_json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return code
    status = payload.get("status", "PASS")
    if status == "FAIL":
        print(f"[FAIL] {payload.get('error', 'unknown error')}", file=sys.stderr)
        return code
    if status == "CONFLICT":
        print(f"[CONFLICT] Scope overlap for seat '{payload.get('seat')}':", file=sys.stderr)
        for c in payload.get("conflicts", []):
            scopes = ", ".join(c.get("overlapping_scopes", []))
            files = ", ".join(c.get("overlapping_files", []))
            extra = []
            if scopes:
                extra.append(f"scopes=[{scopes}]")
            if files:
                extra.append(f"files=[{files}]")
            note = f" ({c['note']})" if c.get("note") else ""
            print(
                f"  - Held by '{c.get('owner_seat')}' until {c.get('expires_utc')}{note}: {'; '.join(extra)}",
                file=sys.stderr,
            )
        return code
    if payload.get("action") == "frozen":
        l = payload["lease"]
        print(
            f"[FROZEN] {l['seat']} -> {', '.join(l['scopes'])} "
            f"(until {l['expires_utc']}, {len(l['resolved_files'])} resolved file(s))"
        )
        return code
    if payload.get("action") == "thawed":
        rem = payload.get("removed", [])
        print(f"[THAWED] {len(rem)} lease(s) released: {', '.join(rem) if rem else '(none)'}")
        return code
    if "leases" in payload:
        leases = payload["leases"]
        print(f"Active matrix freezes ({len(leases)}) as of {payload['as_of']}:")
        if not leases:
            print("  (none)")
        for l in leases:
            note = f" | {l['note']}" if l.get("note") else ""
            print(
                f"  - {l['seat']:8s} | {', '.join(l['scopes']):20s} | {l['remaining_minutes']:3d}m left "
                f"| {len(l.get('resolved_files', []))} file(s){note}"
            )
        return code
    if "pruned" in payload:
        print(f"[PRUNED] {len(payload['pruned'])} expired lease(s).")
        return code
    print(f"[PASS] Clear for {payload.get('seat')}: {', '.join(payload.get('scopes', []))}")
    return code


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Harmonizer Matrix cell/row freeze coordinator (HZP-0003).")
    p.add_argument("--root", help="Workspace root override (default: auto-discover or HZM_ROOT).")
    p.add_argument("--freeze-dir", help="Freeze state directory (default: <root>/audit_lane/matrix_freezes).")
    p.add_argument("--coords", help="Path to MATRIX_COORDINATES.md (auto-discovered if omitted).")
    p.add_argument("--json", action="store_true", default=False, help="Emit machine-readable JSON output.")

    common_sub = argparse.ArgumentParser(add_help=False)
    common_sub.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Emit machine-readable JSON output.")

    sub = p.add_subparsers(dest="cmd", required=True)

    pf = sub.add_parser("freeze", parents=[common_sub], help="Atomically freeze one or more matrix cells, rows, new slugs, or singletons.")
    pf.add_argument("--seat", required=True, help="Seat name (e.g. neon, mira, claude, colin).")
    pf.add_argument("--scope", nargs="+", required=True, help="Scopes: R#·T#, R#, T#, NEW:<slug>, SINGLETON:<name>, FILE:<rel>.")
    pf.add_argument("--ttl", type=int, default=DEFAULT_TTL_MINUTES, help=f"Lease TTL in minutes (default {DEFAULT_TTL_MINUTES}).")
    pf.add_argument("--note", default="", help="Short note describing the edit.")
    pf.add_argument("--branch", default=None, help="Optional git branch name.")
    pf.add_argument("--worktree", default=None, help="Optional relative worktree path.")
    pf.add_argument("--as-of", default=None, help="Optional ISO-8601 UTC timestamp for deterministic evaluation.")

    pc = sub.add_parser("check", parents=[common_sub], help="Read-only pre-flight conflict check (exit 0=PASS, 4=CONFLICT).")
    pc.add_argument("--seat", required=True)
    pc.add_argument("--scope", nargs="+", required=True)
    pc.add_argument("--as-of", default=None)

    pt = sub.add_parser("thaw", parents=[common_sub], help="Release active freeze lease(s).")
    pt.add_argument("--seat", required=True)
    pt.add_argument("--scope", nargs="*", help="Scope(s) to thaw.")
    pt.add_argument("--all", action="store_true", help="Thaw all leases held by --seat.")
    pt.add_argument("--force", action="store_true", help="Force-thaw another seat's lease (requires --reason).")
    pt.add_argument("--reason", default="", help="Reason required when using --force.")
    pt.add_argument("--as-of", default=None)

    ps = sub.add_parser("status", parents=[common_sub], help="Show active freezes.")
    ps.add_argument("--as-of", default=None)

    pp = sub.add_parser("prune", parents=[common_sub], help="Remove expired freeze leases.")
    pp.add_argument("--as-of", default=None)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    root = discover_workspace_root(args.root)
    fdir = default_freeze_dir(root, args.freeze_dir)
    handlers = {
        "freeze": cmd_freeze,
        "check": cmd_check,
        "thaw": cmd_thaw,
        "status": cmd_status,
        "prune": cmd_prune,
    }
    try:
        coords_path = discover_coords_path(root, args.coords)
        return handlers[args.cmd](args, root, fdir, coords_path)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return _emit({"status": "FAIL", "error": str(exc)}, args.json, EXIT_FAIL)


if __name__ == "__main__":
    raise SystemExit(main())
