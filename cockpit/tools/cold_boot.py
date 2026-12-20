#!/usr/bin/env python3
"""Super-tight hierarchical cold-boot packet builder for any agent interface.

Produces a compact, deterministic boot card telling any cold-starting agent:
  1. Which project is active (ID, visibility, path, git branch/HEAD, test cmd, goal/next).
  2. Which core directories exist (workspace-level + target project's top-level layout).
  3. The exact top-down hierarchy of `AGENTS.md` files from workspace root -> project -> subdir
     (root invariants always win; child files refine project specifics).
  4. Optional zero-burn live pickup delta (active seat flags, freezes, unread bus count, delta path).

Safe by construction:
  - Strictly enforces `privacy_policy.py` (never traverses forbidden/hard-banned segments or symlinks).
  - Never spawns WSL or network calls; sub-50ms local execution.
  - Supports `--rel-paths` so cross-seat envelopes never leak machine-specific personal paths.

Usage:
  python -B cold_boot.py --repo <ID> --seat <SEAT>
  python -B cold_boot.py --path <DIR> --seat <SEAT>
  python -B cold_boot.py --json
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import hzm_paths
import privacy_policy

SCHEMA_VERSION = "harmonizer.cold_boot.v1"

_NOISE_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "env",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        ".cache",
        ".hzm",
        ".agents",
        ".claude",
        "dist",
        "build",
        "target",
        "out",
        "temp",
        "tmp",
        "_tools",
        "archive",
        "exports",
        "bin",
        "obj",
        "Library",
        "Intermediate",
        "Saved",
        "DerivedDataCache",
    }
)

_KEY_ENTRY_FILES = (
    "START_HERE.md",
    "AGENTS.md",
    "COLD_START.md",
    "PROJECT_INDEX.md",
    "README.md",
    "pyproject.toml",
    "package.json",
    "Cargo.toml",
    "Makefile",
)

_SIBLING_AGENT_FILES = ("START_HERE.md", "CLAUDE.md", "GEMINI.md", "COLD_START.md")
_AUTO_LOADED_MAP_SEATS = frozenset({"neon", "mira", "claude"})
_DENSE_MAP_START = "<!-- HZM-BOOT-DENSE:START -->"
_DENSE_MAP_END = "<!-- HZM-BOOT-DENSE:END -->"
_DENSE_MAP_CANDIDATES: tuple[tuple[str, ...], ...] = (
    ("audit_lane", "KNOWLEDGE_CARD.md"),
    (".agents", "skills", "knowledge-map", "SKILL.md"),
    (".claude", "skills", "knowledge-map", "SKILL.md"),
)
_DENSE_MAP_MAX_CHARS = 4096


def _is_nested_subagent_call() -> bool:
    """True when running inside a nested cross-seat/subagent CLI execution (`HZM_CALL_DEPTH > 0`)."""
    raw = (os.environ.get("HZM_CALL_DEPTH") or "").strip()
    try:
        return int(raw) > 0
    except ValueError:
        return False


def _has_symlink_on_chain(root: Path, rel_parts: tuple[str, ...]) -> bool:
    cur = root
    if cur.is_symlink():
        return True
    for part in rel_parts:
        cur = cur / part
        if cur.is_symlink():
            return True
    return False


def load_dense_knowledge_map(root: Path) -> tuple[str | None, bool]:
    """Load the compact local operator knowledge-map block (strictly local non-envelope boots).

    Returns ``(text, truncated)``. Generic by construction: reads no hardcoded personal data,
    refuses symlinks or escapes outside ``root``, drops text matching ``has_forbidden_text``,
    and NEVER truncates silently (appends an explicit warning + stderr notice on overflow).
    """
    root_res = root.resolve()
    for rel_parts in _DENSE_MAP_CANDIDATES:
        if _has_symlink_on_chain(root_res, rel_parts):
            continue
        cand = root_res.joinpath(*rel_parts)
        if not cand.is_file():
            continue
        try:
            cand_res = cand.resolve()
            if not cand_res.is_relative_to(root_res):
                continue
            raw = cand_res.read_bytes()[:32768].decode("utf-8", errors="replace")
        except OSError:
            continue
        body = ""
        s_idx = raw.find(_DENSE_MAP_START)
        e_idx = raw.find(_DENSE_MAP_END, s_idx + len(_DENSE_MAP_START)) if s_idx != -1 else -1
        if s_idx != -1 and e_idx != -1:
            body = raw[s_idx + len(_DENSE_MAP_START) : e_idx].strip()
        elif rel_parts[-1] == "KNOWLEDGE_CARD.md":
            body = "\n".join(
                ln for ln in raw.splitlines() if ln.strip() and not ln.lstrip().startswith("#")
            ).strip()
        if not body:
            continue
        if hzm_paths.has_forbidden_text(body):
            continue
        truncated = False
        if len(body) > _DENSE_MAP_MAX_CHARS:
            warn_line = f"[TRUNCATED: dense knowledge map exceeded {_DENSE_MAP_MAX_CHARS} chars; trim source card]"
            budget = max(0, _DENSE_MAP_MAX_CHARS - len(warn_line) - 1)
            kept: list[str] = []
            used = 0
            for ln in body.splitlines():
                if used + len(ln) + 1 > budget:
                    break
                kept.append(ln)
                used += len(ln) + 1
            kept.append(warn_line)
            body = "\n".join(kept).strip()
            truncated = True
            print(
                f"cold_boot: dense map truncated at {_DENSE_MAP_MAX_CHARS} chars (trim source card)",
                file=sys.stderr,
            )
        if not body:
            continue
        return body, truncated
    return None, False


def _build_routing_line(repo_id: str) -> str:
    """Return a single ultra-compact routing-script cheat line scoped to `repo_id`."""
    scoped = repo_id and repo_id not in (hzm_paths.GLOBAL_REPO_ID, "<unknown>", "<withheld>") and not repo_id.startswith("<")
    repo_flag = f" --repo {repo_id}" if scoped else ""
    return (
        f'`hzm-web focus "Q"{repo_flag}` | `hzm-web impact FILE{repo_flag}` | '
        f"`hzm-do list` | `hzm-trap check` | `hzm-batch` | `hzm-gate` | `hzm-relay` | "
        f'`hzm-where find W` | `gw-recall "Q"`'
    )


def _load_local_traps_summary(root: Path, repo_id: str) -> str | None:
    """Return a 1-line summary of local fail traps (strictly local non-envelope boots)."""
    root_res = root.resolve()
    rel_parts = ("audit_lane", "fail_traps.jsonl")
    if _has_symlink_on_chain(root_res, rel_parts):
        return None
    p = root_res.joinpath(*rel_parts)
    if not p.is_file():
        return None
    rows: list[dict[str, Any]] = []
    try:
        for line in p.read_bytes()[:65536].decode("utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                if isinstance(obj, dict) and obj.get("defect_class"):
                    rows.append(obj)
            except ValueError:
                continue
    except OSError:
        return None
    if not rows:
        return None
    scoped = repo_id and repo_id not in (hzm_paths.GLOBAL_REPO_ID, "<unknown>", "<withheld>") and not repo_id.startswith("<")
    if scoped:
        repo_rows = [r for r in rows if str(r.get("repo") or "").strip() == repo_id]
        if repo_rows:
            names = ", ".join(str(r.get("defect_class") or "") for r in repo_rows[:3] if r.get("defect_class"))
            return f"{len(repo_rows)} repo [{names}] / {len(rows)} total (`hzm-trap match --repo {repo_id} --query \"...\"`)"
        return f"{len(rows)} workspace traps active (`hzm-trap match --repo {repo_id} --query \"...\"`)"
    return f"{len(rows)} active (`hzm-trap list` | `hzm-trap check <FILES>`)"


def _note_skip(section: str, exc: BaseException) -> None:
    print(f"cold_boot: {section} skipped ({hzm_paths.cli_error_text(exc)})", file=sys.stderr)


def _safe_rel(path: Path, root: Path) -> str | None:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return None


def _is_blocked(path: Path, root: Path, policy: privacy_policy.PrivacyPolicy) -> bool:
    if policy.is_hard_banned_any_path(path):
        return True
    # A name is outbound text: one that matches a forbidden pattern (token, home path, ...) is never listed.
    if hzm_paths.has_forbidden_text(path.name):
        return True
    rel = _safe_rel(path, root)
    if rel is not None and hzm_paths.has_forbidden_text(rel):
        return True
    return bool(rel is not None and rel not in ("", ".") and policy.is_forbidden_path(rel))


def load_registry_snapshot(root: Path) -> dict[str, dict[str, Any]] | None:
    """Read projects.json exactly once and validate it in memory (canonical parser, utf-8-sig).

    Enumeration and visibility are both derived from this one snapshot, so a registry edited
    mid-boot cannot split them. ``None`` means "visibility unknown": callers fail closed.
    """
    manifest = root / "projects.json"
    if not manifest.is_file():
        return None
    try:
        data = json.loads(manifest.read_text(encoding="utf-8-sig"))  # The only read.
        return hzm_paths.parse_projects_index(data, root)
    except (OSError, ValueError, TypeError) as exc:
        _note_skip("projects.json (visibility unknown, listing no subdirectories)", exc)
        return None


def effective_snapshot(snapshot: dict[str, dict[str, Any]] | None) -> hzm_paths.ProjectIndex | None:
    """The typed snapshot every consumer in this module reads. Rows already carry their effective
    visibility and the index keeps every path restriction (dropped rows included); a plain dict
    from a legacy caller is wrapped, never the other way round."""
    return None if snapshot is None else hzm_paths.ensure_index(snapshot)


def _snapshot_rows(snapshot: dict[str, dict[str, Any]] | None) -> list[dict[str, Any]]:
    return [dict(row, id=pid) for pid, row in (snapshot or {}).items()]


def _load_projects(root: Path) -> list[dict[str, Any]]:
    return _snapshot_rows(load_registry_snapshot(root))


def _is_abs_any(raw: str) -> bool:
    return bool(raw) and (
        Path(raw).is_absolute()
        or PurePosixPath(raw).is_absolute()
        or PureWindowsPath(raw).is_absolute()
        or raw.startswith(("\\", "/"))
    )


_HEX_RE = re.compile(r"\A[0-9a-f]{4,40}\Z")
_PATH_SAFE_SCOPES = ("root", "intermediate", "project")


def _allowlisted_packet(packet: dict[str, Any], snapshot: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Project a packet onto fields that are structurally safe for --rel-paths / cloud / public peers.

    Kept: validated IDs, enums, counts, hashes, single directory-entry names from enumeration,
    and workspace-relative paths computed from Path objects (or fixed placeholders). Every free-text
    field (project name, test_cmd, milestone, next_action, category, AGENTS.md headings and summaries,
    git branch, seat task notes, freeze scopes) is dropped, not filtered.
    """
    proj = packet["project"]
    pid = proj["id"] if (proj["id"] in snapshot or proj["id"] == hzm_paths.GLOBAL_REPO_ID) else "<unregistered>"
    pid = hzm_paths.outbound_repo_id(pid) if pid != "<unregistered>" else pid
    vis = str(proj.get("visibility") or "")
    vis = vis if vis in ("public", "private", "commercial", "zone_only", "local_only", "local-only", "workspace") else "unknown"
    seat = packet.get("seat")
    seat = seat if isinstance(seat, str) and hzm_paths.SEAT_RE.fullmatch(seat) else None
    core = packet.get("core_dirs") or {}
    delta = packet.get("live_delta") or {}
    git_st = delta.get("git") or {}

    def _seat_names(labels: list[str]) -> list[str]:
        names = [str(lbl).split("(", 1)[0] for lbl in labels or []]
        return [n for n in names if hzm_paths.SEAT_RE.fullmatch(n)]

    safe_delta: dict[str, Any] = {}
    if delta:
        safe_delta = {
            "git": {
                "is_git": bool(git_st.get("is_git")),
                "head": git_st.get("head") if _HEX_RE.fullmatch(str(git_st.get("head") or "")) else None,
                "dirty_count": int(git_st.get("dirty_count") or 0),
            },
            "active_seats": _seat_names(delta.get("active_seats") or []),
            "blocked_seats": _seat_names(delta.get("blocked_seats") or []),
            "freeze_count": len(delta.get("freezes") or []),
            "unread_bus": int(delta.get("unread_bus") or 0),
            "delta_doc": delta.get("delta_doc"),  # Computed by _safe_rel or a fixed placeholder.
        }
    cmd_repo = pid if pid not in ("<unregistered>", hzm_paths.GLOBAL_REPO_ID) and not pid.startswith("<") else "<ID>"
    cmd_seat = seat or "SEAT"
    reserved = tuple(pid_ for pid_, row in snapshot.items() if row.get("id_outbound_withheld"))
    return _withhold_forbidden({
        "schema_version": packet["schema_version"],
        "workspace_root": ".",
        "seat": seat,
        "project": {
            "id": pid,
            "name": pid,
            "visibility": vis,
            "path": proj.get("path"),  # Computed by _safe_rel or a fixed placeholder.
            "rel_path": proj.get("rel_path"),
            "has_project_agents_md": bool(proj.get("has_project_agents_md")),
        },
        "core_dirs": {
            "workspace": list(core.get("workspace") or []),
            "project": list(core.get("project") or []),
            "project_entry_files": list(core.get("project_entry_files") or []),
            **({"withheld": core["withheld"]} if core.get("withheld") else {}),
        },
        "agents_chain": [
            {
                "level": int(item.get("level") or 0),
                "scope": item["scope"] if item.get("scope") in _PATH_SAFE_SCOPES else "intermediate",
                "path": item.get("rel_path"),
                "rel_path": item.get("rel_path"),
                "dir_rel": item.get("dir_rel"),
                "bytes": int(item.get("bytes") or 0),
                "sha256_short": item.get("sha256_short") if _HEX_RE.fullmatch(str(item.get("sha256_short") or "")) else None,
                "siblings": [n for n in item.get("siblings") or [] if n in _SIBLING_AGENT_FILES],
            }
            for item in packet.get("agents_chain") or []
        ],
        "live_delta": safe_delta,
        "active_projects": [
            {"id": p["id"], "visibility": p.get("visibility"), "path": p.get("path")}
            for p in packet.get("active_projects") or []
            if p.get("id") in snapshot and hzm_paths.outbound_repo_id(p["id"]) == p["id"]
        ],
        "commands": {
            "boot": f"hzm-boot --repo {cmd_repo} --seat {cmd_seat}",
            "pickup": f"hzm-flag pickup --seat {cmd_seat} --repo {cmd_repo} --packet",
            "start": f'hzm-flag start --seat {cmd_seat} --repo {cmd_repo} --task "TASK" --json',
            "stop": f'hzm-flag stop --seat {cmd_seat} --repo {cmd_repo} --run-id RUN_ID --knows "..." --last-action "..."',
            "find": f"hzm-where find WORDS --project {cmd_repo}",
        },
    }, reserved)


