#!/usr/bin/env python3
"""Fast, privacy-safe directory access index across workspace projects.

Usage:
  python tools/where.py projects
  python tools/where.py build
  python tools/where.py find <query> [--project <id>] [--limit N] [--refresh]
  python tools/where.py tree <project_id> [--depth 2] [--refresh]
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

INDEX_VERSION = 5
SHARD_SAFE_RE = re.compile(r"[^a-zA-Z0-9._-]+")
CACHE_TTL_SECONDS = 24 * 60 * 60
DEFAULT_FIND_LIMIT = 50
DEFAULT_TREE_DEPTH = 2
MAX_TREE_CHILDREN = 40

SKIP_DIR_NAMES = frozenset({
    ".git",
    ".human-ai-cockpit",
    "node_modules",
    ".venv",
    "venv",
    ".env",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    ".tox",
    ".nox",
    "library",
    "temp",
    "intermediate",
    "binaries",
    "deriveddatacache",
    "saved",
    "dist",
    "build",
    "obj",
    "bin",
    ".godot",
    ".ue5",
    ".vs",
    ".idea",
    ".cache",
    "logs",
    "usersettings",
    "target",
    ".next",
    ".nuxt",
    "coverage",
    "htmlcov",
    "uv-cache",
    "local_private",
    "audit_lane",
    ".hzm",
})

_TOOLS_DIR = Path(__file__).resolve().parent
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))
import privacy_policy as _privacy_policy

BASE_SKIP_DIR_NAMES = frozenset(SKIP_DIR_NAMES | _privacy_policy.BASE_FORBIDDEN_SEGMENTS)
SKIP_DIR_NAMES = BASE_SKIP_DIR_NAMES


def _workspace_policy(root: Path) -> tuple[frozenset[str], str]:
    pol = _privacy_policy.load_policy(root)
    return frozenset(BASE_SKIP_DIR_NAMES | pol.forbidden_segments), pol.policy_sha256

SKIP_REL_PREFIXES = ("content/startercontent",)


def is_local_only(project: dict[str, Any]) -> bool:
    return str(project.get("visibility", "")).strip().lower() not in {"private", "commercial", "public"}


def load_manifest(root: Path) -> list[dict[str, Any]]:
    manifest_path = root / "projects.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Missing manifest: {manifest_path}")
    data = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict) or "projects" not in data:
        raise ValueError("Expected a projects list in projects.json")
    projects = data["projects"]
    if not isinstance(projects, list):
        raise TypeError(f"Invalid projects list in {manifest_path}")
    ids = set()
    for project in projects:
        if not isinstance(project, dict) or any(
            not isinstance(project.get(k), str) or not project[k].strip() for k in ("id", "path")
        ):
            raise ValueError("Each registry entry needs a nonempty id and path.")
        key = project["id"].strip().casefold()
        if key in ids:
            raise ValueError("Duplicate project id in projects.json")
        ids.add(key)
    return projects


def _manifest_digest(manifest, policy_sha256: str = ""):
    # Invalidate cached results immediately after a visibility change, project move, or privacy policy update.
    payload = {"manifest": manifest, "policy_sha256": policy_sha256}
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def _blocked_paths(root: Path, manifest) -> frozenset[str]:
    # Normalize lexically. Never traverse a local-only project to locate its root.
    return frozenset(os.path.normcase(os.path.abspath(root / p["path"]))
                     for p in manifest if is_local_only(p))


def _excluded(path, blocked):
    name = os.path.normcase(os.path.abspath(path))
    return ".human-ai-cockpit" in Path(name.casefold()).parts or any(
        name == base or name.startswith(base + os.sep) for base in blocked)


def index_file_path(root: Path) -> Path:
    cache = root / ".cache" / "dir_index.json"
    if cache.resolve() != cache:
        raise ValueError("Refusing a redirected index cache")
    return cache


def shard_dir_path(root: Path) -> Path:
    sdir = root / ".cache" / "dir_index"
    if sdir.resolve() != sdir:
        raise ValueError("Refusing a redirected index shard directory")
    return sdir


def shard_file_name(project_id: str) -> str:
    safe = SHARD_SAFE_RE.sub("_", project_id).strip("._") or "project"
    digest = hashlib.sha256(project_id.encode("utf-8")).hexdigest()[:8]
    return f"{safe[:48]}_{digest}.json"


def shard_file_path(root: Path, project_id: str) -> Path:
    sdir = shard_dir_path(root)
    spath = sdir / shard_file_name(project_id)
    if spath.resolve() != spath or spath.resolve().parent != sdir:
        raise ValueError(f"Refusing redirected shard path for {project_id!r}")
    return spath


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", dir=path.parent, delete=False, encoding="utf-8"
        ) as stream:
            tmp_name = stream.name
            json.dump(payload, stream, separators=(",", ":"))
        os.replace(tmp_name, path)
        tmp_name = None
    finally:
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _project_workspace_rel(root: Path, raw_path: str) -> str:
    p = Path(raw_path)
    if not p.is_absolute():
        norm = raw_path.replace("\\", "/").strip("/")
        return norm or "."
    try:
        rel = p.resolve().relative_to(root.resolve()).as_posix()
        return rel or "."
    except ValueError:
        return p.as_posix().rstrip("/")


def _join_rel(base_rel: str, file_rel: str) -> str:
    if base_rel in ("", "."):
        return file_rel
    return f"{base_rel.rstrip('/')}/{file_rel}"


def _should_skip_rel(rel_posix_lower: str) -> bool:
    return any(
        rel_posix_lower == pref or rel_posix_lower.startswith(pref + "/")
        for pref in SKIP_REL_PREFIXES
    )


def _scan_subtree(
    start_dir: str,
    base_len: int,
    blocked: frozenset[str],
    skip_dirs: frozenset[str] = SKIP_DIR_NAMES,
) -> list[str]:
    files: list[str] = []
    stack = [start_dir]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    if os.path.normcase(entry.path) in blocked:
                        continue
                    name_low = entry.name.lower()
                    if entry.is_dir(follow_symlinks=False):
                        if name_low in skip_dirs:
                            continue
                        rel_low = entry.path[base_len:].replace("\\", "/").lower()
                        if _should_skip_rel(rel_low):
                            continue
                        stack.append(entry.path)
                    elif entry.is_file(follow_symlinks=False):
                        files.append(entry.path[base_len:].replace("\\", "/"))
        except OSError:
            continue
    return files


def _scan_project_entry(
    root: Path,
    proj: dict[str, Any],
    blocked: frozenset[str],
    executor: concurrent.futures.ThreadPoolExecutor,
    skip_dirs: frozenset[str] = SKIP_DIR_NAMES,
) -> tuple[dict[str, Any], list[concurrent.futures.Future[list[str]]]]:
    pid = str(proj["id"])
    raw_path = str(proj["path"])
    base = Path(os.path.abspath(root / raw_path))
    if base.resolve() != base:
        raise ValueError(f"Register the physical project path for {pid!r}.")
    files: list[str] = []
    entry: dict[str, Any] = {
        "id": pid,
        "visibility": str(proj.get("visibility", "unclassified")).strip().lower(),
        "path": _project_workspace_rel(root, raw_path),
        "files": files,
    }
    futs: list[concurrent.futures.Future[list[str]]] = []
    if not base.is_dir():
        return entry, futs
    base_str = str(base)
    base_len = len(base_str) + 1
    try:
        with os.scandir(base_str) as it:
            for item in it:
                if os.path.normcase(item.path) in blocked:
                    continue
                name_low = item.name.lower()
                if item.is_dir(follow_symlinks=False):
                    if name_low in skip_dirs or _should_skip_rel(name_low):
                        continue
                    futs.append(executor.submit(_scan_subtree, item.path, base_len, blocked, skip_dirs))
                elif item.is_file(follow_symlinks=False):
                    files.append(item.name)
    except OSError:
        pass
    return entry, futs


def build_project_shard(
    root: Path,
    project_id: str,
    *,
    manifest: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Scan and persist ONLY a single project's shard without touching sibling projects."""
    root = root.resolve()
    skip_dirs, pol_sha = _workspace_policy(root)
    manifest = manifest if manifest is not None else load_manifest(root)
    digest = _manifest_digest(manifest, pol_sha)
    blocked = _blocked_paths(root, manifest)
    proj = next((p for p in manifest if str(p.get("id")) == project_id), None)
    if proj is None or is_local_only(proj) or _excluded(root / proj["path"], blocked):
        return None

    max_workers = min(8, max(2, (os.cpu_count() or 4)))
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
        entry, futs = _scan_project_entry(root, proj, blocked, executor, skip_dirs)
        for fut in futs:
            entry["files"].extend(fut.result())
    entry["files"].sort(key=str.lower)

    now = time.time()
    _, pol_sha_after = _workspace_policy(root)
    if _manifest_digest(load_manifest(root), pol_sha_after) != digest:
        raise ValueError("Registry or privacy policy changed during indexing. Rerun the lookup.")

    shard_payload: dict[str, Any] = {
        "version": INDEX_VERSION,
        "registry_digest": digest,
        "policy_sha256": pol_sha,
        "built_at": now,
        "id": entry["id"],
        "visibility": entry["visibility"],
        "path": entry["path"],
        "files": entry["files"],
    }
    _write_json_atomic(shard_file_path(root, entry["id"]), shard_payload)
    return entry


