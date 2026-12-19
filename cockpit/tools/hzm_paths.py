#!/usr/bin/env python3
"""Canonical Harmonizer pathing, channel layout, privacy guards, and atomic I/O helpers.

Single source of truth for where seat flags, campaign records, seat-to-seat channels,
swarm ledgers, local adapter registries, and run receipts live across private, commercial,
public, local-only, and global workspace scopes.

Privacy boundary (identical to seat_flag.py):
- private / commercial projects: <repo>/.hzm/{seats,campaign,channels,swarm}/
- public / local_only / zone_only / unregistered: <root>/audit_lane/seat_flags/<repo_id>/...
- workspace-wide (_global): <root>/audit_lane/global_channels/ and global_swarms/
- machine-local runtime (never committed to repos): <root>/.hzm/{adapters.json,runs/}
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

GLOBAL_REPO_ID = "_global"

SEAT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
REPO_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
CHANNEL_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,95}$")
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
WINDOWS_RESERVED_RE = re.compile(r"^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?$", re.IGNORECASE)

VALID_VISIBILITIES = frozenset({"public", "private", "commercial", "zone_only", "local_only"})

FORBIDDEN_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"[A-Za-z]:[/\\]Users[/\\][^/\\\s]+", re.IGNORECASE), "hardcoded personal user path"),
    (re.compile(r"(?<![A-Za-z0-9_])/(?:Users|home)/[^/\s]+"), "hardcoded POSIX home path"),
    (re.compile(r"local_private", re.IGNORECASE), "local_private path reference"),
    (re.compile(r"BEGIN (?:RSA |EC |OPENSSH |PGP )?PRIVATE KEY"), "private key material"),
    (
        re.compile(
            # No left or right boundary for the distinctive prefixes: neither a glued prefix
            # (teamghp_..., team_ghp_...) nor a suffix can hide a token. "sk-" is common inside words
            # (risk-, desk-), so a bare "sk-" run needs a non-alphanumeric left edge, unless the run
            # has the mixed case and digits of a real key, in which case any prefix is caught.
            r"(?:ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AIza[0-9A-Za-z_-]{30,}"
            r"|(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{20,}"
            r"|sk-(?=[A-Za-z0-9_-]*[A-Z])(?=[A-Za-z0-9_-]*[0-9])[A-Za-z0-9_-]{20,})"
        ),
        "secret token",
    ),
]


def utc_now_str() -> str:
    return datetime.now(UTC).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_now_us_str() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def utc_compact_str() -> str:
    return datetime.now(UTC).replace(microsecond=0).strftime("%Y%m%dT%H%M%SZ")


def utc_compact_us_str() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%S_%fZ")


def use_utf8_output() -> None:
    """Prevent Windows cp1252 pipe crashes on UTF-8 symbols."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError):
            pass


def discover_root(explicit: str | None = None) -> Path:
    if explicit:
        return Path(explicit).expanduser().resolve()
    env = os.environ.get("HZM_ROOT")
    if env:
        return Path(env).expanduser().resolve()
    here = Path(__file__).resolve()
    for cand in (here.parent.parent, Path.cwd().resolve(), *Path.cwd().resolve().parents):
        if (cand / "projects.json").is_file():
            return cand
    for cand in (here.parent.parent, Path.cwd().resolve(), *Path.cwd().resolve().parents):
        if (cand / "audit_lane").is_dir():
            return cand
    return here.parent.parent


def _identifier_is_clean(name: str) -> bool:
    """An identifier may not carry anything check_safe_text forbids (checked as typed and lowercased)."""
    return not (has_forbidden_text(name) or has_forbidden_text(name.replace("-", "_")))


def clean_seat(value: str) -> str:
    name = value.lower().strip()
    if not SEAT_RE.fullmatch(name) or WINDOWS_RESERVED_RE.fullmatch(name) or not _identifier_is_clean(value) \
            or not _identifier_is_clean(name):
        raise ValueError("Invalid seat ID (pattern or forbidden content).")
    return name


def clean_channel(value: str) -> str:
    name = value.lower().strip()
    if (not CHANNEL_RE.fullmatch(name) or ".." in name or WINDOWS_RESERVED_RE.fullmatch(name)
            or not _identifier_is_clean(value) or not _identifier_is_clean(name)):
        raise ValueError("Invalid channel ID (pattern or forbidden content).")
    return name


