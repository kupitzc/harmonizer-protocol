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

import argparse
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
from typing import Any, NoReturn

GLOBAL_REPO_ID = "_global"

SEAT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
REPO_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
CHANNEL_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,95}$")
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
WINDOWS_RESERVED_RE = re.compile(r"^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?$", re.IGNORECASE)

VALID_VISIBILITIES = frozenset({"public", "private", "commercial", "zone_only", "local_only"})

FORBIDDEN_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # Home paths need no leading boundary: a path glued to a flag (-I/home/x, -LC:/Users/x) is caught.
    (re.compile(r"[A-Za-z]:[/\\]Users[/\\][^/\\\s]+", re.IGNORECASE), "hardcoded personal user path"),
    (re.compile(r"/(?:Users|home)/[^/\s]+"), "hardcoded POSIX home path"),
    (re.compile(r"local_private", re.IGNORECASE), "local_private path reference"),
    (re.compile(r"BEGIN (?:RSA |EC |OPENSSH |PGP |ENCRYPTED )?PRIVATE KEY", re.IGNORECASE), "private key material"),
    (
        re.compile(
            # Prefixes match in any case and with no left or right boundary, so neither a glued prefix
            # (teamghp_, team_ghp_) nor a suffix hides a token. "sk-" appears inside words (risk-,
            # desk-), so a glued "sk-" needs a run of 20+ letters/digits (real keys; words have hyphens),
            # and a free-standing "sk-" (non-alphanumeric left edge) needs 20+ of [A-Za-z0-9_-].
            r"(?:ghp_[A-Za-z0-9]{20,}|gh[ousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{20,}"
            r"|AIza[0-9A-Za-z_-]{30,}"
            r"|sk-(?:proj|svcacct|admin|ant)-[A-Za-z0-9_-]{20,}"
            r"|sk-[A-Za-z0-9_]{20,}"
            r"|(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{20,})",
            re.IGNORECASE,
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


_UNICODE_ESCAPE_RE = re.compile(r"\\u([0-9a-fA-F]{4})")
_HEX_ESCAPE_RE = re.compile(r"\\x([0-9a-fA-F]{2})")
_PERCENT_ESCAPE_RE = re.compile(r"%([0-9a-fA-F]{2})")
_MULTI_BACKSLASH_RE = re.compile(r"\\{2,}")
_FOLD_MAX_ROUNDS = 8


def _fold_once(text: str) -> str:
    text = _MULTI_BACKSLASH_RE.sub(lambda _m: "\\", text)
    text = _UNICODE_ESCAPE_RE.sub(lambda m: chr(int(m.group(1), 16)), text)
    text = _HEX_ESCAPE_RE.sub(lambda m: chr(int(m.group(1), 16)), text)
    text = _PERCENT_ESCAPE_RE.sub(lambda m: chr(int(m.group(1), 16)), text)
    return text.replace("\\/", "/").replace('\\"', '"')


def fold_stages(text: str) -> list[str]:
    """The original text and every intermediate folding stage, ending at the fixed point."""
    stages = [text]
    for _ in range(_FOLD_MAX_ROUNDS):
        nxt = _fold_once(stages[-1])
        if nxt == stages[-1]:
            break
        stages.append(nxt)
    return stages


def fold_separator_escapes(text: str) -> str:
    """Undo escaping to a fixed point before matching, so nested encodings cannot hide a secret.

    Each round collapses backslash runs (nested JSON string escaping), decodes \\uXXXX, \\xXX and
    %XX escapes, and the JSON \\/ and \\" escapes; rounds repeat until nothing changes (cap 8).
    Used for matching only; callers never decode untrusted text for any other purpose.
    """
    for _ in range(_FOLD_MAX_ROUNDS):
        folded = _fold_once(text)
        if folded == text:
            break
        text = folded
    return text


_LOCAL_PATH_LABELS = frozenset({"hardcoded personal user path", "hardcoded POSIX home path"})


def redact_secrets(text: Any, *, keep_local_paths: bool = False) -> str:
    """Mask everything check_safe_text refuses.

    Matching covers the original text and every folding stage. When nothing matches at any stage the
    text is returned unchanged. Otherwise matches are masked in the original, then the text is folded
    one round and masked again, until a fixed point: whatever any stage flags is masked.
    """
    out = str(text or "")
    if forbidden_label(out, allow_local_paths=keep_local_paths) is None:
        return out
    pats = [(pat, label) for pat, label in FORBIDDEN_PATTERNS
            if not (keep_local_paths and label in _LOCAL_PATH_LABELS)]
    for _ in range(_FOLD_MAX_ROUNDS + 1):
        for pat, label in pats:
            out = pat.sub(f"<REDACTED:{label.replace(' ', '_')}>", out)
        nxt = _fold_once(out)
        if nxt == out:
            break
        out = nxt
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
    return forbidden_label(text) is not None


def check_safe_text(fields: list[str], *, allow_local_paths: bool = False) -> None:
    label = forbidden_label("\n".join(f for f in fields if f), allow_local_paths=allow_local_paths)
    if label is not None:
        raise ValueError(f"Refusing to write record containing {label}.")


def load_projects_index(root: Path) -> dict[str, dict[str, Any]]:
    registry = root / "projects.json"
    if not registry.is_file():
        return {}
    return parse_projects_index(json.loads(registry.read_text(encoding="utf-8-sig")), root)


_VIS_RANK = {"public": 0, "private": 1, "commercial": 2, "zone_only": 3, "local_only": 4}


def _more_restrictive(a: str, b: str) -> str:
    return a if _VIS_RANK.get(a, 4) >= _VIS_RANK.get(b, 4) else b


class ProjectIndex(dict):
    """A validated registry snapshot: ``{project_id: row}`` plus every path restriction.

    ``path_visibility`` (pass 1) holds the most restrictive declared visibility for every row with a
    usable path, whatever its ID: malformed, reserved and duplicate rows included. A path's effective
    visibility comes only from this table (same path or any parent, most restrictive wins), so
    dropping a row can never make anything look less private. Rows kept in the dict (pass 2) carry
    that effective visibility. ``withheld_count``: rows whose ID cannot be resolved (never named).
    ``blocked_ids``: IDs shared by several rows; resolving one raises.
    """

    path_visibility: dict[Path, str]
    public_paths: set[Path]
    withheld_count: int = 0
    blocked_ids: frozenset[str] = frozenset()

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.path_visibility = {}
        self.public_paths = set()

    def is_public_checkout(self, path: Path) -> bool:
        """True if ANY row (whatever its ID) declares this path or a parent public."""
        return any(path == pub or path.is_relative_to(pub) for pub in self.public_paths)

    def effective_visibility(self, path: Path, default: str = "zone_only") -> str:
        """The one canonical answer for "how private is this path"."""
        vis = None
        for root_path, root_vis in self.path_visibility.items():
            if path == root_path or path.is_relative_to(root_path):
                vis = root_vis if vis is None else _more_restrictive(vis, root_vis)
        if vis is None:
            vis = default
        # Disclosure stays at least as restrictive, but runtime records are never stored inside a
        # public checkout: a private or commercial claim on a public path is kept out of the repo.
        if vis in ("private", "commercial") and self.is_public_checkout(path):
            vis = "zone_only"
        return vis


def ensure_index(projects: dict[str, dict[str, Any]]) -> ProjectIndex:
    """Wrap a plain ``{id: row}`` dict (legacy callers, tests) as a ProjectIndex. A ProjectIndex is returned as is."""
    if isinstance(projects, ProjectIndex):
        return projects
    idx = ProjectIndex(projects)
    for row in projects.values():
        vis, _invalid = _row_visibility(row)
        path = Path(row["path"])
        idx.path_visibility[path] = _more_restrictive(idx.path_visibility.get(path, vis), vis)
        if vis == "public":
            idx.public_paths.add(path)
    for pid, row in projects.items():
        idx[pid] = dict(row, visibility=idx.effective_visibility(Path(row["path"])))
    return idx


def _row_visibility(row: dict[str, Any]) -> tuple[str, bool]:
    """A missing key defaults to zone_only (legacy registries); an explicit null, empty or unknown
    value is not trusted and becomes local_only."""
    if "visibility" not in row:
        return "zone_only", False
    raw_vis = row["visibility"]
    vis = raw_vis.strip().lower().replace("-", "_") if isinstance(raw_vis, str) else ""
    if vis not in VALID_VISIBILITIES:
        return "local_only", True  # Unknown visibility is never trusted: most restrictive class.
    return vis, False


def parse_projects_index(data: Any, root: Path) -> ProjectIndex:
    """Validate an already-read projects.json document (one read -> one consistent snapshot).

    Pass 1 records the path restriction of every row with a usable path, whatever its ID. Pass 2
    decides which IDs resolve: a malformed ID is dropped and counted (never named), a duplicated ID
    drops every row that shares it, and an ID that matches a forbidden pattern resolves only when its
    path is effectively local-only. Kept rows carry their effective (pass-1) visibility.
    """
    if not isinstance(data, dict) or not isinstance(data.get("projects"), list):
        raise TypeError("Expected projects.json with a projects list")
    idx = ProjectIndex()
    withheld = 0
    cands: list[tuple[Any, Path, bool, dict[str, Any]]] = []
    # Pass 1: restrictions from every row with a usable path.
    for row in data["projects"]:
        if not isinstance(row, dict):
            withheld += 1
            continue
        raw = row.get("path")
        if not isinstance(raw, str) or not raw.strip():
            withheld += 1
            continue
        path = (root / raw.strip()).resolve()
        vis, invalid = _row_visibility(row)
        idx.path_visibility[path] = _more_restrictive(idx.path_visibility.get(path, vis), vis)
        if vis == "public":
            idx.public_paths.add(path)
        cands.append((row.get("id"), path, invalid, row))
    # Structural conflict, checked before anything is dropped: a private checkout inside a public one.
    public = list(idx.public_paths)
    for path, vis in idx.path_visibility.items():
        if vis in ("private", "commercial") and any(path != pub and path.is_relative_to(pub) for pub in public):
            raise ValueError("A private project is nested inside a public checkout in projects.json")
    # Pass 2: which IDs resolve. The original value is validated before it is normalized.
    names: list[str | None] = []
    for raw_id, _path, _inv, _row in cands:
        ok = isinstance(raw_id, str) and _identifier_is_clean_or_reserved(raw_id)
        name = raw_id.strip().lower() if ok else None
        if name is not None and (not REPO_ID_RE.fullmatch(name) or WINDOWS_RESERVED_RE.fullmatch(name)):
            name = None
        names.append(name)
    counts: dict[str, int] = {}
    for name in names:
        if name is not None:
            counts[name] = counts.get(name, 0) + 1
    idx.blocked_ids = frozenset(n for n, c in counts.items() if c > 1)
    for name, (raw_id, path, invalid, row) in zip(names, cands, strict=True):
        if name is None:
            withheld += 1
            continue
        if name in idx.blocked_ids:
            continue
        eff = idx.effective_visibility(path)
        reserved = not (_identifier_is_clean(raw_id) and _identifier_is_clean(name))
        if reserved and eff != "local_only":
            withheld += 1
            continue
        idx[name] = dict(row, path=str(path), visibility=eff, registry_path=str(row["path"]).strip(),
                         declared_visibility=_row_visibility(row)[0])
        if invalid:
            idx[name]["visibility_invalid"] = True
        if reserved:
            idx[name]["id_outbound_withheld"] = True
    idx.withheld_count = withheld
    return idx


def _identifier_is_clean_or_reserved(raw_id: str) -> bool:
    """A registry ID may match only the reserved-word pattern (local_private), never a secret or path."""
    stages = [*fold_stages(raw_id), *fold_stages(raw_id.replace("-", "_"))]
    return not any(pat.search(stage) for stage in stages
                   for pat, label in FORBIDDEN_PATTERNS if label != "local_private path reference")


def forbidden_label(text: str, *, allow_local_paths: bool = False) -> str | None:
    """The first forbidden class found in ``text`` or in ANY of its folding stages, or None.

    Checking every stage (not only the fixed point) matters: folding can also break a match, e.g. a
    home directory named ``u1234...`` whose separator looks like a ``\\u1234`` escape."""
    for stage in fold_stages(text):
        for pat, label in FORBIDDEN_PATTERNS:
            if allow_local_paths and label in _LOCAL_PATH_LABELS:
                continue
            if pat.search(stage):
                return label
    return None


def outbound_gate(value: Any, kind: str, *, allow_local_paths: bool = False) -> None:
    """The final gate on a fully assembled outbound object (envelope, bus record, flag file, HUD row).

    The whole object is serialized and checked, so every field is covered, including fields added
    later. Raises ValueError naming only the kind and the class, never the content.
    """
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    label = forbidden_label(text, allow_local_paths=allow_local_paths)
    if label is not None:
        raise ValueError(f"Refusing outbound {kind}: it contains {label}.")


def refuse_forbidden_inputs(fields: dict[str, Any], *, allow_local_paths: bool = False) -> None:
    """Validate original caller values before anything is normalized, truncated or composed from them.

    Lists are checked item by item. The refusal names the field, never the value.
    """
    for name, value in fields.items():
        items = value if isinstance(value, (list, tuple)) else [value]
        for item in items:
            if item is None:
                continue
            if forbidden_label(str(item), allow_local_paths=allow_local_paths) is not None:
                raise ValueError(f"Refusing {name}: it contains forbidden content.")


def safe_cli_error(message: Any, argv: list[str] | None = None) -> str:
    """The one formatter for CLI error text: every argument value the user passed is replaced by
    ``<input>`` and the rest is redacted, so an error can name a field but never echo a value."""
    text = str(message)
    for value in sorted({a.split("=", 1)[-1] for a in (argv if argv is not None else sys.argv[1:])},
                        key=len, reverse=True):
        if len(value) >= 3 and not value.startswith("-"):
            text = text.replace(value, "<input>").replace(value.lower(), "<input>")
    return redact_secrets(text)


class SafeArgumentParser(argparse.ArgumentParser):
    """argparse that never prints argument values in its errors (subparsers inherit the class)."""

    def error(self, message: str) -> NoReturn:
        m = re.match(r"(argument [^:]+):", message)
        if m:
            text = f"{m.group(1)}: invalid value"
        elif message.startswith("unrecognized arguments"):
            text = "unrecognized arguments"
        else:
            text = safe_cli_error(message)
        self.print_usage(sys.stderr)
        self.exit(2, f"{self.prog}: error: {text}\n")


def outbound_repo_id(repo_id: str) -> str:
    """A repo ID as it may appear in anything that leaves the local machine or a git-tracked store."""
    if _identifier_is_clean(repo_id):
        return repo_id
    return "<withheld:" + hashlib.sha256(repo_id.encode("utf-8")).hexdigest()[:12] + ">"


def is_local_only_path(path: Path, projects: dict[str, dict[str, Any]]) -> bool:
    return ensure_index(projects).effective_visibility(path) == "local_only"


def resolve_repo(root: Path, repo_arg: str | None) -> tuple[str, Path, str]:
    if not repo_arg or repo_arg.strip().lower() == GLOBAL_REPO_ID:
        return GLOBAL_REPO_ID, root.resolve(), "zone_only"
    return resolve_repo_in(root, repo_arg, load_projects_index(root))


def resolve_repo_in(root: Path, repo_arg: str | None, projects: dict[str, dict[str, Any]]) -> tuple[str, Path, str]:
    """resolve_repo against an already-validated snapshot (no registry read). The visibility is the
    canonical effective one (ProjectIndex.effective_visibility) for registered and unregistered paths."""
    if not repo_arg or repo_arg.strip().lower() == GLOBAL_REPO_ID:
        return GLOBAL_REPO_ID, root.resolve(), "zone_only"
    idx = ensure_index(projects)
    key = repo_arg.strip().lower()
    if key in idx.blocked_ids:
        raise ValueError("Ambiguous project ID: several projects.json rows share it. Fix the registry.")
    candidate = (root / repo_arg).resolve()
    if key not in idx:
        key = next((pid for pid, row in idx.items() if Path(row["path"]) == candidate), "")
    if key:
        path = Path(idx[key]["path"])
        return key, path, idx.effective_visibility(path)
    if not candidate.is_dir():
        raise ValueError("Unknown project. Check --root and projects.json.")  # never echo the input
    name = re.sub(r"[^a-z0-9._-]+", "-", candidate.name.lower()).strip("-.") or "workspace"
    digest = hashlib.sha256(str(candidate).encode("utf-8")).hexdigest()[:12]
    # An unregistered path is never less private than zone_only, nor than any registry row over it.
    visibility = _more_restrictive(idx.effective_visibility(candidate), "zone_only")
    if visibility in ("private", "commercial"):
        visibility = "zone_only"  # unregistered: never in-repo storage, never evidence of a private checkout
    if not _identifier_is_clean(candidate.name):
        raise ValueError("Unregistered project path has a name that cannot be used as an ID.")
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
