"""Mirror a project's two explicit guide files and verify them before use.

Sync and refresh operate on an operator-selected private Git checkout. They never
contact its remote. Git clients can use read on a checkout without a cockpit.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata
from itertools import pairwise
from pathlib import Path, PureWindowsPath

from handoff import input_file, unique_keys
from hzm_paths import (
    GLOBAL_REPO_ID,
    REPO_ID_RE,
    WINDOWS_RESERVED_RE,
    InputRefusedError,
    atomic_write_json,
    check_safe_text,
    file_lock,
    local_runtime_dir,
    redact_clip,
    use_utf8_output,
)
from where import is_local_only, load_manifest

ROLES = ("description", "usage")
HIDDEN_CONSOLE = getattr(subprocess, "CREATE_NO_WINDOW", 0)
MANIFEST = "harmonizer.project_guide.v1"
BINDING = "harmonizer.project_guide.binding.v1"
MAX_DOC_BYTES = 128 * 1024
MAX_METADATA_BYTES = 16 * 1024
PRIVATE_PARTS = {".git", ".hzm", ".human-ai-cockpit", "local_private", "audit_lane", "clients", "secrets"}


def _project_id(value: str) -> str:
    if (not REPO_ID_RE.fullmatch(value) or WINDOWS_RESERVED_RE.fullmatch(value)
            or ".." in value or value.endswith(".")):
        raise InputRefusedError("Select a canonical project ID.")
    return value


def _guard(path: Path) -> Path:
    """Check the lexical path, including missing leaves, before any resolution."""
    if PureWindowsPath(path).drive.startswith("\\\\"):
        raise InputRefusedError("Select a local path outside network and device namespaces.")
    path = path.absolute()
    if ".." in path.parts:
        raise InputRefusedError("Parent traversal is not a guide path.")
    for part in (*reversed(path.parents), path):
        try:
            info = part.lstat()
        except FileNotFoundError:
            break
        if (stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise InputRefusedError("A project-guide path is redirected.")
    resolved = path.resolve(strict=False)
    # Win32 can retain its extended drive prefix if a lock marker disappears
    # during realpath's final existence check. Ignore only that OS-added prefix.
    # WindowsPath compares case-insensitively but still distinguishes 8.3 aliases.
    if os.name == "nt" and resolved.drive.casefold() == "\\\\?\\" + path.drive.casefold():
        resolved = Path(str(resolved)[4:])
    if resolved != path:
        raise InputRefusedError("A project-guide path has an alternate spelling or redirect.")
    return path


def _private_parts(path: Path) -> bool:
    parts = [part.casefold() for part in path.parts]
    return (any(part in PRIVATE_PARTS or part.startswith(".env") for part in parts)
            or any(a == "data" and b in {"raw", "private"} for a, b in pairwise(parts)))


def _source_name(value: str) -> str:
    if not isinstance(value, str):
        raise TypeError("Select a relative guide filename.")
    value = value.replace("\\", "/")
    win = PureWindowsPath(value)
    if (win.drive or win.root or _private_parts(Path(value))
            or win.suffix.lower() not in {".md", ".markdown", ".txt"}):
        raise InputRefusedError("Select a relative Markdown or text guide outside private runtime data.")
    for part in value.split("/"):
        if (not part or part in {".", ".."} or part.endswith((" ", ".")) or not part.isprintable()
                or WINDOWS_RESERVED_RE.fullmatch(part) or re.search(r'[<>:"|?*]|~[0-9]', part)
                or unicodedata.normalize("NFKC", part) != part):
            raise InputRefusedError("A guide filename contains an ambiguous path component.")
    return value


def _bytes(path: Path, limit: int) -> bytes:
    try:
        with input_file(_guard(path)) as handle:
            data = handle.read(limit + 1)
    except ValueError as exc:
        raise ValueError(f"Unsafe, empty or changing guide file: {path.name}") from exc
    if len(data) > limit:
        raise ValueError(f"Guide file exceeds the {limit}-byte limit: {path.name}")
    return data


def _json(path: Path) -> dict:
    data = json.loads(_bytes(path, MAX_METADATA_BYTES).decode("utf-8"), object_pairs_hook=unique_keys)
    if not isinstance(data, dict):
        raise TypeError(f"Invalid guide metadata: {path.name}")
    return data


def _document(path: Path) -> bytes:
    data = _bytes(path, MAX_DOC_BYTES)
    text = data.decode("utf-8-sig")
    if not text.strip() or any(ord(ch) < 32 and ch not in "\t\r\n" for ch in text):
        raise ValueError(f"Expected a nonempty UTF-8 text document: {path.name}")
    check_safe_text([text], allow_local_paths=True)
    return data


def _hashes(docs: dict[str, bytes]) -> dict[str, str]:
    return {role: hashlib.sha256(doc).hexdigest() for role, doc in docs.items()}


def _manifest(project: str, digests: dict) -> dict:
    return {"schema": MANIFEST, "project_id": project, "sha256": digests}


def _manifest_hashes(folder: Path, project: str) -> dict:
    data = _json(folder / "manifest.json")
    digests = data.get("sha256")
    if (not isinstance(digests, dict) or set(digests) != set(ROLES)
            or data != _manifest(project, digests)
            or any(not isinstance(v, str) or not re.fullmatch("[0-9a-f]{64}", v)
                   for v in digests.values())):
        raise InputRefusedError("Invalid or mismatched project-guide manifest.")
    return digests


def _mirror_docs(mirror: Path, project: str) -> dict[str, bytes]:
    folder = _guard(mirror / "projects" / _project_id(project))
    digests = _manifest_hashes(folder, project)
    docs = {role: _document(folder / f"{role}.md") for role in ROLES}
    if digests != _hashes(docs):
        raise InputRefusedError("The mirrored documents differ from their project manifest.")
    return docs


def _view(project: str, docs: dict[str, bytes]) -> dict:
    sections = [f"# Project guide for {project}"]
    for role in ROLES:
        sections.extend([f"## {role.capitalize()}", docs[role].decode("utf-8-sig")])
    return {"project_id": project, "sha256": _hashes(docs), "text": "\n\n".join(sections)}


def read_mirror(mirror: Path, project: str) -> dict:
    """Read one verified snapshot using only the portable mirror files."""
    return _view(project, _mirror_docs(mirror, project))


def _binding_path(root: Path, project: str) -> Path:
    return _guard(local_runtime_dir(_guard(root)) / "project_guides" / f"{_project_id(project)}.json")


def _binding(path: Path, project: str) -> dict:
    data = _json(path)
    if (set(data) != {"schema", "project_id", "project_path", "mirror", "sources"}
            or data["schema"] != BINDING or data["project_id"] != project
            or not isinstance(data["sources"], dict) or set(data["sources"]) != set(ROLES)
            or any(not isinstance(name, str) for name in data["sources"].values())
            or any(not isinstance(data[k], str) or not Path(data[k]).is_absolute()
                   for k in ("project_path", "mirror"))):
        raise InputRefusedError("Invalid machine-local project-guide registration.")
    return data


def _locations(root: Path, project: str, mirror: Path, sources: dict,
               projects: dict | None = None) -> tuple[Path, dict]:
    """``projects`` is the caller's validated registry snapshot (hzm_paths.ProjectIndex); with it the
    registry is not read again and local-only restrictions come from the canonical path table."""
    _guard(root / "projects.json")
    if projects is not None:
        import hzm_paths

        idx = hzm_paths.ensure_index(projects)
        row = idx.get(project)
        if row is None or idx.effective_visibility(Path(row["path"])) == "local_only":
            raise InputRefusedError("Select a registered project eligible for a private Git mirror.")
        registry = [{"id": pid, "path": r.get("registry_path", r["path"]), "visibility": r["visibility"]}
                    for pid, r in idx.items()]
        registry += [{"id": "", "path": str(p), "visibility": "local_only"}
                     for p, v in idx.path_visibility.items() if v == "local_only"]
        matches = [r for r in registry if r["id"] == project]
    else:
        registry = load_manifest(root)
        matches = [row for row in registry if row["id"] == project]
        if len(matches) != 1 or is_local_only(matches[0]):
            raise InputRefusedError("Select a registered project eligible for a private Git mirror.")
    root = root.absolute()
    source_dir = root / matches[0]["path"]
    output = mirror / "projects" / project
    if (_private_parts(source_dir) or _private_parts(mirror) or mirror.is_relative_to(source_dir)
            or source_dir.is_relative_to(mirror) or root.is_relative_to(mirror)):
        raise InputRefusedError("Select separate source and private mirror directories.")
    docs = {role: source_dir / _source_name(sources[role]) for role in ROLES}
    if docs["description"] == docs["usage"]:
        raise InputRefusedError("Select two distinct guide files.")
    for row in registry:
        # Check lexical boundaries without opening or walking any other project.
        location = Path(os.path.abspath(root / row["path"]))
        if is_local_only(row) and any(path.is_relative_to(location) for path in docs.values()):
            raise InputRefusedError("A selected document belongs to a local-only project.")
        if (location != source_dir and location.is_relative_to(source_dir)
                and any(path.is_relative_to(location) for path in docs.values())):
            raise InputRefusedError("A selected document belongs to another registered project.")
        visibility = str(row.get("visibility", "")).strip().lower()
        if output.is_relative_to(location) and visibility not in {"private", "commercial"}:
            raise InputRefusedError("Mirror output is inside a public or local-only project.")
    if not _guard(mirror).is_dir() or not _guard(source_dir).is_dir():
        raise InputRefusedError("The guide source project and its private mirror must exist.")
    return source_dir, docs


def _source_docs(paths: dict[str, Path]) -> dict[str, bytes]:
    return {role: _document(path) for role, path in paths.items()}


def load_project_guide(root: Path, project_id: str, projects: dict | None = None) -> dict | None:
    """Return verified context, None for an unbound project, or fail on stale state."""
    if project_id == GLOBAL_REPO_ID:
        return None
    binding = _binding_path(root, project_id)
    if not binding.exists():
        return None
    data = _binding(binding, project_id)
    mirror = Path(data["mirror"])
    source_dir, paths = _locations(root, project_id, mirror, data["sources"], projects)
    if source_dir != Path(data["project_path"]):
        raise InputRefusedError("Project location changed. Register the guides again.")
    docs = _source_docs(paths)
    if docs != _mirror_docs(mirror, project_id):
        raise InputRefusedError("Local project guides changed. Refresh the mirror before invoking.")
    return _view(project_id, docs)


def _git_dir(mirror: Path) -> Path:
    _guard(mirror / ".git")
    if not (mirror / ".git").exists():
        raise InputRefusedError("Select the root of an existing private Git checkout.")
    env = {key: val for key, val in os.environ.items() if not key.startswith("GIT_")}
    result = subprocess.run(["git", "-C", str(mirror), "rev-parse", "--show-toplevel",
                             "--absolute-git-dir"], capture_output=True, env=env, check=False,
                            creationflags=HIDDEN_CONSOLE)
    lines = os.fsdecode(result.stdout).splitlines()
    if result.returncode or len(lines) != 2 or _guard(Path(lines[0])) != mirror:
        raise InputRefusedError("Select the root of an existing private Git checkout.")
    return _guard(Path(lines[1]))


def _write_bytes(path: Path, data: bytes) -> None:
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def _publish(mirror: Path, project: str, docs: dict[str, bytes]) -> None:
    folder = _guard(mirror / "projects" / project)
    folder.mkdir(parents=True, exist_ok=True)
    manifest = _guard(folder / "manifest.json")
    targets = {role: _guard(folder / f"{role}.md") for role in ROLES}
    digests = _hashes(docs)
    if manifest.exists():
        previous = _manifest_hashes(folder, project)
    else:
        if any(path.exists() for path in targets.values()):
            raise InputRefusedError("Refusing to overwrite an existing unregistered guide file.")
        # Claim only the three fixed names. An interrupted first sync can now be
        # resumed; readers require both complete documents and their exact digests.
        atomic_write_json(manifest, _manifest(project, digests))
        previous = digests
    changed = {}
    for role, path in targets.items():
        existing = _bytes(path, MAX_DOC_BYTES) if path.exists() else None
        if existing != docs[role]:
            changed[role] = path
    for role, path in changed.items():
        _write_bytes(path, docs[role])
    if previous != digests:
        atomic_write_json(manifest, _manifest(project, digests))
    if _mirror_docs(mirror, project) != docs:
        raise InputRefusedError("Guide publication changed during verification.")


def sync(root: Path, project: str, description: str, usage: str, mirror: Path) -> dict:
    """Bind or rebind two explicit local files and update their private checkout."""
    binding = _binding_path(root, project)
    with file_lock(_guard(binding.with_suffix(".lock"))):
        if binding.exists():
            _binding(binding, project)  # Protect an unrelated file occupying this name.
        return _sync(root, project, description, usage, mirror, binding)


def _sync(root: Path, project: str, description: str, usage: str, mirror: Path, binding: Path,
          *, expected_source: str | None = None) -> dict:
    sources = {"description": _source_name(description), "usage": _source_name(usage)}
    mirror = _guard(mirror)
    source_dir, paths = _locations(root, project, mirror, sources)
    if expected_source is not None and source_dir != Path(expected_source):
        raise InputRefusedError("Project location changed. Register the guides again.")
    docs = _source_docs(paths)
    lock = _guard(_git_dir(mirror) / "hzm-project-guides" / f"{project}.lock")
    with file_lock(lock):
        _publish(mirror, project, docs)
        data = {"schema": BINDING, "project_id": project, "project_path": str(source_dir),
                "mirror": str(mirror), "sources": sources}
        atomic_write_json(binding, data)
    return {"project_id": project, "sha256": _hashes(docs)}


def refresh(root: Path, project: str) -> dict:
    binding = _binding_path(root, project)
    with file_lock(_guard(binding.with_suffix(".lock"))):
        data = _binding(binding, project)
        return _sync(root, project, **data["sources"], mirror=Path(data["mirror"]), binding=binding,
                     expected_source=data["project_path"])


def _git(mirror, *args, data=None, index=None):
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env["GIT_TERMINAL_PROMPT"] = "0"
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    result = subprocess.run(["git", "-C", str(mirror), *args], check=False, input=data or b"",
                            capture_output=True, env=env, timeout=60, creationflags=HIDDEN_CONSOLE)
    if result.returncode:
        raise ValueError(f"Guide publication failed during git {args[0]}: "
                         + redact_clip(result.stderr.decode("utf-8", "replace").strip(), 500, keep="head"))
    return result.stdout.decode("utf-8").strip()


def _snapshot_commit(mirror, project, base, docs):
    """Build from the remote tree in a separate index. Local commits and staging stay out."""
    folder = f"projects/{project}"
    manifest = _manifest(project, _hashes(docs))
    entries = {f"{role}.md": docs[role] for role in ROLES}
    entries["manifest.json"] = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode()
    with tempfile.TemporaryDirectory() as temporary:
        index = Path(temporary) / "index"
        _git(mirror, "read-tree", base, index=index)
        for name, contents in entries.items():
            oid = _git(mirror, "hash-object", "-w", "--stdin", data=contents)
            _git(mirror, "update-index", "--add", "--cacheinfo", "100644", oid,
                 f"{folder}/{name}", index=index)
        tree = _git(mirror, "write-tree", index=index)
    if tree == _git(mirror, "rev-parse", base + "^{tree}"):
        return base
    changed = set(_git(mirror, "diff-tree", "--no-commit-id", "-r", "--name-only",
                       base, tree).splitlines())
    if not changed <= {f"{folder}/{name}" for name in entries}:
        raise InputRefusedError("Unexpected paths in the proposed guide snapshot.")
    return _git(mirror, "commit-tree", tree, "-p", base, "-m", f"Refresh {project} guides")


def publish(root: Path, project: str, github: str, *, if_changed: bool = False) -> dict:
    """Publish one registered pair to an explicitly named private GitHub repository."""
    if not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", github):
        raise InputRefusedError("Name the private GitHub repository as OWNER/REPO.")
    binding = _binding_path(root, project)
    with file_lock(_guard(binding.with_suffix(".lock"))):
        data = _binding(binding, project)
        mirror = _guard(Path(data["mirror"]))
        source, paths = _locations(root, project, mirror, data["sources"])
        if source != Path(data["project_path"]):
            raise InputRefusedError("Project location changed. Register the guides again.")
        lock = _guard(_git_dir(mirror) / "hzm-project-guides" / "publisher.lock")
        with file_lock(lock):
            docs = _source_docs(paths)
            digests = _hashes(docs)
            receipt = _guard(binding.with_suffix(".publication.json"))
            if if_changed and receipt.is_file():
                prior = _json(receipt)
                if (prior.get("github") == github and prior.get("sha256") == digests
                        and 0 <= time.time() - prior.get("checked_at", 0) < 3600
                        and _mirror_docs(mirror, project) == docs):
                    return {**prior, "changed": False, "cached": True}
            url = f"https://github.com/{github}.git"
            for flags in ([], ["--push"]):
                actual = _git(mirror, "remote", "get-url", *flags, "--all", "origin")
                if actual.removesuffix(".git").casefold() != url[:-4].casefold():
                    raise InputRefusedError("Mirror origin differs from the named GitHub destination.")
            check = subprocess.run(["gh", "api", "--hostname", "github.com", f"repos/{github}"],
                                   check=False, capture_output=True, timeout=45, stdin=subprocess.DEVNULL,
                                   creationflags=HIDDEN_CONSOLE)
            if check.returncode:
                raise InputRefusedError("Cannot verify GitHub repository visibility.")
            repo = json.loads(check.stdout)
            if repo["private"] is not True or repo["full_name"].casefold() != github.casefold():
                raise InputRefusedError("Only the named private GitHub repository can receive these guides.")
            branch = repo["default_branch"]
            ref = f"refs/heads/{branch}"
            tracking = f"{ref}:refs/remotes/origin/{branch}"
            _git(mirror, "check-ref-format", ref)
            _git(mirror, "fetch", "--no-tags", url, tracking)
            base = _git(mirror, "rev-parse", "FETCH_HEAD")
            revision = _snapshot_commit(mirror, project, base, docs)
            if revision != base:
                _git(mirror, "push", "--no-follow-tags", "--recurse-submodules=no",
                     url, f"{revision}:{ref}")
                _git(mirror, "fetch", "--no-tags", url, tracking)
            remote = _git(mirror, "ls-remote", "--exit-code", url, ref).split()
            if not remote or remote[0] != revision:
                raise InputRefusedError("Remote head changed during verification. Retry the sync.")
            # Update clean, fast-forwardable worktrees. Never absorb the operator's edits.
            if (_git(mirror, "rev-parse", "--abbrev-ref", "HEAD") == branch
                    and not _git(mirror, "status", "--porcelain")
                    and _git(mirror, "merge-base", "HEAD", revision) == _git(mirror, "rev-parse", "HEAD")):
                _git(mirror, "merge", "--ff-only", revision)
            with file_lock(_guard(_git_dir(mirror) / "hzm-project-guides" / f"{project}.lock")):
                _publish(mirror, project, docs)
            result = {"project_id": project, "github": github, "revision": revision,
                      "changed": revision != base, "sha256": digests, "checked_at": int(time.time())}
            atomic_write_json(receipt, result)
            return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("sync", "refresh", "read", "publish"):
        p = sub.add_parser(command)
        p.add_argument("--project", required=True, help="Exact registered project ID")
        if command != "read":
            p.add_argument("--root", required=True, type=Path, help="Cockpit containing projects.json")
        if command in ("sync", "read"):
            p.add_argument("--mirror", required=True, type=Path, help="Private mirror checkout")
        if command == "publish":
            p.add_argument("--github", required=True, help="Exact private GitHub OWNER/REPO")
            p.add_argument("--if-changed", action="store_true",
                           help="Skip network when verified hashes match; recheck GitHub hourly")
        if command == "sync":
            p.add_argument("--description", required=True, help="Project-relative UTF-8 document")
            p.add_argument("--usage", required=True, help="Project-relative UTF-8 document")
        p.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.command == "read":
            result = read_mirror(args.mirror, args.project)
        elif args.command == "sync":
            result = sync(args.root, args.project, args.description, args.usage, args.mirror)
        elif args.command == "publish":
            result = publish(args.root, args.project, args.github, if_changed=args.if_changed)
        else:
            result = refresh(args.root, args.project)
    except (OSError, ValueError, TypeError, RecursionError, subprocess.TimeoutExpired) as exc:
        print(f"Project guide unavailable: {exc}", file=sys.stderr)
        return 2
    print(result["text"] if args.command == "read" and not args.json else json.dumps(result))
    return 0


if __name__ == "__main__":
    use_utf8_output()
    sys.exit(main())