def clean_repo_id(value: str) -> str:
    name = value.lower().strip()
    if (not REPO_ID_RE.fullmatch(name) or WINDOWS_RESERVED_RE.fullmatch(name)
            or not _identifier_is_clean(value) or not _identifier_is_clean(name)):
        raise ValueError("Invalid project ID (pattern or forbidden content).")
    return name


def clean_slug(value: str, label: str = "identifier") -> str:
    name = value.lower().strip()
    if (not SLUG_RE.fullmatch(name) or WINDOWS_RESERVED_RE.fullmatch(name)
            or not _identifier_is_clean(value) or not _identifier_is_clean(name)):
        raise ValueError(f"Invalid {label} (pattern or forbidden content).")
    return name


def dm_channel(seat_a: str, seat_b: str) -> str:
    a, b = sorted((clean_seat(seat_a), clean_seat(seat_b)))
    return clean_channel(f"dm--{a}--{b}")


def inbox_channel(seat: str) -> str:
    return clean_channel(f"inbox--{clean_seat(seat)}")


def room_channel(topic: str) -> str:
    return clean_channel(f"room--{clean_slug(topic, 'room topic')}")


def swarm_channel(swarm_id: str) -> str:
    return clean_channel(f"swarm--{clean_slug(swarm_id, 'swarm id')}")


_ASCII_UNICODE_ESCAPE_RE = re.compile(r"\\u00([2-7][0-9a-fA-F])")
_PERCENT_SEPARATOR_RE = re.compile(r"%(2[dDfF]|3[aA]|5[cCfF])")
_MULTI_BACKSLASH_RE = re.compile(r"\\{2,}")


def fold_separator_escapes(text: str) -> str:
    """Undo escaping so escaped secrets and paths are visible to FORBIDDEN_PATTERNS.

    Folds every ``\\u00XX`` escape of a printable ASCII character (so ``\\u005c`` and ``\\u005f``
    cannot hide a separator or a token underscore), the JSON ``\\/`` escape, percent-encoded
    ``- / : \\ _``, and runs of backslashes from nested JSON escaping.
    """
    text = _ASCII_UNICODE_ESCAPE_RE.sub(lambda m: chr(int(m.group(1), 16)), text)
    text = _PERCENT_SEPARATOR_RE.sub(lambda m: chr(int(m.group(1), 16)), text)
    text = text.replace("\\/", "/")
    return _MULTI_BACKSLASH_RE.sub(lambda _m: "\\", text)


_LOCAL_PATH_LABELS = frozenset({"hardcoded personal user path", "hardcoded POSIX home path"})


def redact_secrets(text: Any, *, keep_local_paths: bool = False) -> str:
    """Mask everything check_safe_text refuses. Matching runs on the escape-folded text.

    ``keep_local_paths`` mirrors ``check_safe_text(allow_local_paths=True)`` for local-only stores:
    home paths stay, every other forbidden class is still masked.
    """
    out = str(text or "")
    folded = fold_separator_escapes(out)
    for pat, label in FORBIDDEN_PATTERNS:
        if keep_local_paths and label in _LOCAL_PATH_LABELS:
            continue
        if pat.search(folded):
            out = folded = pat.sub(f"<REDACTED:{label.replace(' ', '_')}>", folded)
    return out


def redact_clip(text: Any, limit: int, *, keep: str = "tail") -> str:
    """The one way to shorten untrusted text: redact the whole string first, then truncate.

    Truncating first can cut a secret or home path into a fragment no pattern matches.
    ``keep`` is ``"tail"`` (last ``limit`` chars) or ``"head"`` (first ``limit`` chars).
    """
    red = redact_secrets(text)
    if limit <= 0:
        return ""
    return red[-limit:] if keep == "tail" else red[:limit]


def has_forbidden_text(text: str) -> bool:
    folded = fold_separator_escapes(text)
    return any(pat.search(folded) for pat, _label in FORBIDDEN_PATTERNS)


