"""Strictly read-only filesystem ground-truth inspection for `hzm check`.

NEVER writes files, NEVER runs manifest verify_cmd / MCP commands, NEVER spawns subprocesses.
All error messages obey the zero-echo invariant (no raw secrets or embedded URL credentials).
"""

from __future__ import annotations

import hashlib
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from harmonizer_protocol.validator import (
    VISIBILITY_RANK,
    ValidationResult,
    load_json_file,
    norm_rel,
    validate_document,
)

GIT_URL_LINE = re.compile(r"^\s*url\s*=\s*(.+?)\s*$", re.IGNORECASE)


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def _has_git_marker(path: Path) -> bool:
    return (path / ".git").exists()


def _has_git_in_ancestors(path: Path, stop_at: Path) -> bool:
    cur = path
    while True:
        if _has_git_marker(cur):
            return True
        if cur == stop_at or cur.parent == cur:
            return False
        cur = cur.parent


def _has_git_in_subtree(root: Path) -> bool:
    if not root.is_dir():
        return False
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        if ".git" in dirnames or ".git" in filenames:
            return True
    return False


def _check_git_config_urls(repo_dir: Path, label: str, res: ValidationResult) -> None:
    git_entry = repo_dir / ".git"
    if not git_entry.is_dir():
        return
    cfg = git_entry / "config"
    if not cfg.is_file():
        return
    try:
        text = cfg.read_text(encoding="utf-8", errors="replace")
    except OSError:
        res.warnings.append(f"Could not read .git/config for {label}")
        return
    for line in text.splitlines():
        m = GIT_URL_LINE.match(line)
        if not m:
            continue
        url = m.group(1).strip()
        lower = url.lower()
        if lower.startswith(("http://", "https://", "ssh://")):
            parsed = urlsplit(url)
            if parsed.password is not None or (
                parsed.username is not None and lower.startswith(("http://", "https://"))
            ):
                res.errors.append(f"Git remote URL in {label}/.git/config contains embedded credentials")


def _check_symlinks_within(root: Path, boundary: Path, label: str, res: ValidationResult) -> None:
    if not root.exists():
        return
    if root.is_symlink():
        resolved = root.resolve(strict=False)
        if not _is_within(resolved, boundary):
            res.errors.append(f"Symlink escape detected at {label}")
            return
    if not root.is_dir():
        return
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        cur = Path(dirpath)
        for name in (*dirnames, *filenames):
            entry = cur / name
            if entry.is_symlink():
                resolved = entry.resolve(strict=False)
                if not _is_within(resolved, boundary):
                    res.errors.append(f"Symlink escape detected inside {label}")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _verify_signed_package_on_disk(
    pkg_dir: Path,
    pkg_idx: int,
    trusted_publishers: list[dict[str, Any]],
    res: ValidationResult,
    now_utc: datetime | None,
) -> None:
    manifest_path = pkg_dir / "harmonizer-package.json"
    if not manifest_path.is_file():
        res.warnings.append(f"$.skill_sources[{pkg_idx}] signed_package manifest not found on disk")
        return
    try:
        pkg_doc = load_json_file(manifest_path)
    except (OSError, ValueError) as exc:
        res.errors.append(f"$.skill_sources[{pkg_idx}] harmonizer-package.json parse error: {exc}")
        return

    pkg_res = validate_document(
        pkg_doc,
        "skill-package.v1.schema.json",
        trusted_publishers=trusted_publishers,
        now_utc=now_utc,
    )
    res.errors.extend(f"$.skill_sources[{pkg_idx}] package: {e}" for e in pkg_res.errors)
    res.warnings.extend(pkg_res.warnings)
    if not pkg_res.ok:
        return

    canonical_pkg_dir = pkg_dir.resolve(strict=False)
    expected_hashes: dict[str, str] = pkg_doc["file_sha256"]
    expected_norm = {norm_rel(k): (k, v) for k, v in expected_hashes.items()}

    actual_files: set[str] = set()
    for dirpath, _dirnames, filenames in os.walk(pkg_dir, followlinks=False):
        cur = Path(dirpath)
        for fname in filenames:
            fpath = cur / fname
            if fpath.is_symlink():
                resolved = fpath.resolve(strict=False)
                if not _is_within(resolved, canonical_pkg_dir):
                    res.errors.append(f"$.skill_sources[{pkg_idx}] package contains symlink escape")
                    continue
            rel = fpath.relative_to(pkg_dir).as_posix()
            if rel == "harmonizer-package.json":
                continue
            rel_norm = norm_rel(rel)
            actual_files.add(rel_norm)
            if rel_norm not in expected_norm:
                res.errors.append(f"$.skill_sources[{pkg_idx}] package contains unlisted file on disk")
                continue
            _, exp_digest = expected_norm[rel_norm]
            actual_digest = _sha256_file(fpath)
            if actual_digest != exp_digest:
                res.errors.append(f"$.skill_sources[{pkg_idx}] package SHA-256 mismatch on disk")

    for rel_norm in expected_norm:
        if rel_norm not in actual_files:
            res.errors.append(f"$.skill_sources[{pkg_idx}] package listed file missing on disk")


