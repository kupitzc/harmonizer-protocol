#!/usr/bin/env python3
"""Self-contained, SHA-256-verified audit bundle packer and verifier (handoff_bundle.py).

Eliminates manual ZIP / git format-patch friction when handing off unpushed local commits
to cloud or non-filesystem AI seats. Fails closed on local-only/unclassified boundaries,
forbidden paths, symlinks, zip-slip paths, and tampered members.

Commands:
  python -B tools/handoff_bundle.py pack --repo harmonizer-protocol --since origin/main --out audit.zip
  python -B tools/handoff_bundle.py verify audit.zip --json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import zipfile
from collections.abc import Sequence
from pathlib import Path, PurePosixPath
from typing import Any

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from hzm_paths import discover_root, resolve_repo, utc_now_str

SCHEMA_VERSION = "harmonizer.handoff_bundle.v1"
DETERMINISTIC_ZIP_DATE = (2026, 1, 1, 0, 0, 0)
EMPTY_TREE_SHA = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"

FORBIDDEN_SEGMENTS = frozenset(
    {
        ".git",
        ".hzm",
        ".human-ai-cockpit",
        "local_private",
        "audit_lane",
        ".env",
        "__pycache__",
    }
)
ALLOWED_ENV_NAMES = frozenset({".env.example", ".env.sample", ".env.template"})
FORBIDDEN_SUFFIXES = frozenset({".key", ".pem", ".p12", ".pfx"})
FORBIDDEN_VISIBILITIES = frozenset({"local-only", "local_only", "unclassified"})


def _is_forbidden(rel_path: Path) -> bool:
    """Return True if a repo-relative path touches any forbidden segment or secret file."""
    if rel_path.is_absolute() or ".." in rel_path.parts:
        return True
    for part in rel_path.parts:
        low = part.lower()
        if part in FORBIDDEN_SEGMENTS or low in FORBIDDEN_SEGMENTS:
            return True
        if low.startswith(".env.") and low not in ALLOWED_ENV_NAMES:
            return True
    return rel_path.suffix.lower() in FORBIDDEN_SUFFIXES


def _reject_symlink_path(base: Path, rel_path: Path) -> Path:
    """Verify neither base nor any component of rel_path is a symlink or escapes base."""
    if base.is_symlink():
        raise ValueError(f"Refusing symlink repository root: {base}")
    if rel_path.is_absolute() or ".." in rel_path.parts:
        raise ValueError(f"Path must stay inside repository: {rel_path}")
    cur = base
    for part in rel_path.parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"Symlink not allowed in audit bundle: {rel_path.as_posix()}")
    resolved_base = base.resolve()
    resolved_target = cur.resolve()
    if not resolved_target.is_relative_to(resolved_base):
        raise ValueError(f"Path escapes repository boundary: {rel_path.as_posix()}")
    return resolved_target


def _run_git(args: Sequence[str], cwd: Path) -> str:
    """Run git safely and return decoded stdout."""
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip()
        raise ValueError(f"git {' '.join(args)} failed: {err}")
    return proc.stdout


def _resolve_since_ref(repo_dir: Path, head_ref: str, since_ref: str | None) -> tuple[str | None, bool]:
    """Return (resolved_since_sha, is_root_mode) for the requested commit window."""
    if since_ref is not None:
        sha = _run_git(["rev-parse", "--verify", f"{since_ref}^{{commit}}"], repo_dir).strip()
        return sha, False
    for candidate in ("@{u}", "origin/main", "origin/master", f"{head_ref}~1"):
        try:
            sha = _run_git(["rev-parse", "--verify", f"{candidate}^{{commit}}"], repo_dir).strip()
            return sha, False
        except ValueError:
            continue
    return None, True


def _write_zip_member(zf: zipfile.ZipFile, arcname: str, data: bytes) -> None:
    zi = zipfile.ZipInfo(arcname)
    zi.date_time = DETERMINISTIC_ZIP_DATE
    zi.compress_type = zipfile.ZIP_DEFLATED
    zi.external_attr = 0o644 << 16
    zf.writestr(zi, data)


def build_bundle(
    repo_dir: Path,
    *,
    repo_id: str,
    since_ref: str | None,
    head_ref: str = "HEAD",
    extra_files: Sequence[str] | None = None,
    out_zip: Path,
    note: str = "",
) -> dict[str, Any]:
    """Create a deterministic, SHA-256-verified audit bundle ZIP atomically."""
    if repo_dir.is_symlink():
        raise ValueError(f"Refusing symlink repository directory: {repo_dir}")
    if not (repo_dir / ".git").exists():
        raise ValueError(f"{repo_dir} is not a git repository")
    if out_zip.is_symlink():
        raise ValueError(f"Refusing symlink output path: {out_zip}")

    head_sha = _run_git(["rev-parse", "--verify", f"{head_ref}^{{commit}}"], repo_dir).strip()
    branch = _run_git(["rev-parse", "--abbrev-ref", head_ref], repo_dir).strip()
    resolved_since, root_mode = _resolve_since_ref(repo_dir, head_ref, since_ref)

    if root_mode:
        log_out = _run_git(["log", "--oneline", head_sha], repo_dir)
        changed_out = _run_git(["diff", "--name-only", EMPTY_TREE_SHA, head_sha], repo_dir)
    else:
        rev_range = f"{resolved_since}..{head_sha}"
        log_out = _run_git(["log", "--oneline", rev_range], repo_dir)
        changed_out = _run_git(["diff", "--name-only", rev_range], repo_dir)

    commits = [line.strip() for line in log_out.splitlines() if line.strip()]
    changed_files = [line.strip() for line in changed_out.splitlines() if line.strip()]

    # Collect file snapshots deduplicated by normalized POSIX relative path.
    snapshots: dict[str, bytes] = {}
    skipped_forbidden: list[str] = []

    for rel_str in changed_files:
        rel_path = Path(rel_str)
        if _is_forbidden(rel_path):
            skipped_forbidden.append(rel_path.as_posix())
            continue
        raw_path = repo_dir / rel_path
        if raw_path.is_symlink():
            raise ValueError(f"Symlink not allowed in audit bundle: {rel_path.as_posix()}")
        if not raw_path.exists():
            # File deleted in commit range; recorded in PATCH.mbox / DIFFSTAT.txt.
            continue
        target = _reject_symlink_path(repo_dir, rel_path)
        if target.is_file():
            snapshots[rel_path.as_posix()] = target.read_bytes()

    pathspec = ["--", ".", *(f":(exclude){rel}" for rel in sorted(set(skipped_forbidden)))] if skipped_forbidden else []
    if root_mode:
        patch_text = _run_git(["format-patch", "--root", "--stdout", head_sha, *pathspec], repo_dir)
        diffstat_text = _run_git(["diff", "--stat", EMPTY_TREE_SHA, head_sha, *pathspec], repo_dir)
    else:
        patch_text = _run_git(["format-patch", "--stdout", f"{resolved_since}..{head_sha}", *pathspec], repo_dir)
        diffstat_text = _run_git(["diff", "--stat", f"{resolved_since}..{head_sha}", *pathspec], repo_dir)

    for ef in extra_files or ():
        rel_path = Path(ef)
        if _is_forbidden(rel_path):
            raise ValueError(f"Extra file contains forbidden path segment: {ef}")
        target = _reject_symlink_path(repo_dir, rel_path)
        if not target.is_file():
            raise ValueError(f"Extra file not found: {ef}")
        snapshots[rel_path.as_posix()] = target.read_bytes()

    sorted_rel_files = sorted(snapshots)
    manifest: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "repo_id": repo_id,
        "head_sha": head_sha,
        "branch": branch,
        "since_ref": resolved_since,
        "commits": commits,
        "files": sorted_rel_files,
        "skipped_forbidden": sorted(set(skipped_forbidden)),
        "note": note,
        "utc": utc_now_str(),
    }

    members: dict[str, bytes] = {
        "MANIFEST.json": (json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode("utf-8"),
        "PATCH.mbox": patch_text.encode("utf-8"),
        "DIFFSTAT.txt": diffstat_text.encode("utf-8"),
    }
    for rel_posix in sorted_rel_files:
        members[f"files/{rel_posix}"] = snapshots[rel_posix]

    sha_lines = [
        f"{hashlib.sha256(members[name]).hexdigest()}  {name}\n"
        for name in sorted(members)
    ]
    members["SHA256SUMS"] = "".join(sha_lines).encode("utf-8")

    out_zip.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            prefix=".hzm-bundle-",
            suffix=".tmp",
            dir=str(out_zip.parent),
            delete=False,
        ) as tf:
            tmp_path = Path(tf.name)
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for name in sorted(members):
                _write_zip_member(zf, name, members[name])
        os.replace(tmp_path, out_zip)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)

    bundle_sha = hashlib.sha256(out_zip.read_bytes()).hexdigest()
    return {
        "status": "PASS",
        "action": "pack",
        "bundle_path": str(out_zip),
        "bundle_sha256": bundle_sha,
        "repo_id": repo_id,
        "head_sha": head_sha,
        "since_ref": resolved_since,
        "commit_count": len(commits),
        "file_count": len(sorted_rel_files),
        "skipped_forbidden_count": len(set(skipped_forbidden)),
        "member_count": len(members),
    }


def verify_bundle(zip_path: Path) -> dict[str, Any]:
    """Verify SHA-256 sums, member inventory, and manifest integrity of a bundle ZIP."""
    if zip_path.is_symlink():
        raise ValueError(f"Refusing symlink bundle path: {zip_path}")
    if not zip_path.is_file():
        raise ValueError(f"Bundle not found: {zip_path}")

    errors: list[str] = []
    checked = 0
    manifest_info: dict[str, Any] = {}

    with zipfile.ZipFile(zip_path, "r") as zf:
        namelist = zf.namelist()
        if len(namelist) != len(set(namelist)):
            errors.append("Duplicate ZIP member names detected")
        for name in namelist:
            pp = PurePosixPath(name)
            if pp.is_absolute() or ".." in pp.parts:
                errors.append(f"Unsafe member path: {name}")

        name_set = set(namelist)
        if "SHA256SUMS" not in name_set:
            errors.append("SHA256SUMS missing from bundle")
            return {"ok": False, "status": "FAIL", "checked": 0, "errors": errors}

        expected: dict[str, str] = {}
        for lineno, line in enumerate(
            zf.read("SHA256SUMS").decode("utf-8", errors="replace").splitlines(), start=1
        ):
            if not line.strip():
                continue
            parts = line.split("  ", 1)
            if len(parts) != 2 or len(parts[0]) != 64:
                errors.append(f"Malformed SHA256SUMS line {lineno}")
                continue
            digest, member = parts
            if member in expected:
                errors.append(f"Duplicate SHA256SUMS entry for {member}")
                continue
            expected[member] = digest

        for name in sorted(name_set):
            if name == "SHA256SUMS":
                continue
            actual = hashlib.sha256(zf.read(name)).hexdigest()
            checked += 1
            if name not in expected:
                errors.append(f"Unexpected unverified member: {name}")
            elif expected[name] != actual:
                errors.append(f"Hash mismatch for {name}")

        for name in sorted(expected):
            if name not in name_set:
                errors.append(f"Missing member: {name}")

        if "MANIFEST.json" not in name_set:
            errors.append("MANIFEST.json missing from bundle")
        else:
            try:
                manifest = json.loads(zf.read("MANIFEST.json").decode("utf-8"))
                if not isinstance(manifest, dict) or manifest.get("schema_version") != SCHEMA_VERSION:
                    errors.append("Invalid or unsupported MANIFEST.json schema_version")
                else:
                    manifest_info = {
                        "repo_id": manifest.get("repo_id"),
                        "head_sha": manifest.get("head_sha"),
                        "since_ref": manifest.get("since_ref"),
                        "commit_count": len(manifest.get("commits") or []),
                        "file_count": len(manifest.get("files") or []),
                    }
            except (UnicodeDecodeError, ValueError):
                errors.append("MANIFEST.json is not valid UTF-8 JSON")

    ok = not errors
    return {
        "ok": ok,
        "status": "PASS" if ok else "FAIL",
        "checked": checked,
        **manifest_info,
        "errors": errors,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="handoff_bundle",
        description="Pack and verify SHA-256-checked audit bundles for cloud/non-filesystem seats.",
    )
    parser.add_argument("--root", help="Workspace root containing projects.json")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--root", default=argparse.SUPPRESS)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    sub = parser.add_subparsers(dest="cmd", required=True)

    pack = sub.add_parser("pack", parents=[common], help="Pack a deterministic audit bundle ZIP")
    pack.add_argument("--repo", required=True, help="Project ID from projects.json or repo path")
    pack.add_argument("--since", default=None, help="Base commit/ref (default: @{u}, origin/main, or HEAD~1)")
    pack.add_argument("--head", default="HEAD", help="Head commit/ref to pack (default: HEAD)")
    pack.add_argument("--extra", nargs="*", default=[], help="Additional repo-relative files to snapshot")
    pack.add_argument("--note", default="", help="Optional audit note recorded in MANIFEST.json")
    pack.add_argument("--out", required=True, type=Path, help="Output ZIP file path")

    verify = sub.add_parser("verify", parents=[common], help="Verify an audit bundle ZIP")
    verify.add_argument("zip_path", type=Path, help="Path to bundle ZIP")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    as_json = bool(getattr(args, "json", False))

    try:
        if args.cmd == "pack":
            root = discover_root(getattr(args, "root", None))
            repo_id, repo_dir, vis = resolve_repo(root, args.repo)
            if vis in FORBIDDEN_VISIBILITIES:
                raise ValueError(
                    f"Refusing to pack {vis!r} project {repo_id!r} into a shareable audit bundle."
                )
            result = build_bundle(
                repo_dir,
                repo_id=repo_id,
                since_ref=args.since,
                head_ref=args.head,
                extra_files=args.extra,
                out_zip=args.out,
                note=args.note,
            )
            if as_json:
                print(json.dumps(result, indent=2, ensure_ascii=False))
            else:
                print(
                    f"[PACKED] {result['repo_id']}@{result['head_sha'][:10]} "
                    f"({result['commit_count']} commits, {result['file_count']} files) "
                    f"-> {result['bundle_path']}"
                )
                print(f"Bundle SHA-256: {result['bundle_sha256']}")
            return 0

        if args.cmd == "verify":
            result = verify_bundle(args.zip_path)
            if as_json:
                print(json.dumps(result, indent=2, ensure_ascii=False))
            else:
                label = "PASS" if result["ok"] else "FAIL"
                print(
                    f"[{label}] {args.zip_path} ({result['checked']} members checked, "
                    f"repo={result.get('repo_id') or '-'}, head={(result.get('head_sha') or '-')[:10]})"
                )
                for err in result["errors"]:
                    print(f"  - {err}")
            return 0 if result["ok"] else 1
    except ValueError as exc:
        if as_json:
            print(json.dumps({"status": "FAIL", "error": str(exc)}, indent=2, ensure_ascii=False))
        else:
            print(f"[FAIL] {exc}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