def check_safe_text(fields: list[str], *, allow_local_paths: bool = False) -> None:
    # Match on the escape-folded text too, so JSON-escaped paths cannot pass the gate.
    joined = fold_separator_escapes("\n".join(f for f in fields if f))
    for pat, label in FORBIDDEN_PATTERNS:
        if allow_local_paths and label in _LOCAL_PATH_LABELS:
            continue
        if pat.search(joined):
            raise ValueError(f"Refusing to write record containing {label}.")


def load_projects_index(root: Path) -> dict[str, dict[str, Any]]:
    registry = root / "projects.json"
    if not registry.is_file():
        return {}
    return parse_projects_index(json.loads(registry.read_text(encoding="utf-8-sig")), root)


class ProjectIndex(dict):
    """A validated registry snapshot: ``{project_id: row}`` plus what was left out.

    ``withheld_count``: rows dropped for a malformed ID or path (never named anywhere).
    ``blocked_ids``: IDs shared by two or more rows; all of those rows are dropped and resolving
    the ID raises. ``restricted_paths``: local-only paths of dropped rows, so dropping a row can
    never make anything under it look less private.
    """

    withheld_count: int = 0
    blocked_ids: frozenset[str] = frozenset()
    restricted_paths: tuple[Path, ...] = ()


def _row_visibility(raw_vis: Any) -> tuple[str, bool]:
    vis = (raw_vis.strip().lower().replace("-", "_") if isinstance(raw_vis, str) and raw_vis.strip()
           else "zone_only" if raw_vis is None else "")
    if vis not in VALID_VISIBILITIES:
        return "local_only", True  # Unknown visibility is never trusted: most restrictive class.
    return vis, False


def parse_projects_index(data: Any, root: Path) -> ProjectIndex:
    """Validate an already-read projects.json document (one read -> one consistent snapshot).

    One bad row never takes down the registry: a malformed row is dropped and counted, never named.
    An ID that matches a forbidden pattern is kept only if the project is effectively local-only
    (it is never exported; outbound writers withhold it), and is dropped otherwise.
    """
    if not isinstance(data, dict) or not isinstance(data.get("projects"), list):
        raise TypeError("Expected projects.json with a projects list")
    withheld = 0
    cands: list[tuple[str, Path, str, bool, dict[str, Any]]] = []
    for row in data["projects"]:
        if not isinstance(row, dict):
            withheld += 1
            continue
        name = str(row.get("id") or "").strip().lower()
        raw = row.get("path")
        if not REPO_ID_RE.fullmatch(name) or WINDOWS_RESERVED_RE.fullmatch(name) \
                or not isinstance(raw, str) or not raw.strip():
            withheld += 1
            continue
        vis, invalid = _row_visibility(row.get("visibility"))
        cands.append((name, (root / raw.strip()).resolve(), vis, invalid, row))
    # Local-only roots come from every well-formed row, dropped or not, so nothing widens.
    local_roots = [path for _n, path, vis, _i, _r in cands if vis == "local_only"]

    def _eff_local(path: Path) -> bool:
        return any(path == lr or path.is_relative_to(lr) for lr in local_roots)

    counts: dict[str, int] = {}
    for name, *_rest in cands:
        counts[name] = counts.get(name, 0) + 1
    blocked = frozenset(n for n, c in counts.items() if c > 1)
    projects = ProjectIndex()
    paths: dict[Path, str] = {}
    for name, path, vis, invalid, row in cands:
        if name in blocked:
            continue
        if not _identifier_is_clean(name) and not _eff_local(path):
            withheld += 1
            continue
        if path in paths and paths[path] != vis:
            raise ValueError("Conflicting visibility for the same project path in projects.json")
        paths[path] = vis
        projects[name] = dict(row, path=str(path), visibility=vis)
        if invalid:
            projects[name]["visibility_invalid"] = True
        if not _identifier_is_clean(name):
            projects[name]["id_outbound_withheld"] = True
    public = [p for p, v in paths.items() if v == "public"]
    for row in projects.values():
        if row["visibility"] in ("private", "commercial") and any(
            Path(row["path"]).is_relative_to(parent) for parent in public
        ):
            raise ValueError("A private project is nested inside a public checkout in projects.json")
    projects.withheld_count = withheld
    projects.blocked_ids = blocked
    projects.restricted_paths = tuple(lr for lr in local_roots
                                      if not any(Path(r["path"]) == lr for r in projects.values()))
    return projects