def _withhold_forbidden(value: Any, reserved: tuple[str, ...] = ()) -> Any:
    """Final outbound gate on the allowlisted packet: a list entry that matches a forbidden pattern or
    names a reserved local-only project ID is dropped; any other such string becomes "<withheld>"."""
    def bad(text: str) -> bool:
        low = text.lower()
        return hzm_paths.has_forbidden_text(text) or any(r in low for r in reserved)

    if isinstance(value, dict):
        return {k: _withhold_forbidden(v, reserved) for k, v in value.items()}
    if isinstance(value, list):
        return [_withhold_forbidden(v, reserved) for v in value if not (isinstance(v, str) and bad(v))]
    if isinstance(value, str) and bad(value):
        return "<withheld>"
    return value


def _projects_index(projects: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {str(p["id"]): p for p in projects}


def _resolve_project_dir(root: Path, proj: dict[str, Any], policy: privacy_policy.PrivacyPolicy) -> Path | None:
    raw = str(proj.get("path") or "").strip()
    if not raw:
        return None
    p = Path(raw)
    cand = p if p.is_absolute() else (root / p)
    if policy.is_hard_banned_any_path(cand):
        return None
    try:
        resolved = cand.resolve()
    except OSError:
        return None
    if policy.is_hard_banned_any_path(resolved):
        return None
    return resolved


def infer_repo_from_path(
    root: Path,
    cwd: Path,
    projects: list[dict[str, Any]] | None = None,
    *,
    policy: privacy_policy.PrivacyPolicy | None = None,
) -> str | None:
    """Infer the deepest registered project ID containing `cwd` (safe against forbidden paths)."""
    pol = policy or privacy_policy.load_policy(root)
    if pol.is_hard_banned_any_path(cwd):
        return None
    try:
        resolved_cwd = cwd.resolve()
    except OSError:
        return None
    if pol.is_hard_banned_any_path(resolved_cwd):
        return None

    plist = projects if projects is not None else _load_projects(root)
    matches: list[tuple[int, int, int, str]] = []
    for p in plist:
        pdir = _resolve_project_dir(root, p, pol)
        if pdir is None:
            continue
        try:
            resolved_cwd.relative_to(pdir)
        except ValueError:
            continue
        depth = len(pdir.parts)
        active_rank = 1 if str(p.get("status") or "").lower() == "active" else 0
        vis_rank = 1 if str(p.get("visibility") or "").lower() == "private" else 0
        matches.append((depth, active_rank, vis_rank, str(p["id"])))

    if not matches:
        return None
    matches.sort(key=lambda t: (-t[0], -t[1], -t[2], t[3]))
    return matches[0][3]


def _extract_doc_brief(md_path: Path) -> tuple[str, str, int, str]:
    """Return (heading, 1-line summary, bytes, sha256_12) without loading huge files."""
    raw = md_path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()[:12]
    # Only whole lines within the first 8 KiB: a line the byte budget would cut is dropped, never
    # half-read, so a token across the boundary cannot escape redaction. Each line is redacted
    # before it is shortened (redact_clip).
    lines: list[str] = []
    budget = 8192
    with io.BytesIO(raw) as handle:
        while budget > 0:
            line = handle.readline(budget)
            if not line:
                break
            budget -= len(line)
            if not line.endswith(b"\n") and handle.tell() < len(raw):
                break  # incomplete final line
            lines.append(line.decode("utf-8", errors="replace"))
    heading = ""
    summary = ""
    for line in lines:
        s = line.strip()
        if not s or s.startswith("<!--") or s == "---":
            continue
        if s.startswith("#"):
            if not heading:
                heading = hzm_paths.redact_clip(s.lstrip("#").strip(), 100, keep="head")
            continue
        if not summary:
            summary = hzm_paths.redact_clip(" ".join(s.split()), 150, keep="head")
            if heading:
                break
    return heading or md_path.name, summary, len(raw), digest


def discover_agents_hierarchy(
    root: Path,
    target_dir: Path | None = None,
    *,
    policy: privacy_policy.PrivacyPolicy | None = None,
    rel_paths: bool = False,
) -> list[dict[str, Any]]:
    """Walk top-down from `root` to `target_dir`, collecting every non-symlink `AGENTS.md` in precedence order."""
    pol = policy or privacy_policy.load_policy(root)
    root_res = root.resolve()
    if pol.is_hard_banned_any_path(root_res):
        return []

    dirs_to_walk: list[Path] = [root_res]
    if target_dir is not None and not pol.is_hard_banned_any_path(target_dir):
        try:
            tgt_res = target_dir.resolve()
        except OSError:
            tgt_res = root_res
        if tgt_res != root_res and not pol.is_hard_banned_any_path(tgt_res):
            try:
                rel_parts = tgt_res.relative_to(root_res).parts
            except ValueError:
                rel_parts = ()
            cur = root_res
            for part in rel_parts:
                nxt = cur / part
                if nxt.is_symlink() or _is_blocked(nxt, root_res, pol):
                    break
                cur = nxt
                dirs_to_walk.append(cur)

    chain: list[dict[str, Any]] = []
    last_idx = len(dirs_to_walk) - 1
    for idx, d in enumerate(dirs_to_walk):
        if not d.is_dir() or d.is_symlink():
            continue
        agents_file = d / "AGENTS.md"
        if not agents_file.is_file() or agents_file.is_symlink():
            continue
        if _is_blocked(agents_file, root_res, pol):
            continue
        rel = _safe_rel(agents_file, root_res) or "AGENTS.md"
        heading, summary, size_b, sha12 = _extract_doc_brief(agents_file)
        if idx == 0:
            scope = "root"
        elif idx == last_idx:
            scope = "project"
        else:
            scope = "intermediate"
        siblings = [
            name
            for name in _SIBLING_AGENT_FILES
            if (d / name).is_file() and not (d / name).is_symlink() and not _is_blocked(d / name, root_res, pol)
        ]
        chain.append(
            {
                "level": len(chain),
                "scope": scope,
                "path": rel if rel_paths else str(agents_file),
                "rel_path": rel,
                "dir_rel": _safe_rel(d, root_res) or ".",
                "heading": heading,
                "summary": summary,
                "bytes": size_b,
                "sha256_short": sha12,
                "siblings": siblings,
            }
        )
    return chain


class _Disclosure:
    """The one answer to "may this path (or its name) be shown to this packet's audience", read from
    the canonical ProjectIndex by PATH. Two audiences:

    - "public": a target inside a public checkout, a target with no project record (failed
      inference), a cloud envelope for the workspace, or an unreadable registry. A path is shown only
      if a row at or above it is public and every row on the chain from the workspace root to it is
      public (any restricted row on the chain, above or below a public one, withholds it).
      Anything else, unregistered workspace folders included, is denied.
    - "team": a registered non-public project, or the workspace map the local operator asked for.
      Everything except local-only paths (a local-only target still sees its own tree).
    """

    def __init__(self, root: Path, index: Any, audience: str, own: Path | None = None) -> None:
        self.root = root
        self.index = index if hasattr(index, "path_visibility") else None
        self.audience = audience if audience in ("public", "team") else "public"
        self.own = own

    def allows(self, path: Path | str) -> bool:
        try:
            p = Path(path)
            res = (p if p.is_absolute() else self.root / p).resolve()
        except (OSError, ValueError):
            return False
        if self.index is None:
            return self.audience == "team"
        if self.audience == "public":
            return self._public(res)
        if self.own is not None and (res == self.own or res.is_relative_to(self.own)):
            return True
        return self.index.effective_visibility(res) != "local_only"

    def _public(self, res: Path) -> bool:
        """Public only if some row at or above the path is public and NO row anywhere along the
        chain from the workspace root to the path is anything else: the most restrictive row on the
        chain decides, so a public registration below a restricted one never reopens it."""
        if not any(res == pub or res.is_relative_to(pub) for pub in self.index.public_paths):
            return False
        return all(rvis == "public" for rpath, rvis in self.index.path_visibility.items()
                   if res == rpath or res.is_relative_to(rpath))


def _commands(cmd_repo: str, seat: str | None) -> dict[str, str]:
    clean_seat = (seat or "SEAT").strip().lower() if seat else "SEAT"
    return {
        "boot": f"hzm-boot --repo {cmd_repo} --seat {clean_seat}",
        "pickup": f"hzm-flag pickup --seat {clean_seat} --repo {cmd_repo} --packet",
        "start": f'hzm-flag start --seat {clean_seat} --repo {cmd_repo} --task "TASK" --json',
        "stop": f'hzm-flag stop --seat {clean_seat} --repo {cmd_repo} --run-id RUN_ID --knows "..." --last-action "..."',
        "find": f"hzm-where find WORDS --project {cmd_repo}",
    }


def _apply_disclosure(packet: dict[str, Any], disc: _Disclosure, root_res: Path, target_dir: Path | None) -> dict[str, Any]:
    """Final packet-level filter, run once after the packet is built and before anything renders it
    (JSON, text, Markdown, call envelope). Every path-bearing field keeps a path or name only if
    ``disc`` allows it; unknown values and placeholders are dropped for a public audience."""
    def ok(rel: Any) -> bool:
        text = str(rel or "")
        if not text or text.startswith("<"):
            return disc.audience == "team" and bool(text)
        return disc.allows(text)

    core = packet.get("core_dirs") or {}
    ws: list[str] = []
    for entry in core.get("workspace") or []:
        if entry.startswith("projects/{") and entry.endswith("}/"):
            names = entry.removeprefix("projects/{").removesuffix("}/").split(",")
            kept = [n for n in names if disc.allows(root_res / "projects" / n)]
            if kept:
                ws.append("projects/{" + ",".join(kept) + "}/")
            elif disc.allows(root_res / "projects"):
                ws.append("projects/")
        elif disc.allows(root_res / entry.rstrip("/")):
            ws.append(entry)
    core["workspace"] = ws
    tgt_ok = target_dir is not None and disc.allows(target_dir)
    if tgt_ok and target_dir is not None:
        core["project"] = [n for n in core.get("project") or [] if disc.allows(target_dir / n.rstrip("/"))]
        core["project_entry_files"] = [n for n in core.get("project_entry_files") or [] if disc.allows(target_dir / n)]
    else:
        core["project"], core["project_entry_files"] = [], []
    packet["core_dirs"] = core

    tgt_res = target_dir.resolve() if (tgt_ok and target_dir is not None) else None

    def dir_ok(d: Path) -> bool:
        # An ancestor of a disclosed target is already named by the target's own path.
        return (tgt_res is not None and tgt_res.is_relative_to(d)) or disc.allows(d)

    chain: list[dict[str, Any]] = []
    for item in packet.get("agents_chain") or []:
        d = (root_res / str(item.get("dir_rel") or ".")).resolve()
        if not d.is_relative_to(root_res):
            break
        # Every directory from the workspace root down to this one, with or without an AGENTS.md.
        parts = d.relative_to(root_res).parts
        steps = [root_res, *[root_res.joinpath(*parts[:i + 1]) for i in range(len(parts))]]
        if not all(dir_ok(x) for x in steps):
            break  # the hierarchy stops above the first directory this audience may not see
        chain.append(item)
    packet["agents_chain"] = chain

    packet["active_projects"] = [p for p in packet.get("active_projects") or [] if ok(p.get("path"))]

    proj = packet.get("project") or {}
    delta = packet.get("live_delta") or {}
    if not tgt_ok:
        # The project itself may not be shown: name no project and carry nothing derived from it
        # (identity, headings, commands, its seat notes, git state or delta document).
        for key in ("path", "rel_path", "id", "name", "category", "status"):
            if key in proj:
                proj[key] = "<withheld>"
        proj.update({"test_cmd": None, "milestone": "", "next_action": ""})
        packet["commands"] = _commands("<ID>", packet.get("seat"))
        for key in ("active_seats", "blocked_seats"):
            if key in delta:
                delta[key] = []
        if "unread_bus" in delta:
            delta["unread_bus"] = 0
        if "git" in delta:
            delta["git"] = {"is_git": False, "head": None, "dirty_count": 0}
        if delta:
            delta["delta_doc"] = None
    # Derived flags and counts come from the filtered data only.
    proj["has_project_agents_md"] = any(item.get("scope") in ("project", "intermediate") for item in chain)
    if delta.get("delta_doc") and not ok(delta["delta_doc"]):
        delta["delta_doc"] = None
    freezes = []
    for f in delta.get("freezes") or []:
        # Authorization precedes formatting; commas are legal inside a file name.
        if not isinstance(f, dict) or not isinstance(f.get("scopes"), list):
            continue
        scopes = f["scopes"]
        if all(isinstance(sc, str) and (not sc.upper().startswith("FILE:") or ok(sc[5:])) for sc in scopes):
            freezes.append(f"{f.get('seat', '')}:{','.join(scopes[:3])}")
    if "freezes" in delta:
        delta["freezes"] = freezes
    return packet


def discover_core_dirs(
    root: Path,
    target_dir: Path | None = None,
    *,
    policy: privacy_policy.PrivacyPolicy | None = None,
    max_entries: int = 14,
    projects: list[dict[str, Any]] | None = None,
    visibility: str | None = None,
    registry_ok: bool = True,
    index: hzm_paths.ProjectIndex | None = None,
    disclosure: _Disclosure | None = None,
) -> dict[str, Any]:
    """Return compact workspace core directories and target project's top-level layout.

    Registered visibility is enforced while enumerating: a directory at or inside a local-only
    project is never listed, and for a public target nothing at or inside a non-public project is.
    """
    pol = policy or privacy_policy.load_policy(root)
    root_res = root.resolve()
    if index is None and projects:
        # Legacy list of raw rows: parse them like a registry (paths relative to the root).
        index = hzm_paths.parse_projects_index({"projects": list(projects)}, root.resolve())
    if not registry_ok:
        # Visibility is unknown, so no directory name can be shown safely.
        return {"workspace": [], "project": [], "project_entry_files": [], "withheld": "registry_unreadable"}
    disc = disclosure or _Disclosure(
        root_res, index, "public" if str(visibility or "").lower() in ("public", "deny") else "team")

    def _hidden(path: Path) -> bool:
        return not disc.allows(path)

    ws_dirs: list[str] = []
    if root_res.is_dir():
        try:
            children = sorted(root_res.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            children = []
        for child in children:
            name = child.name
            if not child.is_dir() or child.is_symlink():
                continue
            if name.startswith(".") or name in _NOISE_DIRS:
                continue
            if (name != "audit_lane" and _is_blocked(child, root_res, pol)) or hzm_paths.has_forbidden_text(name):
                continue
            if _hidden(child):
                continue
            if name == "projects":
                sub_cats: list[str] = []
                try:
                    for sub in sorted(child.iterdir(), key=lambda p: p.name.lower()):
                        if (
                            sub.is_dir()
                            and not sub.is_symlink()
                            and not sub.name.startswith(".")
                            and sub.name.lower() != "personal"
                            and not _is_blocked(sub, root_res, pol)
                            and not _hidden(sub)
                        ):
                            sub_cats.append(sub.name)
                except OSError:
                    pass
                if sub_cats:
                    ws_dirs.append(f"projects/{{{','.join(sub_cats[:8])}}}/")
                else:
                    ws_dirs.append("projects/")
            else:
                ws_dirs.append(f"{name}/")

    proj_dirs: list[str] = []
    proj_files: list[str] = []
    if target_dir is not None and target_dir.is_dir() and not target_dir.is_symlink():
        try:
            tgt_res = target_dir.resolve()
        except OSError:
            tgt_res = None
        if tgt_res is not None and tgt_res != root_res and not _is_blocked(tgt_res, root_res, pol):
            try:
                p_children = sorted(tgt_res.iterdir(), key=lambda p: p.name.lower())
            except OSError:
                p_children = []
            for ch in p_children:
                if ch.is_symlink() or _is_blocked(ch, root_res, pol) or _hidden(ch):
                    continue
                if ch.is_dir():
                    if ch.name.startswith(".") or ch.name in _NOISE_DIRS:
                        continue
                    proj_dirs.append(f"{ch.name}/")
                elif ch.is_file() and ch.name in _KEY_ENTRY_FILES:
                    proj_files.append(ch.name)

    return {
        "workspace": ws_dirs[:max_entries],
        "project": proj_dirs[:max_entries],
        "project_entry_files": proj_files,
    }


def _git_quick_status(target_dir: Path | None) -> dict[str, Any]:
    if target_dir is None or not target_dir.is_dir():
        return {"is_git": False}
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        # Single git process (porcelain=v2 --branch) returns branch, HEAD oid, and dirty count together.
        st = subprocess.run(
            ["git", "-C", str(target_dir), "status", "--porcelain=v2", "--branch"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
            creationflags=flags,
        )
        if st.returncode != 0:
            return {"is_git": False}
        branch = "HEAD"
        head = "unknown"
        dirty_count = 0
        for line in (st.stdout or "").splitlines():
            if not line:
                continue
            if line.startswith("# branch.oid "):
                oid = line[13:].strip()
                head = "unborn" if oid == "(initial)" else (oid[:7] or "unknown")
            elif line.startswith("# branch.head "):
                bname = line[14:].strip()
                branch = "HEAD" if (not bname or bname == "(detached)") else bname
            elif not line.startswith("#"):
                dirty_count += 1
        return {
            "is_git": True,
            "branch": branch,
            "head": head,
            "dirty_count": dirty_count,
        }
    except (OSError, subprocess.SubprocessError):
        return {"is_git": False}


def collect_live_delta(
    root: Path,
    repo_id: str,
    target_dir: Path | None,
    *,
    seat: str | None = None,
    rel_paths: bool = False,
    resolved: tuple[str, Path, str] | None = None,
) -> dict[str, Any]:
    """Zero-burn read-only snapshot of git state, active seat flags, freezes, and unread bus messages.

    ``resolved`` is the (repo_id, path, effective visibility) triple from the boot's one registry
    snapshot. Without it the repo is resolved from a fresh registry read (standalone callers only).
    """
    delta: dict[str, Any] = {
        "git": _git_quick_status(target_dir),
        "active_seats": [],
        "blocked_seats": [],
        "freezes": [],
        "unread_bus": 0,
        "delta_doc": None,
    }

    if repo_id and repo_id != hzm_paths.GLOBAL_REPO_ID:
        try:
            import seat_flag  # type: ignore[import-not-found]

            r_id, r_path, r_vis = resolved if resolved is not None else hzm_paths.resolve_repo(root, repo_id)
            state_dir, _ = seat_flag.hzm_state_dir(root, r_id, r_path, r_vis)
            flags = seat_flag.load_seat_flags(state_dir, r_id)
            for sname, row in sorted(flags.items()):
                ph = str(row.get("phase") or "").lower()
                raw_note = str(row.get("task") or row.get("last_action") or ph).strip()
                if len(raw_note) > 48:
                    raw_note = hzm_paths.redact_clip(raw_note, 45, keep="head").rstrip() + "..."
                label = f"{sname}({raw_note})"
                if ph == "active":
                    delta["active_seats"].append(label)
                elif ph == "blocked":
                    delta["blocked_seats"].append(label)
            dd = state_dir / "PROJECT_DELTA.md"
            if dd.is_file():
                delta["delta_doc"] = (_safe_rel(dd, root) or "<external>") if rel_paths else str(dd)
        except Exception as exc:  # noqa: BLE001 - live delta is best-effort; say what was skipped.
            _note_skip("seat flags", exc)

        if target_dir is not None and not delta["delta_doc"]:
            cand = target_dir / ".hzm" / "PROJECT_DELTA.md"
            if cand.is_file():
                delta["delta_doc"] = (_safe_rel(cand, root) or "<external>") if rel_paths else str(cand)

    try:
        import matrix_freeze  # type: ignore[import-not-found]

        fdir = matrix_freeze.default_freeze_dir(root)
        active_leases, _ = matrix_freeze.load_leases(fdir, matrix_freeze.utc_now())
        for _, ls in (active_leases or [])[:6]:
            if isinstance(ls, dict):
                scopes = ls.get("scopes") or [ls.get("scope", "")]
                if isinstance(scopes, list):
                    delta["freezes"].append({"seat": ls.get("seat"), "scopes": list(scopes)})
    except Exception as exc:  # noqa: BLE001 - live delta is best-effort; say what was skipped.
        _note_skip("freezes", exc)

    if seat:
        try:
            import seat_bus  # type: ignore[import-not-found]

            inbox = seat_bus.list_inbox(
                root,
                repo_arg=repo_id or hzm_paths.GLOBAL_REPO_ID,
                seat=seat,
                unread_only=True,
                limit=20,
                include_self=False,
                resolved=resolved,
            )
            msgs = inbox.get("messages") if isinstance(inbox, dict) else []
            delta["unread_bus"] = len(msgs or [])
        except Exception as exc:  # noqa: BLE001 - live delta is best-effort; say what was skipped.
            _note_skip("bus inbox", exc)

    return delta


def _packet_disclosure(root_res: Path, registry: Any, repo_arg: str | None, cwd_path: Path | None,
                       target_dir: Path | None, proj_rec: dict | None, for_envelope: bool) -> _Disclosure:
    """Pick the packet's audience. The workspace map is only for a local operator who asked for it
    (no --repo, or --repo _global, from the workspace root); failed project inference, a cloud
    envelope without a project, and an unreadable registry all get the public (default-deny) view."""
    if registry is None:
        return _Disclosure(root_res, None, "public")
    asked = (repo_arg or "").strip()
    at_root = True
    if cwd_path is not None:
        try:
            at_root = cwd_path.resolve() == root_res
        except OSError:
            at_root = False
    if not for_envelope and (asked == hzm_paths.GLOBAL_REPO_ID or (not asked and at_root)):
        return _Disclosure(root_res, registry, "team")
    if proj_rec is None or target_dir is None:
        return _Disclosure(root_res, registry, "public")
    try:
        tgt = target_dir.resolve()
    except OSError:
        return _Disclosure(root_res, registry, "public")
    if registry.is_public_checkout(tgt):
        return _Disclosure(root_res, registry, "public")
    own = tgt if str(proj_rec.get("visibility") or "") in ("local_only", "local-only") else None
    return _Disclosure(root_res, registry, "team", own)


@dataclass(frozen=True)
class Target:
    """The boot's one resolved target: canonical ID, path, effective visibility and registry row.
    ``resolved`` is False for an unknown project (no path, nothing scoped to it is read)."""

    id: str
    path: Path | None
    visibility: str
    record: dict[str, Any] | None
    resolved: bool


def resolve_target(root_res: Path, repo_arg: str | None, cwd_path: Path | None, registry: Any,
                   projects: list[dict[str, Any]], policy: privacy_policy.PrivacyPolicy) -> Target:
    """Resolve the boot target once, through the canonical resolver (``resolve_repo_in``: case and
    paths normalized, unregistered paths given a generated ID). No --repo: infer the deepest
    registered project containing the cwd, else the workspace root."""
    asked = (repo_arg or "").strip()
    if not asked:
        asked = (infer_repo_from_path(root_res, cwd_path, projects, policy=policy) if cwd_path else None) or ""
    if not asked or asked.lower() == hzm_paths.GLOBAL_REPO_ID:
        return Target(hzm_paths.GLOBAL_REPO_ID, root_res, "zone_only", None, True)
    if registry is None:
        return Target("<unknown>", None, "local_only", None, False)
    try:
        rid, rpath, rvis = hzm_paths.resolve_repo_in(root_res, asked, registry)
    except ValueError as exc:
        _note_skip("project not in registry", exc)
        return Target("<unknown>", None, "local_only", None, False)
    if policy.is_hard_banned_any_path(rpath) or not rpath.is_dir():
        return Target("<unknown>", None, "local_only", None, False)
    row = registry.get(rid)
    return Target(rid, rpath.resolve(), rvis, dict(row) if isinstance(row, dict) else None, True)


def build_cold_boot_packet(
    root: Path,
    *,
    repo_arg: str | None = None,
    cwd: Path | str | None = None,
    seat: str | None = None,
    include_pickup: bool = True,
    terse: bool = True,
    rel_paths: bool = False,
    registry_snapshot: dict[str, dict[str, Any]] | None = None,
    for_envelope: bool = False,
    include_knowledge_map: bool | None = None,
) -> dict[str, Any]:
    """Assemble the complete hierarchical cold-boot packet for a project or workspace.

    ``for_envelope`` marks a packet that travels in a call envelope: it never gets the workspace map.

    Pass ``registry_snapshot`` (a ``hzm_paths.parse_projects_index`` result) to reuse the caller's
    already-validated registry, so a call's privacy decision and its boot context share one read.
    """
    root_res = root.resolve()
    policy = privacy_policy.load_policy(root_res)
    raw_registry = registry_snapshot if registry_snapshot is not None else load_registry_snapshot(root_res)
    registry = effective_snapshot(raw_registry)
    projects = _snapshot_rows(registry)
    cwd_path = Path(cwd).expanduser() if cwd else None
    # ONE resolution at entry; everything below (pickup, seat flags, unread counts, the filter and
    # rendering) uses this Target and nothing resolves the project again.
    target = resolve_target(root_res, repo_arg, cwd_path, registry, projects, policy)
    eff_repo = target.id
    proj_rec = target.record
    target_dir = target.path

    # If a subdirectory inside the project was passed via `cwd`, walk down to it so nested AGENTS.md files are found
    walk_target = target_dir
    if cwd_path is not None and target_dir is not None and not policy.is_hard_banned_any_path(cwd_path):
        try:
            c_res = cwd_path.resolve()
            c_res.relative_to(target_dir)
            if c_res.is_dir() and not _is_blocked(c_res, root_res, policy):
                walk_target = c_res
        except (ValueError, OSError):
            pass

    disclosure = _packet_disclosure(root_res, registry, repo_arg, cwd_path, target_dir, proj_rec, for_envelope)
    target_disclosed = target_dir is not None and disclosure.allows(target_dir)
    agents_chain = discover_agents_hierarchy(root_res, walk_target, policy=policy, rel_paths=rel_paths)
    core_dirs = discover_core_dirs(
        root_res,
        target_dir,
        policy=policy,
        projects=projects,
        registry_ok=registry is not None,
        index=registry,
        disclosure=disclosure,
    )
    live_delta: dict[str, Any] = {}
    if include_pickup and target_disclosed and target_dir is not None:
        # Pickup reads the SAME target: a hidden target has no pickup output at all.
        live_delta = collect_live_delta(root_res, target.id, target_dir, seat=seat if target.resolved else None,
                                        rel_paths=rel_paths,
                                        resolved=(target.id, target_dir, target.visibility))

    visibility = str((proj_rec or {}).get("visibility") or "workspace")
    is_local_only = visibility.lower() in ("local-only", "local_only")
    proj_rel = (
        _safe_rel(target_dir, root_res)
        if target_dir is not None
        else (str((proj_rec or {}).get("path") or "") if proj_rec else ".")
    )
    display_root = "." if rel_paths else str(root_res)
    if target_dir is None:
        display_proj_path = display_root
    elif rel_paths:
        # Never emit an absolute path under --rel-paths: an external project gets a placeholder.
        display_proj_path = proj_rel or ("<local-only>" if is_local_only else "<external>")
    else:
        display_proj_path = str(target_dir)

    commands = _commands(eff_repo if eff_repo != hzm_paths.GLOBAL_REPO_ID else "<ID>", seat)

    # Compact active projects list for _global workspace boots (strictly excluding local-only paths)
    active_projects: list[dict[str, str]] = []
    if eff_repo == hzm_paths.GLOBAL_REPO_ID:
        for p in projects:
            vis = p.get("visibility")
            # Effective visibility from the snapshot; anything outside the enum is never listed.
            if (vis not in hzm_paths.VALID_VISIBILITIES or vis == "local_only" or p.get("visibility_invalid")
                    or str(p.get("status") or "").lower() != "active"):
                continue
            raw_path = str(p.get("path") or "")
            if raw_path and _is_abs_any(raw_path):
                rel = _safe_rel(Path(raw_path), root_res) if Path(raw_path).is_absolute() else None
                raw_path = rel or ("<external>" if rel_paths else raw_path)
            active_projects.append(
                {
                    "id": str(p["id"]),
                    "path": raw_path,
                    "visibility": vis,
                    "category": str(p.get("category") or ""),
                }
            )

    has_project_agents = any(item["scope"] in ("project", "intermediate") for item in agents_chain)
    project_info = {
        "id": eff_repo,
        "name": str((proj_rec or {}).get("name") or ("Workspace Root" if eff_repo == hzm_paths.GLOBAL_REPO_ID else eff_repo)),
        "visibility": visibility,
        "category": str((proj_rec or {}).get("category") or "workspace"),
        "status": str((proj_rec or {}).get("status") or "active"),
        "path": display_proj_path,
        "rel_path": proj_rel or ".",
        "test_cmd": (proj_rec or {}).get("test_cmd"),
        "milestone": hzm_paths.redact_clip((proj_rec or {}).get("milestone") or "", 220, keep="head"),
        "next_action": hzm_paths.redact_clip((proj_rec or {}).get("next_action") or "", 220, keep="head"),
        "has_project_agents_md": has_project_agents,
    }

    packet: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "workspace_root": display_root,
        "seat": seat or None,
        "project": project_info,
        "core_dirs": core_dirs,
        "agents_chain": agents_chain,
        "live_delta": live_delta,
        "active_projects": active_projects,
        "commands": commands,
    }
    # One final disclosure filter over every path-bearing field, before any rendering.
    packet = _apply_disclosure(packet, disclosure, root_res, target_dir)
    if rel_paths:
        # Allowlist, not filter: only structurally safe fields survive (see _allowlisted_packet).
        packet = _allowlisted_packet(packet, registry or {})
    elif not for_envelope:
        try:
            import hzm_web  # type: ignore[import-not-found]

            ws = hzm_web.get_project_web_summary(root_res, eff_repo)
            if ws:
                packet["web_summary"] = ws
        except Exception:
            pass
        traps_line = _load_local_traps_summary(root_res, eff_repo)
        if traps_line:
            packet["traps_summary"] = traps_line
        packet["routing_line"] = _build_routing_line(eff_repo)
        seat_low = (seat or "").strip().lower()
        nested_call = _is_nested_subagent_call()
        if include_knowledge_map is None:
            want_map = (not nested_call) and (seat_low not in _AUTO_LOADED_MAP_SEATS)
        else:
            want_map = bool(include_knowledge_map)
        if want_map:
            kmap, truncated = load_dense_knowledge_map(root_res)
            if kmap:
                packet["knowledge_map"] = kmap
                if truncated:
                    packet["knowledge_map_truncated"] = True
        elif include_knowledge_map is None and (not nested_call) and seat_low in _AUTO_LOADED_MAP_SEATS:
            packet["knowledge_map_note"] = f"preloaded by {seat_low} baseline config (pass --map to print inline)"
    packet["terse_block"] = render_cold_boot_card(packet, terse=True)
    packet["markdown"] = render_cold_boot_card(packet, terse=False)
    packet["bytes"] = len(packet["terse_block"].encode("utf-8"))
    return packet


def render_cold_boot_card(packet: dict[str, Any], *, terse: bool = True) -> str:
    """Render a cold-boot packet into a super-tight text block or readable Markdown card."""
    proj = packet["project"]
    core = packet["core_dirs"]
    chain = packet["agents_chain"]
    delta = packet.get("live_delta") or {}
    git_st = delta.get("git") or {}
    seat = packet.get("seat") or "any"

    lines: list[str] = [
        f"[HZM COLD BOOT :: {proj['id']} ({proj['visibility']})]",
        f"WORKSPACE: {packet['workspace_root']} | PROJECT: {proj['name']} ({proj['path']}) | SEAT: {seat}",
    ]

    status_bits: list[str] = []
    if git_st.get("is_git"):
        dirty = f"{git_st['dirty_count']} dirty" if git_st.get("dirty_count") else "clean"
        branch = git_st.get("branch")
        status_bits.append(f"git={branch + '@' if branch else ''}{git_st.get('head') or '?'} ({dirty})")
    if proj.get("test_cmd"):
        status_bits.append(f"test=`{proj['test_cmd']}`")
    if status_bits:
        lines.append("STATE: " + " | ".join(status_bits))

    if proj.get("next_action"):
        lines.append(f"NEXT: {proj['next_action']}")
    elif proj.get("milestone") and not terse:
        lines.append(f"MILESTONE: {proj['milestone']}")

    ws_dirs = core.get("workspace") or []
    if ws_dirs:
        lines.append("CORE DIRS (workspace): " + ", ".join(ws_dirs))

    proj_dirs = core.get("project") or []
    proj_files = core.get("project_entry_files") or []
    if proj_dirs or proj_files:
        p_parts = []
        if proj_dirs:
            p_parts.append(", ".join(proj_dirs))
        if proj_files:
            p_parts.append("files: " + ", ".join(proj_files))
        lines.append("CORE DIRS (project): " + " | ".join(p_parts))
    if packet.get("web_summary"):
        lines.append(f"WEB INDEX: {packet['web_summary']}")
    if packet.get("traps_summary"):
        lines.append(f"TRAPS: {packet['traps_summary']}")

    lines.append("AGENTS HIERARCHY (follow top -> down; root safety/privacy/ask-first rules cannot be weakened):")
    if chain:
        for idx, item in enumerate(chain, 1):
            sib = f" [+{','.join(item['siblings'])}]" if (item.get("siblings") and not terse) else ""
            brief = item.get("heading") or ""
            if not terse and item.get("summary"):
                brief = f"{brief} — {item['summary']}"
            lines.append(f"  {idx}. [{item['scope'].upper()}] {item['path']}{' — ' + brief if brief else ''}{sib}")
    else:
        lines.append("  (no AGENTS.md files found along path)")

    if proj["id"] != hzm_paths.GLOBAL_REPO_ID and not proj.get("has_project_agents_md"):
        if str(proj.get("visibility")).lower() == "public":
            lines.append("  note: public repo intentionally has no project AGENTS.md (root AGENTS.md + projects.json apply).")
        else:
            lines.append("  note: no project-level AGENTS.md yet (follow root AGENTS.md).")

    active_projs = packet.get("active_projects") or []
    if active_projs:
        compact = ", ".join(f"{p['id']}({p['path']})" for p in active_projs[:12])
        more = f" +{len(active_projs) - 12} more" if len(active_projs) > 12 else ""
        lines.append(f"ACTIVE PROJECTS: {compact}{more}")

    delta_bits: list[str] = []
    if delta.get("active_seats"):
        delta_bits.append("active=" + ",".join(delta["active_seats"][:4]))
    if delta.get("blocked_seats"):
        delta_bits.append("blocked=" + ",".join(delta["blocked_seats"][:3]))
    if delta.get("freezes"):
        delta_bits.append("freezes=" + ",".join(delta["freezes"][:4]))
    elif delta.get("freeze_count"):
        delta_bits.append(f"freezes={delta['freeze_count']}")
    if delta.get("unread_bus"):
        delta_bits.append(f"unread_bus={delta['unread_bus']}")
    if delta.get("delta_doc"):
        delta_bits.append(f"delta={delta['delta_doc']}")
    if delta_bits:
        lines.append("LIVE DELTA: " + " | ".join(delta_bits))

    cmds = packet["commands"]
    if terse:
        lines.append(f"PICKUP: `{cmds['pickup']}`")
    else:
        lines.append("COMMANDS:")
        lines.append(f"  pickup: `{cmds['pickup']}`")
        lines.append(f"  start:  `{cmds['start']}`")
        lines.append(f"  stop:   `{cmds['stop']}`")
    if packet.get("routing_line"):
        lines.append(f"ROUTING: {packet['routing_line']}")
    if packet.get("knowledge_map"):
        lines.append("OPERATOR KNOWLEDGE MAP (skip basics -> target gaps/assumptions; full: knowledge-map skill):")
        for kline in str(packet["knowledge_map"]).splitlines():
            if kline.strip():
                lines.append(f"  {kline}")
    elif packet.get("knowledge_map_note"):
        lines.append(f"KNOWLEDGE MAP: {packet['knowledge_map_note']}")
    lines.append("[END HZM COLD BOOT]")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    hzm_paths.use_utf8_output()
    ap = argparse.ArgumentParser(description="Build a super-tight hierarchical cold-boot card for any agent interface.")
    ap.add_argument("--root", default=None, help="Workspace root containing projects.json (defaults to HZM_ROOT / discovery)")
    ap.add_argument("--repo", default=None, help="Registered project ID (or _global; auto-inferred from --path/cwd if omitted)")
    ap.add_argument("--path", default=None, help="Working directory used to infer project and nested AGENTS.md hierarchy")
    ap.add_argument("--seat", default=os.environ.get("HZM_SEAT") or None, help="Seat name (neon, mira, claude, local, etc.)")
    ap.add_argument("--no-pickup", action="store_true", help="Skip live git/flag/freeze/bus delta probes")
    ap.add_argument("--full", action="store_true", help="Emit expanded Markdown card instead of terse boot block")
    ap.add_argument("--rel-paths", action="store_true", help="Emit workspace-relative paths only (no personal/absolute paths)")
    map_grp = ap.add_mutually_exclusive_group()
    map_grp.add_argument("--map", dest="include_map", action="store_true", default=None, help="Force printing the dense local operator knowledge map inline")
    map_grp.add_argument("--no-map", dest="include_map", action="store_false", help="Omit the dense local operator knowledge map block")
    ap.add_argument("--json", action="store_true", help="Emit structured JSON packet")
    args = ap.parse_args(argv)

    root = hzm_paths.discover_root(args.root)
    cwd = Path(args.path) if args.path else Path.cwd()
    packet = build_cold_boot_packet(
        root,
        repo_arg=args.repo,
        cwd=cwd,
        seat=args.seat,
        include_pickup=not args.no_pickup,
        terse=not args.full,
        rel_paths=args.rel_paths,
        include_knowledge_map=args.include_map,
    )
    if args.json:
        print(json.dumps(packet, indent=2, ensure_ascii=False))
    else:
        print(packet["markdown"] if args.full else packet["terse_block"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