def _paths_overlap_fs(a: Path, b: Path) -> bool:
    return _is_within(a, b) or _is_within(b, a)


def _has_symlink_component(path: Path, stop_at: Path) -> bool:
    cur = path
    while True:
        if cur.is_symlink():
            return True
        if cur == stop_at or cur.parent == cur:
            return False
        cur = cur.parent


def inspect_workspace_on_disk(
    ws_doc: dict[str, Any],
    workspace_root: Path,
    *,
    now_utc: datetime | None = None,
) -> ValidationResult:
    """Run strictly read-only filesystem checks against a schema-valid workspace manifest."""
    res = ValidationResult()
    canonical_root = workspace_root.resolve(strict=False)
    if not canonical_root.is_dir():
        res.errors.append("Workspace root directory does not exist on disk")
        return res

    # 1. Verify non-Git workspace_root truly has no .git directory
    ws_root_decl = ws_doc.get("workspace_root")
    if ws_root_decl is not None:
        root_has_git = _has_git_marker(canonical_root)
        if not ws_root_decl["git_repo"] and root_has_git:
            res.errors.append("Workspace root declares git_repo=false but .git exists at workspace root on disk")
        elif ws_root_decl["git_repo"] and not root_has_git:
            res.warnings.append("Workspace root declares git_repo=true but no .git directory exists at workspace root")

    # 2. Check all declared projects on disk (canonical containment + real .git ground truth)
    resolved_projects: list[tuple[int, dict[str, Any], Path]] = []
    for p_idx, proj in enumerate(ws_doc.get("projects", [])):
        rel_path = proj["path"]
        proj_path = canonical_root if rel_path == "." else (canonical_root / rel_path)
        resolved_proj = proj_path.resolve(strict=False)
        if not _is_within(resolved_proj, canonical_root):
            res.errors.append(f"$.projects[{p_idx}] canonical path escapes workspace root")
            continue
        resolved_projects.append((p_idx, proj, resolved_proj))

        if not proj_path.exists():
            res.warnings.append(f"$.projects[{p_idx}] path does not exist on disk")
            continue

        if proj["visibility"] == "local-only":
            if _has_git_in_ancestors(resolved_proj, canonical_root) or _has_git_in_subtree(resolved_proj):
                res.errors.append(
                    f"Disk quarantine violation: local-only $.projects[{p_idx}] has or sits inside a real .git directory"
                )
        else:
            has_git = _has_git_marker(resolved_proj)
            if not proj["git_repo"] and has_git:
                res.errors.append(f"$.projects[{p_idx}] declares git_repo=false but .git exists on disk")
            elif proj["git_repo"] and not has_git:
                res.warnings.append(f"$.projects[{p_idx}] declares git_repo=true but no .git exists on disk")
            if has_git:
                _check_git_config_urls(resolved_proj, f"$.projects[{p_idx}]", res)

    # 3. Check skill sources (containment, symlink safety, resolved-alias overlap, signed packages, receipts)
    trusted_publishers = ws_doc.get("trusted_publishers", [])
    trusted_issuers = ws_doc.get("trusted_issuers", [])
    eff_src_rank_fs: dict[str, int] = {}
    for s_idx, src in enumerate(ws_doc.get("skill_sources", [])):
        sid = src["id"]
        src_path = canonical_root / src["path"]
        resolved_src = src_path.resolve(strict=False)
        if not _is_within(resolved_src, canonical_root):
            res.errors.append(f"$.skill_sources[{s_idx}] canonical path escapes workspace root")
            continue

        # Check canonical/resolved overlap (catches Windows 8.3 short names & intra-workspace symlinks)
        cand_fs = [resolved_src, *((src_path / sk).resolve(strict=False) for sk in src.get("skills", []))]
        fs_ranks = [
            VISIBILITY_RANK[p["visibility"]]
            for _, p, rp in resolved_projects
            if any(_paths_overlap_fs(rp, q) for q in cand_fs)
        ]
        declared_rank = VISIBILITY_RANK[src["visibility"]]
        if fs_ranks and declared_rank > min(fs_ranks):
            res.errors.append(
                f"Disk visibility firewall violation: $.skill_sources[{s_idx}] resolves onto a stricter project on disk"
            )
        eff_src_rank_fs[sid] = min([declared_rank, *fs_ranks])

        if src_path.exists():
            if _has_symlink_component(src_path, canonical_root):
                res.errors.append(f"Symlink component rejected on $.skill_sources[{s_idx}] path")
            _check_symlinks_within(src_path, resolved_src, f"$.skill_sources[{s_idx}]", res)
            if src["source_type"] == "signed_package":
                _verify_signed_package_on_disk(src_path, s_idx, trusted_publishers, res, now_utc)
        else:
            res.warnings.append(f"$.skill_sources[{s_idx}] path does not exist on disk")

        rcpt_rel = src.get("entitlement_receipt_path")
        if rcpt_rel:
            rcpt_path = canonical_root / rcpt_rel
            resolved_rcpt = rcpt_path.resolve(strict=False)
            if not _is_within(resolved_rcpt, canonical_root):
                res.errors.append(f"$.skill_sources[{s_idx}].entitlement_receipt_path escapes workspace root")
            elif rcpt_path.is_file():
                try:
                    rcpt_doc = load_json_file(rcpt_path)
                except (OSError, ValueError) as exc:
                    res.errors.append(f"$.skill_sources[{s_idx}] receipt parse error: {exc}")
                else:
                    rcpt_res = validate_document(
                        rcpt_doc,
                        "entitlement-receipt.v1.schema.json",
                        trusted_issuers=trusted_issuers,
                        now_utc=now_utc,
                    )
                    res.errors.extend(f"$.skill_sources[{s_idx}] receipt: {e}" for e in rcpt_res.errors)
                    res.warnings.extend(rcpt_res.warnings)
            else:
                res.warnings.append(f"$.skill_sources[{s_idx}] entitlement_receipt_path not found on disk")

    # 4. Check workspace agent_targets (containment, symlink safety, resolved-alias audience check)
    src_by_id = {s["id"]: s for s in ws_doc.get("skill_sources", [])}
    for t_idx, target in enumerate(ws_doc.get("agent_targets", [])):
        t_rel = target["path"]
        if t_rel.startswith("${HOME}/"):
            continue
        t_path = canonical_root / t_rel
        resolved_t = t_path.resolve(strict=False)
        if not _is_within(resolved_t, canonical_root):
            res.errors.append(f"$.agent_targets[{t_idx}] canonical path escapes workspace root")
            continue
        if t_path.exists():
            if _has_symlink_component(t_path, canonical_root):
                res.errors.append(f"Symlink component rejected on $.agent_targets[{t_idx}] path")
            _check_symlinks_within(t_path, resolved_t, f"$.agent_targets[{t_idx}]", res)

        included_skills = [
            sk
            for sid in target.get("include_sources", [])
            if sid in src_by_id
            for sk in src_by_id[sid].get("skills", [])
        ]
        cand_fs = [resolved_t, *((t_path / sk).resolve(strict=False) for sk in included_skills)]
        fs_aud_ranks = [
            VISIBILITY_RANK[p["visibility"]]
            for _, p, rp in resolved_projects
            if any(_paths_overlap_fs(rp, q) for q in cand_fs)
        ]
        eff_aud_fs = max([VISIBILITY_RANK[target["audience"]], *fs_aud_ranks])
        for sid in target.get("include_sources", []):
            if sid in eff_src_rank_fs and eff_src_rank_fs[sid] < eff_aud_fs:
                res.errors.append(
                    f"Disk visibility firewall violation: $.agent_targets[{t_idx}] resolves onto a more public "
                    f"project on disk (effective audience rank {eff_aud_fs})"
                )

    # 5. Check Zone paths (containment + resolved-alias overlap with projects)
    zone = ws_doc.get("zone", {})
    if zone:
        z_raw = canonical_root / zone["local_root"]
        z_path = z_raw.resolve(strict=False)
        if not _is_within(z_path, canonical_root):
            res.errors.append("$.zone.local_root canonical path escapes workspace root")
        else:
            if z_raw.exists() and _has_symlink_component(z_raw, canonical_root):
                res.errors.append("Symlink component rejected on $.zone.local_root path")
            cloud_rank = VISIBILITY_RANK[zone["cloud_audience"]]
            for _, p, rp in resolved_projects:
                if _paths_overlap_fs(rp, z_path):
                    if p["visibility"] in ("public", "commercial"):
                        res.errors.append(
                            f"Disk visibility firewall violation: $.zone.local_root resolves onto {p['visibility']} project"
                        )
                    if zone["storage_adapter"] != "none":
                        if p["visibility"] == "local-only":
                            res.errors.append(
                                "Disk visibility firewall violation: cloud-synced $.zone.local_root resolves onto local-only project"
                            )
                        elif VISIBILITY_RANK[p["visibility"]] < cloud_rank:
                            res.errors.append(
                                "Disk visibility firewall violation: $.zone.local_root resolves onto project stricter than cloud_audience"
                            )
        pack_rel = zone.get("onboarding_pack_path")
        if pack_rel:
            p_raw = canonical_root / pack_rel
            p_path = p_raw.resolve(strict=False)
            if not _is_within(p_path, canonical_root):
                res.errors.append("$.zone.onboarding_pack_path canonical path escapes workspace root")
            elif p_raw.exists() and _has_symlink_component(p_raw, canonical_root):
                res.errors.append("Symlink component rejected on $.zone.onboarding_pack_path")

    return res