def outbound_repo_id(repo_id: str) -> str:
    """A repo ID as it may appear in anything that leaves the local machine or a git-tracked store."""
    if _identifier_is_clean(repo_id):
        return repo_id
    return "<withheld:" + hashlib.sha256(repo_id.encode("utf-8")).hexdigest()[:12] + ">"


def is_local_only_path(path: Path, projects: dict[str, dict[str, Any]]) -> bool:
    if any(path.is_relative_to(p) for p in getattr(projects, "restricted_paths", ())):
        return True
    return any(row["visibility"] == "local_only" and path.is_relative_to(Path(row["path"]))
               for row in projects.values())


def resolve_repo(root: Path, repo_arg: str | None) -> tuple[str, Path, str]:
    if not repo_arg or repo_arg.strip().lower() == GLOBAL_REPO_ID:
        return GLOBAL_REPO_ID, root.resolve(), "zone_only"
    return resolve_repo_in(root, repo_arg, load_projects_index(root))


def resolve_repo_in(root: Path, repo_arg: str | None, projects: dict[str, dict[str, Any]]) -> tuple[str, Path, str]:
    """resolve_repo against an already-validated snapshot (no registry read). Visibility is effective:
    anything inside a local-only project is local-only."""
    if not repo_arg or repo_arg.strip().lower() == GLOBAL_REPO_ID:
        return GLOBAL_REPO_ID, root.resolve(), "zone_only"
    key = repo_arg.strip().lower()
    if key in getattr(projects, "blocked_ids", ()):
        raise ValueError("Ambiguous project ID: several projects.json rows share it. Fix the registry.")
    candidate = (root / repo_arg).resolve()
    if key not in projects:
        key = next((pid for pid, row in projects.items() if Path(row["path"]) == candidate), "")
    if key:
        row = projects[key]
        path = Path(row["path"])
        return key, path, "local_only" if is_local_only_path(path, projects) else row["visibility"]
    if not candidate.is_dir():
        raise ValueError(f"Unknown project {redact_secrets(repo_arg)!r}. Check --root and projects.json.")
    name = re.sub(r"[^a-z0-9._-]+", "-", candidate.name.lower()).strip("-.") or "workspace"
    digest = hashlib.sha256(str(candidate).encode("utf-8")).hexdigest()[:12]
    visibility = "local_only" if is_local_only_path(candidate, projects) else "zone_only"
    # A derived ID is validated like a registered one before any run/channel/message ID is composed from it.
    return clean_repo_id(f"{name[:48]}-{digest}"), candidate, visibility


def _reject_symlink_chain(path: Path, stop_at: Path) -> None:
    cur = path
    stop = stop_at.resolve()
    while True:
        if cur.is_symlink() or getattr(os.path, "isjunction", lambda _: False)(cur):
            raise ValueError(f"Refusing redirected symlink path: {cur}")
        if cur == stop or cur.parent == cur:
            break
        cur = cur.parent


def hzm_state_dir(root: Path, repo_id: str, repo_path: Path, visibility: str) -> tuple[Path, str]:
    if repo_id == GLOBAL_REPO_ID:
        path, placement = root / "audit_lane" / "global_state", "zone_global"
    elif visibility in ("private", "commercial"):
        path, placement = repo_path / ".hzm", "in_repo"
    else:
        path, placement = root / "audit_lane" / "seat_flags" / repo_id, "zone_private"
        if path.resolve().is_relative_to(repo_path.resolve()):
            raise ValueError(
                "Private Zone would be inside the target. Select an external workspace root."
            )
    _reject_symlink_chain(path, root if placement != "in_repo" else repo_path)
    return path, placement


def channels_root(root: Path, repo_id: str, repo_path: Path, visibility: str) -> tuple[Path, str]:
    if repo_id == GLOBAL_REPO_ID:
        path, placement = root / "audit_lane" / "global_channels", "zone_global"
        _reject_symlink_chain(path, root)
        return path, placement
    state, placement = hzm_state_dir(root, repo_id, repo_path, visibility)
    path = state / "channels"
    _reject_symlink_chain(path, state)
    return path, placement


