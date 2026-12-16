#!/usr/bin/env python3
"""Canonical, single-source-of-truth privacy & boundary policy for cockpit tools.

Provides clean generic defaults suitable for public repositories while automatically
merging an optional operator-local overlay (`<workspace>/.hzm/privacy_overlay.json`
or `~/.config/hzm-auth/privacy_overlay.json`) that stays strictly outside git.

Imported by:
  - handoff_bundle.py
  - where.py
  - free_swarm.py
  - goldwave_daemon.py / gdrive_receptor.py / daily_nvme_hygiene.py
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

BASE_FORBIDDEN_SEGMENTS = frozenset(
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
BASE_NEVER_BUNDLE_REPOS = frozenset({"local-private", "local_private"})
BASE_SECRET_REGEXES = (
    r"\b(?:sk-ant-[A-Za-z0-9_-]{16,}|sk-proj-[A-Za-z0-9_-]{16,})\b",
    r"\b(?:ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b",
    r"\b(?:AIza[0-9A-Za-z_-]{30,}|AKIA[0-9A-Z]{16}|gsk_[A-Za-z0-9]{20,})\b",
    r"BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY",
)


@dataclass(frozen=True)
class PrivacyPolicy:
    forbidden_segments: frozenset[str]
    never_bundle_repos: frozenset[str]
    vault_banned_path_fragments: frozenset[str]
    content_regexes: tuple[re.Pattern[str], ...]
    overlay_paths: tuple[str, ...]

    def is_forbidden_path(self, rel_path: Path | PurePosixPath | str) -> bool:
        """Return True if a path touches any forbidden segment, escape, or secret suffix."""
        if isinstance(rel_path, str):
            norm = rel_path.replace("\\", "/")
            pp = PurePosixPath(norm)
            if pp.is_absolute() or ".." in pp.parts or norm.startswith("/"):
                return True
        else:
            pp = rel_path
            if pp.is_absolute() or ".." in pp.parts:
                return True
        for part in pp.parts:
            low = part.lower()
            if part in self.forbidden_segments or low in self.forbidden_segments:
                return True
            if low.startswith(".env.") and low not in ALLOWED_ENV_NAMES:
                return True
        return pp.suffix.lower() in FORBIDDEN_SUFFIXES

    def is_hard_banned_any_path(self, path: Path | str) -> bool:
        """Check an arbitrary (possibly absolute) filesystem path against hard-banned segments."""
        parts = str(path).replace("\\", "/").lower().split("/")
        for part in parts:
            if not part:
                continue
            if part in self.forbidden_segments:
                return True
        return False

    def is_never_bundle_repo(self, repo_id: str) -> bool:
        return repo_id.strip().lower() in self.never_bundle_repos

    def check_repo_bundle_allowed(self, repo_id: str, visibility: str, allow_private: str | None = None) -> None:
        repo_low = repo_id.strip().lower()
        if repo_low in self.never_bundle_repos:
            raise ValueError(
                f"Refusing to pack never-bundle project {repo_id!r} into an audit bundle."
            )
        if visibility in FORBIDDEN_VISIBILITIES:
            raise ValueError(
                f"Refusing to pack {visibility!r} project {repo_id!r} into a shareable audit bundle."
            )
        if visibility == "private" and (not allow_private or allow_private.strip().lower() != repo_low):
            raise ValueError(
                f"Refusing to pack private project {repo_id!r} without explicit "
                f"--allow-private {repo_id}"
            )

    def has_banned_content(self, text: str) -> bool:
        return any(rx.search(text) is not None for rx in self.content_regexes)


def _overlay_candidates(workspace_root: Path | None = None) -> list[Path]:
    cands: list[Path] = []
    env_ov = os.environ.get("HZM_PRIVACY_OVERLAY", "").strip()
    if env_ov:
        cands.append(Path(env_ov).expanduser())
    if workspace_root is not None:
        cands.append(workspace_root / ".hzm" / "privacy_overlay.json")
    # Also check canonical parent workspace if tools live inside <root>/tools or <root>/projects/...
    here = Path(__file__).resolve()
    for parent in here.parents:
        cand = parent / ".hzm" / "privacy_overlay.json"
        if cand.is_file() and cand not in cands:
            cands.append(cand)
            break
    cands.append(Path.home() / ".config" / "hzm-auth" / "privacy_overlay.json")
    # Deduplicate preserving order
    out: list[Path] = []
    seen: set[str] = set()
    for p in cands:
        key = str(p).lower()
        if key not in seen:
            seen.add(key)
            out.append(p)
    return out


def load_policy(workspace_root: Path | None = None) -> PrivacyPolicy:
    """Load canonical generic policy merged with any existing operator-local overlay files."""
    segs = set(BASE_FORBIDDEN_SEGMENTS)
    never_repos = set(BASE_NEVER_BUNDLE_REPOS)
    vault_frags = set(BASE_FORBIDDEN_SEGMENTS)
    rx_strs = list(BASE_SECRET_REGEXES)
    loaded_paths: list[str] = []

    for ov_path in _overlay_candidates(workspace_root):
        if not ov_path.is_file():
            continue
        try:
            data = json.loads(ov_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        loaded_paths.append(str(ov_path))
        for item in data.get("hard_banned_segments") or []:
            if isinstance(item, str) and item.strip():
                segs.add(item.strip().lower())
        for item in data.get("never_bundle_repos") or []:
            if isinstance(item, str) and item.strip():
                never_repos.add(item.strip().lower())
        for item in data.get("vault_banned_path_fragments") or []:
            if isinstance(item, str) and item.strip():
                vault_frags.add(item.strip().lower())
        for item in data.get("vault_banned_content_regexes") or []:
            if isinstance(item, str) and item.strip():
                rx_strs.append(item.strip())

    compiled: list[re.Pattern[str]] = []
    for raw in rx_strs:
        try:
            compiled.append(re.compile(raw))
        except re.error:
            continue

    return PrivacyPolicy(
        forbidden_segments=frozenset(segs),
        never_bundle_repos=frozenset(never_repos),
        vault_banned_path_fragments=frozenset(vault_frags),
        content_regexes=tuple(compiled),
        overlay_paths=tuple(loaded_paths),
    )