def build_index(root: Path) -> dict[str, Any]:
    t0 = time.perf_counter()
    root = root.resolve()
    skip_dirs, pol_sha = _workspace_policy(root)
    manifest = load_manifest(root)

    # Privacy guardrail: exclude local-only projects before any filesystem touch.
    blocked = _blocked_paths(root, manifest)
    allowed_projects = [
        p for p in manifest if not is_local_only(p) and not _excluded(root / p["path"], blocked)
    ]
    skipped_local_only = len(manifest) - len(allowed_projects)

    project_entries: list[dict[str, Any]] = []
    tasks: list[tuple[dict[str, Any], list[concurrent.futures.Future[list[str]]]]] = []

    max_workers = min(12, max(4, (os.cpu_count() or 4)))
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
        for proj in allowed_projects:
            entry, futs = _scan_project_entry(root, proj, blocked, executor, skip_dirs)
            project_entries.append(entry)
            tasks.append((entry, futs))
        for entry, futs in tasks:
            for fut in futs:
                entry["files"].extend(fut.result())

    for entry in project_entries:
        entry["files"].sort(key=str.lower)

    now = time.time()
    elapsed = round(time.perf_counter() - t0, 4)
    digest = _manifest_digest(manifest, pol_sha)
    total_files = sum(len(e["files"]) for e in project_entries)

    out_path = index_file_path(root)
    sdir = shard_dir_path(root)
    _, pol_sha_after = _workspace_policy(root)
    if _manifest_digest(load_manifest(root), pol_sha_after) != digest:
        raise ValueError("Registry or privacy policy changed during indexing. Rerun the lookup.")

    sdir.mkdir(parents=True, exist_ok=True)
    written_shards: set[str] = set()
    manifest_projects: list[dict[str, Any]] = []
    for entry in project_entries:
        sname = shard_file_name(entry["id"])
        written_shards.add(sname)
        _write_json_atomic(
            shard_file_path(root, entry["id"]),
            {
                "version": INDEX_VERSION,
                "registry_digest": digest,
                "policy_sha256": pol_sha,
                "built_at": now,
                "id": entry["id"],
                "visibility": entry["visibility"],
                "path": entry["path"],
                "files": entry["files"],
            },
        )
        manifest_projects.append({
            "id": entry["id"],
            "visibility": entry["visibility"],
            "path": entry["path"],
            "file_count": len(entry["files"]),
            "shard": sname,
            "built_at": now,
        })

    # Prune stale shards for projects removed or relabeled local-only.
    for old_shard in sdir.glob("*.json"):
        if old_shard.name not in written_shards and not old_shard.is_symlink():
            try:
                old_shard.unlink()
            except OSError:
                pass

    manifest_data: dict[str, Any] = {
        "version": INDEX_VERSION,
        "registry_digest": digest,
        "policy_sha256": pol_sha,
        "built_at": now,
        "built_at_iso": datetime.fromtimestamp(now, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "build_seconds": elapsed,
        "projects_indexed": len(project_entries),
        "skipped_local_only": skipped_local_only,
        "total_files": total_files,
        "shards_dir": "dir_index",
        "projects": manifest_projects,
    }
    _write_json_atomic(out_path, manifest_data)

    return {
        **manifest_data,
        "projects": project_entries,
    }


def load_or_build_project_index(
    root: Path,
    project_id: str,
    *,
    refresh: bool = False,
    max_age_seconds: int = CACHE_TTL_SECONDS,
) -> dict[str, Any]:
    """Load or rebuild ONLY one project's shard (zero scandir on sibling projects)."""
    root = root.resolve()
    _, pol_sha = _workspace_policy(root)
    manifest = load_manifest(root)
    digest = _manifest_digest(manifest, pol_sha)
    now = time.time()

    if not refresh:
        spath = shard_file_path(root, project_id)
        out_path = index_file_path(root)
        manifest_stale = False
        if out_path.is_file():
            try:
                if (now - out_path.stat().st_mtime) > max_age_seconds:
                    manifest_stale = True
            except OSError:
                manifest_stale = True
        if not manifest_stale and spath.is_file():
            try:
                if (now - spath.stat().st_mtime) <= max_age_seconds:
                    shard = json.loads(spath.read_text(encoding="utf-8"))
                    built_at = float(shard.get("built_at", 0.0))
                    if (
                        shard.get("version") == INDEX_VERSION
                        and shard.get("registry_digest") == digest
                        and shard.get("policy_sha256") == pol_sha
                        and shard.get("id") == project_id
                        and isinstance(shard.get("files"), list)
                        and (now - built_at) <= max_age_seconds
                    ):
                        return {"version": INDEX_VERSION, "projects": [shard]}
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                pass

    entry = build_project_shard(root, project_id, manifest=manifest)
    return {"version": INDEX_VERSION, "projects": [entry] if entry is not None else []}


def load_or_build_index(
    root: Path,
    *,
    refresh: bool = False,
    max_age_seconds: int = CACHE_TTL_SECONDS,
) -> dict[str, Any]:
    root = root.resolve()
    _, pol_sha = _workspace_policy(root)
    out_path = index_file_path(root)
    if not refresh and out_path.is_file():
        try:
            now = time.time()
            if (now - out_path.stat().st_mtime) <= max_age_seconds:
                data = json.loads(out_path.read_text(encoding="utf-8"))
                built_at = float(data.get("built_at", 0.0))
                digest = _manifest_digest(load_manifest(root), pol_sha)
                if (
                    data.get("version") == INDEX_VERSION
                    and data.get("registry_digest") == digest
                    and data.get("policy_sha256") == pol_sha
                    and isinstance(data.get("projects"), list)
                    and (now - built_at) <= max_age_seconds
                ):
                    loaded_projects: list[dict[str, Any]] = []
                    all_ok = True
                    for meta in data["projects"]:
                        pid = str(meta.get("id", ""))
                        spath = shard_file_path(root, pid)
                        if not spath.is_file():
                            all_ok = False
                            break
                        shard = json.loads(spath.read_text(encoding="utf-8"))
                        if (
                            shard.get("version") != INDEX_VERSION
                            or shard.get("registry_digest") != digest
                            or shard.get("policy_sha256") != pol_sha
                            or not isinstance(shard.get("files"), list)
                        ):
                            all_ok = False
                            break
                        loaded_projects.append(shard)
                    if all_ok:
                        return {**data, "projects": loaded_projects}
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            pass
    return build_index(root)


def find_matches(
    index_data: dict[str, Any],
    query: str,
    *,
    project_id: str | None = None,
    limit: int = DEFAULT_FIND_LIMIT,
) -> list[tuple[str, str, str]]:
    tokens = [tok for tok in query.strip().lower().split() if tok]
    if not tokens:
        return []
    q_low = query.strip().lower()

    scored: list[tuple[tuple[int, int, str, str], tuple[str, str, str]]] = []
    for proj in index_data.get("projects", []):
        if is_local_only(proj):
            continue
        pid = str(proj["id"])
        if project_id and pid != project_id:
            continue
        vis = str(proj["visibility"])
        base_rel = str(proj["path"])
        for file_rel in proj.get("files", []):
            ws_rel = _join_rel(base_rel, file_rel)
            haystack = f"{pid}/{ws_rel}".lower()
            if not all(tok in haystack for tok in tokens):
                continue
            basename = file_rel.rsplit("/", 1)[-1].lower()
            stem = basename.rsplit(".", 1)[0]
            if q_low == basename or q_low == stem:
                prio = 0
            elif all(tok in basename for tok in tokens):
                prio = 1
            elif q_low in ws_rel.lower():
                prio = 2
            else:
                prio = 3
            scored.append(((prio, len(ws_rel), pid, ws_rel), (vis, pid, ws_rel)))

    scored.sort(key=lambda item: item[0])
    results = [item[1] for item in scored]
    if limit > 0:
        return results[:limit]
    return results


def _build_tree_node(files: list[str]) -> dict[str, Any]:
    root_node: dict[str, Any] = {"dirs": {}, "files": [], "count": len(files)}
    for rel in files:
        parts = rel.split("/")
        node = root_node
        for d in parts[:-1]:
            dirs = node["dirs"]
            if d not in dirs:
                dirs[d] = {"dirs": {}, "files": [], "count": 0}
            node = dirs[d]
            node["count"] += 1
        node["files"].append(parts[-1])
    return root_node


def _render_tree_lines(node: dict[str, Any], max_depth: int, depth: int = 1, prefix: str = "") -> list[str]:
    lines: list[str] = []
    dir_items = sorted(node["dirs"].items(), key=lambda kv: kv[0].lower())
    file_items = sorted(node["files"], key=str.lower)

    entries: list[tuple[str, str, Any]] = [
        ("dir", name, child) for name, child in dir_items
    ] + [
        ("file", name, None) for name in file_items
    ]

    truncated = 0
    if len(entries) > MAX_TREE_CHILDREN:
        truncated = len(entries) - MAX_TREE_CHILDREN
        entries = entries[:MAX_TREE_CHILDREN]

    for idx, (kind, name, child) in enumerate(entries):
        is_last = idx == len(entries) - 1 and truncated == 0
        branch = "`-- " if is_last else "|-- "
        next_prefix = prefix + ("    " if is_last else "|   ")
        if kind == "dir":
            lines.append(f"{prefix}{branch}{name}/ ({child['count']} files)")
            if depth < max_depth:
                lines.extend(_render_tree_lines(child, max_depth, depth + 1, next_prefix))
        else:
            lines.append(f"{prefix}{branch}{name}")

    if truncated:
        lines.append(f"{prefix}`-- ... ({truncated} more entries)")
    return lines


def format_project_tree(
    index_data: dict[str, Any],
    project_id: str,
    *,
    depth: int = DEFAULT_TREE_DEPTH,
    manifest: list[dict[str, Any]] | None = None,
) -> tuple[int, list[str]]:
    if depth < 1:
        return 1, ["Error: --depth must be >= 1."]

    if manifest is not None:
        for p in manifest:
            if str(p.get("id")) == project_id and is_local_only(p):
                return 1, [f"Error: project '{project_id}' is local-only or unclassified and is excluded."]

    target = None
    for proj in index_data.get("projects", []):
        if str(proj.get("id")) == project_id and not is_local_only(proj):
            target = proj
            break

    if target is None:
        return 1, [f"Error: project '{project_id}' not found in index."]

    files = target.get("files", [])
    header = f"{target['id']} ({target['visibility']}) - {target['path']} ({len(files)} files)"
    tree = _build_tree_node(files)
    return 0, [header, *_render_tree_lines(tree, max_depth=depth)]


def cmd_build(root: Path) -> int:
    data = build_index(root)
    out = index_file_path(root)
    print(
        f"Indexed {data['projects_indexed']} projects "
        f"({data['skipped_local_only']} local-only skipped), "
        f"{data['total_files']} files in {data['build_seconds']:.3f}s -> {out}"
    )
    return 0


def cmd_find(
    root: Path,
    query: str,
    *,
    project_id: str | None = None,
    limit: int = DEFAULT_FIND_LIMIT,
    refresh: bool = False,
) -> int:
    if project_id:
        for p in load_manifest(root):
            if str(p.get("id")) == project_id and is_local_only(p):
                print(
                    f"Error: project '{project_id}' is local-only or unclassified and is excluded.",
                    file=sys.stderr,
                )
                return 1
        data = load_or_build_project_index(root, project_id, refresh=refresh)
    else:
        data = load_or_build_index(root, refresh=refresh)
    matches = find_matches(data, query, project_id=project_id, limit=limit)
    for vis, pid, rel in matches:
        print(f"{vis}  {pid}  {rel}")
    return 0


def cmd_tree(
    root: Path,
    project_id: str,
    *,
    depth: int = DEFAULT_TREE_DEPTH,
    refresh: bool = False,
) -> int:
    manifest = load_manifest(root)
    for p in manifest:
        if str(p.get("id")) == project_id and is_local_only(p):
            print(
                f"Error: project '{project_id}' is local-only or unclassified and is excluded.",
                file=sys.stderr,
            )
            return 1

    data = load_or_build_project_index(root, project_id, refresh=refresh)
    rc, lines = format_project_tree(data, project_id, depth=depth, manifest=manifest)
    stream = sys.stderr if rc != 0 else sys.stdout
    for line in lines:
        print(line, file=stream)
    return rc


def build_parser() -> argparse.ArgumentParser:
    root_parent = argparse.ArgumentParser(add_help=False)
    root_parent.add_argument(
        "--root",
        type=Path,
        default=argparse.SUPPRESS,
        help="Override workspace root (defaults to parent of tools/).",
    )

    ap = argparse.ArgumentParser(
        description="Fast, privacy-safe directory access scaler across workspace projects."
    )
    ap.add_argument(
        "--root",
        type=Path,
        default=os.environ.get("HZM_ROOT") or None,
        help="Use an explicit private workspace or HZM_ROOT.",
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("build", parents=[root_parent], help="Scan non-local-only projects and write index cache.")
    sub.add_parser("projects", parents=[root_parent],
                   help="List accessible project IDs and relative paths without crawling the workspace.")

    p_find = sub.add_parser("find", parents=[root_parent], help="Search indexed file paths.")
    p_find.add_argument("query", help="Case-insensitive substring or space-separated tokens.")
    p_find.add_argument("--project", default=None, help="Filter results to a single project id.")
    p_find.add_argument("--limit", type=int, default=DEFAULT_FIND_LIMIT, help="Max results (0 for unlimited).")
    p_find.add_argument("--refresh", action="store_true", help="Force index rebuild before searching.")

    p_tree = sub.add_parser("tree", parents=[root_parent], help="Show compact tree for a single project.")
    p_tree.add_argument("project_id", help="Project id from projects.json.")
    p_tree.add_argument("--depth", type=int, default=DEFAULT_TREE_DEPTH, help="Max directory depth (default: 2).")
    p_tree.add_argument("--refresh", action="store_true", help="Force index rebuild before rendering tree.")

    return ap


def _main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    if not args.root:
        raise ValueError("Choose a trusted private workspace with --root or HZM_ROOT.")
    root = Path(args.root).expanduser().resolve()

    if args.cmd == "projects":
        manifest = load_manifest(root)
        blocked = _blocked_paths(root, manifest)
        for project in manifest:
            if is_local_only(project) or _excluded(root / project["path"], blocked):
                continue
            print(project["id"], project.get("visibility", "unclassified"),
                  _project_workspace_rel(root, project["path"]), sep="  ")
        return 0
    if args.cmd == "build":
        return cmd_build(root)
    if args.cmd == "find":
        return cmd_find(
            root,
            args.query,
            project_id=args.project,
            limit=args.limit,
            refresh=args.refresh,
        )
    if args.cmd == "tree":
        return cmd_tree(
            root,
            args.project_id,
            depth=args.depth,
            refresh=args.refresh,
        )
    return 1


def main(argv: list[str] | None = None) -> int:
    try:
        return _main(argv)
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        print(f"Lookup failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