def swarm_root(root: Path, repo_id: str, repo_path: Path, visibility: str) -> tuple[Path, str]:
    if repo_id == GLOBAL_REPO_ID:
        path, placement = root / "audit_lane" / "global_swarms", "zone_global"
        _reject_symlink_chain(path, root)
        return path, placement
    state, placement = hzm_state_dir(root, repo_id, repo_path, visibility)
    path = state / "swarm"
    _reject_symlink_chain(path, state)
    return path, placement


def local_runtime_dir(root: Path) -> Path:
    """Machine-local runtime state (.hzm/adapters.json, .hzm/runs/). Never committed to repos."""
    path = root / ".hzm"
    _reject_symlink_chain(path, root)
    return path


def adapters_registry_path(root: Path) -> Path:
    env = os.environ.get("HZM_ADAPTERS_FILE")
    if env:
        return Path(env).expanduser().resolve()
    return local_runtime_dir(root) / "adapters.json"


def runs_dir(root: Path) -> Path:
    return local_runtime_dir(root) / "runs"


def alloc_state_path(root: Path) -> Path:
    env = os.environ.get("HZM_ALLOC_FILE")
    if env:
        return Path(env).expanduser().resolve()
    return local_runtime_dir(root) / "alloc_state.json"


def win_to_wsl_path(path: Path | str) -> str:
    """Convert a Windows drive path (C:\\mira\\foo) to WSL (/mnt/c/mira/foo); pass POSIX paths through."""
    text = str(path)
    if text.startswith("/"):
        return text
    m = re.match(r"^([A-Za-z]):[/\\]?(.*)$", text)
    if not m:
        return text.replace("\\", "/")
    drive = m.group(1).lower()
    rest = m.group(2).replace("\\", "/").lstrip("/")
    return f"/mnt/{drive}/{rest}" if rest else f"/mnt/{drive}"


def create_exclusive_json(path: Path, payload: dict[str, Any]) -> None:
    """Publish a complete message exactly once, including for concurrent readers."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = (json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".message-", suffix=".tmp")
    tmp = Path(name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        if os.name == "nt":
            os.rename(tmp, path)  # Windows rename refuses an existing destination.
        else:
            os.link(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """Atomically replace a mutable JSON file (cursor, registry, or swarm ledger)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError(f"Refusing to overwrite symlink {path}")
    text = json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _try_guard(fd: int) -> bool:
    """Try one process-scoped lock on a stable file. Closing the handle releases it."""
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
            return False
        raise
    return True


@contextmanager
def file_lock(lock_path: Path, *, timeout_sec: float = 10.0, stale_sec: float = 60.0) -> Iterator[None]:
    """Single-host lock. A live holder keeps ownership regardless of elapsed time."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    guard = lock_path.with_name(lock_path.name + ".guard")
    _reject_symlink_chain(guard, lock_path.parent)
    deadline = time.monotonic() + timeout_sec
    marker = {"pid": os.getpid(), "utc": utc_now_str(), "kernel_guard": True}
    # Keep the guard inode stable across acquisitions. The adjacent JSON exists only
    # while occupied and also keeps older O_EXCL clients from claiming a busy slot.
    with guard.open("a+b") as handle:
        handle.seek(0)
        while not _try_guard(handle.fileno()):
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out waiting for lock {lock_path}")
            time.sleep(0.02)
        while True:
            try:
                create_exclusive_json(lock_path, marker)
                break
            except FileExistsError:
                _reject_symlink_chain(lock_path, lock_path.parent)
                try:
                    old = json.loads(lock_path.read_text(encoding="utf-8"))
                    age = time.time() - lock_path.stat().st_mtime
                except FileNotFoundError:
                    continue
                except (ValueError, UnicodeError):
                    old, age = {}, 0
                if isinstance(old, dict) and old.get("kernel_guard") is True:
                    # Only a dead guarded process can have left a marker at this point.
                    lock_path.unlink(missing_ok=True)
                    continue
                if time.monotonic() >= deadline:
                    detail = " (legacy marker; confirm its owner has stopped)" if age >= stale_sec else ""
                    raise TimeoutError(f"Timed out waiting for lock {lock_path}{detail}")
                time.sleep(0.02)
        try:
            yield
        finally:
            lock_path.unlink(missing_ok=True)
