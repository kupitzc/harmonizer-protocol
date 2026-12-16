#!/usr/bin/env python3
"""Self-contained, SHA-256-verified audit bundle packer and verifier (handoff_bundle.py).

Eliminates manual ZIP / git format-patch friction when handing off unpushed local commits
to cloud or non-filesystem AI seats. Fails closed on never-bundle / local-only / unclassified
/ unapproved-private projects, per-commit forbidden paths (including add-then-delete and
non-ASCII paths), symlinks, zip-slip paths, and tampered archives.

Commands:
  python -B tools/handoff_bundle.py pack --repo harmonizer-protocol --since origin/main --out audit.zip
  python -B tools/handoff_bundle.py verify audit.zip --expected-sha256 <hex> --json
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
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

import privacy_policy
from hzm_paths import discover_root, resolve_repo, utc_now_str

SCHEMA_VERSION = "harmonizer.handoff_bundle.v1"
DETERMINISTIC_ZIP_DATE = (2026, 1, 1, 0, 0, 0)
EMPTY_TREE_SHA = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"

FORBIDDEN_SEGMENTS = privacy_policy.BASE_FORBIDDEN_SEGMENTS
ALLOWED_ENV_NAMES = privacy_policy.ALLOWED_ENV_NAMES
FORBIDDEN_SUFFIXES = privacy_policy.FORBIDDEN_SUFFIXES
FORBIDDEN_VISIBILITIES = privacy_policy.FORBIDDEN_VISIBILITIES


def _normalize_posix_rel(rel_str: str) -> PurePosixPath:
    """Parse and validate a repo-relative POSIX path without touching the filesystem."""
    if "\x00" in rel_str:
        raise ValueError(f"NUL byte in path: {rel_str!r}")
    norm = rel_str.replace("\\", "/")
    pp = PurePosixPath(norm)
    if pp.is_absolute() or ".." in pp.parts or norm.startswith("/"):
        raise ValueError(f"Path must stay inside repository: {rel_str!r}")
    return pp


def _is_forbidden(rel_path: Path | PurePosixPath, policy: privacy_policy.PrivacyPolicy | None = None) -> bool:
    """Return True if a repo-relative path touches any forbidden segment or secret file."""
    pol = policy if policy is not None else privacy_policy.load_policy()
    return pol.is_forbidden_path(rel_path)


def _run_git_bytes(args: Sequence[str], cwd: Path) -> bytes:
    """Run git safely and return raw stdout bytes (preserves exact binary & NUL-delimited UTF-8)."""
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).decode("utf-8", errors="replace").strip()
        raise ValueError(f"git {' '.join(args)} failed: {err}")
    return proc.stdout


def _run_git(args: Sequence[str], cwd: Path) -> str:
    """Run git safely and return decoded UTF-8 stdout."""
    return _run_git_bytes(args, cwd).decode("utf-8", errors="replace")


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


def _collect_commit_range_paths(repo_dir: Path, head_sha: str, resolved_since: str | None, root_mode: bool) -> list[str]:
    """
    Enumerate EVERY path touched in EVERY commit across the range (including files added and
    later deleted in intermediate commits, and unquoted non-ASCII paths via `-z`!).
    """
    cmd = ["log", "--no-renames", "--name-only", "-z", "--format="]
    cmd.append(head_sha if root_mode else f"{resolved_since}..{head_sha}")
    raw = _run_git_bytes(cmd, repo_dir)
    seen: set[str] = set()
    paths: list[str] = []
    for token in raw.split(b"\x00"):
        # git log --format= emits empty lines between commits; strip leading/trailing newlines only
        cleaned = token.strip(b"\r\n")
        if not cleaned:
            continue
        rel = cleaned.decode("utf-8")
        if rel not in seen:
            seen.add(rel)
            paths.append(rel)
    return paths


def _read_blob_at_commit(repo_dir: Path, head_sha: str, rel_posix: str) -> bytes | None:
    """
    Read exact committed file bytes at `head_sha` (NEVER from the live working tree!).
    Returns None if the path does not exist in `head_sha` (e.g., deleted in the commit range).
    Refuses symlinks (git mode 120000) and skips gitlinks/submodules (mode 160000).
    """
    tree_raw = _run_git_bytes(
        ["--literal-pathspecs", "ls-tree", "-z", head_sha, "--", rel_posix],
        repo_dir,
    )
    entries = [e for e in tree_raw.split(b"\x00") if e]
    if not entries:
        return None
    # Format: "<mode> <type> <object>\t<path>"
    for entry in entries:
        meta_b, _, path_b = entry.partition(b"\t")
        if path_b.decode("utf-8") != rel_posix:
            continue
        meta_parts = meta_b.decode("ascii", errors="replace").split()
        if len(meta_parts) < 3:
            continue
        mode, obj_type = meta_parts[0], meta_parts[1]
        if mode == "120000":
            raise ValueError(f"Symlink not allowed in audit bundle: {rel_posix}")
        if mode == "160000" or obj_type != "blob":
            return None
        return _run_git_bytes(["cat-file", "blob", f"{head_sha}:{rel_posix}"], repo_dir)
    return None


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
    visibility: str = "public",
    allow_private: str | None = None,
    workspace_root: Path | None = None,
    policy: privacy_policy.PrivacyPolicy | None = None,
    no_overlay_ack: bool = False,
) -> dict[str, Any]:
    """Create a deterministic, SHA-256-verified audit bundle ZIP atomically from git objects."""
    if repo_dir.is_symlink():
        raise ValueError(f"Refusing symlink repository directory: {repo_dir}")
    if not (repo_dir / ".git").exists():
        raise ValueError(f"{repo_dir} is not a git repository")
    if out_zip.is_symlink():
        raise ValueError(f"Refusing symlink output path: {out_zip}")

    pol = (
        policy
        if policy is not None
        else privacy_policy.load_policy(
            workspace_root,
            require_overlay=True,
            allow_missing_overlay=no_overlay_ack,
        )
    )
    pol.check_repo_bundle_allowed(repo_id, visibility, allow_private)

    head_sha = _run_git(["rev-parse", "--verify", f"{head_ref}^{{commit}}"], repo_dir).strip()
    branch = _run_git(["rev-parse", "--abbrev-ref", head_ref], repo_dir).strip()
    resolved_since, root_mode = _resolve_since_ref(repo_dir, head_ref, since_ref)

    if root_mode:
        log_out = _run_git(["log", "--oneline", head_sha], repo_dir)
    else:
        log_out = _run_git(["log", "--oneline", f"{resolved_since}..{head_sha}"], repo_dir)

    commits = [line.strip() for line in log_out.splitlines() if line.strip()]
    touched_files = _collect_commit_range_paths(repo_dir, head_sha, resolved_since, root_mode)

    # Collect committed file snapshots directly from `head_sha` (NEVER from the working tree!).
    snapshots: dict[str, bytes] = {}
    skipped_forbidden: list[str] = []

    for rel_str in touched_files:
        pp = _normalize_posix_rel(rel_str)
        rel_posix = pp.as_posix()
        if _is_forbidden(pp, policy=pol):
            skipped_forbidden.append(rel_posix)
            continue
        blob = _read_blob_at_commit(repo_dir, head_sha, rel_posix)
        if blob is not None:
            snapshots[rel_posix] = blob

    uniq_skipped = sorted(set(skipped_forbidden))
    pathspec = ["--", ".", *(f":(literal,exclude){rel}" for rel in uniq_skipped)] if uniq_skipped else []
    if root_mode:
        patch_text = _run_git(["-c", "core.quotepath=false", "format-patch", "--root", "--stdout", head_sha, *pathspec], repo_dir)
        diffstat_text = _run_git(["-c", "core.quotepath=false", "diff", "--stat", EMPTY_TREE_SHA, head_sha, *pathspec], repo_dir)
    else:
        rev_range = f"{resolved_since}..{head_sha}"
        patch_text = _run_git(["-c", "core.quotepath=false", "format-patch", "--stdout", rev_range, *pathspec], repo_dir)
        diffstat_text = _run_git(["-c", "core.quotepath=false", "diff", "--stat", rev_range, *pathspec], repo_dir)

    for ef in extra_files or ():
        pp = _normalize_posix_rel(ef)
        rel_posix = pp.as_posix()
        if _is_forbidden(pp, policy=pol):
            raise ValueError(f"Extra file contains forbidden path segment: {ef}")
        blob = _read_blob_at_commit(repo_dir, head_sha, rel_posix)
        if blob is None:
            raise ValueError(f"Extra file not found at commit {head_sha[:10]}: {ef}")
        snapshots[rel_posix] = blob

    sorted_rel_files = sorted(snapshots)
    manifest: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "repo_id": repo_id,
        "visibility": visibility,
        "policy_sha256": pol.policy_sha256,
        "overlay_loaded": bool(pol.overlay_paths),
        "head_sha": head_sha,
        "branch": branch,
        "since_ref": resolved_since,
        "commits": commits,
        "files": sorted_rel_files,
        "skipped_forbidden": uniq_skipped,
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
        "visibility": visibility,
        "head_sha": head_sha,
        "since_ref": resolved_since,
        "commit_count": len(commits),
        "file_count": len(sorted_rel_files),
        "skipped_forbidden_count": len(uniq_skipped),
        "member_count": len(members),
    }


def verify_bundle(zip_path: Path, expected_sha256: str | None = None) -> dict[str, Any]:
    """Verify whole-bundle SHA-256 (if supplied), internal SHA256SUMS, and manifest integrity."""
    if zip_path.is_symlink():
        raise ValueError(f"Refusing symlink bundle path: {zip_path}")
    if not zip_path.is_file():
        raise ValueError(f"Bundle not found: {zip_path}")

    errors: list[str] = []
    checked = 0
    manifest_info: dict[str, Any] = {}
    actual_bundle_sha = hashlib.sha256(zip_path.read_bytes()).hexdigest()

    if expected_sha256 is not None:
        exp_norm = expected_sha256.strip().lower()
        if len(exp_norm) != 64 or any(c not in "0123456789abcdef" for c in exp_norm):
            errors.append(f"Invalid --expected-sha256 format: {expected_sha256!r}")
        elif not hmac.compare_digest(actual_bundle_sha, exp_norm):
            errors.append(
                f"Bundle SHA-256 mismatch: expected {exp_norm}, got {actual_bundle_sha}"
            )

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
            return {
                "ok": False,
                "status": "FAIL",
                "bundle_sha256": actual_bundle_sha,
                "checked": 0,
                "errors": errors,
            }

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
                        "visibility": manifest.get("visibility"),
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
        "bundle_sha256": actual_bundle_sha,
        "checked": checked,
        **manifest_info,
        "errors": errors,
    }


def _check_repo_policy(
    repo_id: str,
    vis: str,
    allow_private: str | None,
    workspace_root: Path | None = None,
    *,
    no_overlay_ack: bool = False,
) -> privacy_policy.PrivacyPolicy:
    """Resolve and validate one workspace privacy policy and enforce repo visibility rules."""
    pol = privacy_policy.load_policy(
        workspace_root,
        require_overlay=True,
        allow_missing_overlay=no_overlay_ack,
    )
    pol.check_repo_bundle_allowed(repo_id, vis, allow_private)
    return pol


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
    pack.add_argument("--extra", nargs="*", default=[], help="Additional repo-relative files to snapshot at --head")
    pack.add_argument("--note", default="", help="Optional audit note recorded in MANIFEST.json")
    pack.add_argument(
        "--allow-private",
        default=None,
        metavar="REPO_ID",
        help="Explicitly confirm packing a private (non-restricted) repo by naming its exact repo ID",
    )
    pack.add_argument(
        "--no-overlay-ack",
        action="store_true",
        help="Acknowledge running without an operator privacy_overlay.json (public-only/CI environments only)",
    )
    pack.add_argument("--out", required=True, type=Path, help="Output ZIP file path")

    verify = sub.add_parser("verify", parents=[common], help="Verify an audit bundle ZIP")
    verify.add_argument("zip_path", type=Path, help="Path to bundle ZIP")
    verify.add_argument(
        "--expected-sha256",
        default=None,
        help="Out-of-band expected SHA-256 hex digest of the whole bundle ZIP",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    as_json = bool(getattr(args, "json", False))

    try:
        if args.cmd == "pack":
            root = discover_root(getattr(args, "root", None))
            repo_id, repo_dir, vis = resolve_repo(root, args.repo)
            allow_priv = getattr(args, "allow_private", None)
            no_ov_ack = bool(getattr(args, "no_overlay_ack", False))
            pol = _check_repo_policy(
                repo_id, vis, allow_priv, workspace_root=root, no_overlay_ack=no_ov_ack
            )
            result = build_bundle(
                repo_dir,
                repo_id=repo_id,
                since_ref=args.since,
                head_ref=args.head,
                extra_files=args.extra,
                out_zip=args.out,
                note=args.note,
                visibility=vis,
                allow_private=allow_priv,
                workspace_root=root,
                policy=pol,
                no_overlay_ack=no_ov_ack,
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
            result = verify_bundle(args.zip_path, expected_sha256=args.expected_sha256)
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
