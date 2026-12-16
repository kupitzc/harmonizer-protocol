#!/usr/bin/env python3
"""Canonical, single-source-of-truth privacy & boundary policy for cockpit tools.

Provides clean generic defaults suitable for public repositories while merging an
operator-local overlay (`<workspace>/.hzm/privacy_overlay.json`, `$HZM_PRIVACY_OVERLAY`,
or `~/.config/hzm-auth/privacy_overlay.json`) that stays strictly outside git.

Fails closed on malformed overlays, invalid regexes, missing required overlays, and
unapproved non-public visibilities.

Imported by:
  - handoff_bundle.py
  - where.py
  - free_swarm.py
  - goldwave_daemon.py / gdrive_receptor.py / daily_nvme_hygiene.py
"""

from __future__ import annotations

import hashlib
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
PUBLIC_VISIBILITIES = frozenset({"public"})
CONDITIONAL_PRIVATE_VISIBILITIES = frozenset({"private"})
FORBIDDEN_VISIBILITIES = frozenset(
    {"local-only", "local_only", "unclassified", "commercial", "zone_only", "zone-only", "unknown", ""}
)
BASE_NEVER_BUNDLE_REPOS = frozenset({"local-private", "local_private"})
BASE_SECRET_REGEXES = (
    r"\b(?:sk-ant-[A-Za-z0-9_-]{16,}|sk-proj-[A-Za-z0-9_-]{16,})\b",
    r"\b(?:ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b",
    r"\b(?:AIza[0-9A-Za-z_-]{30,}|AKIA[0-9A-Z]{16}|gsk_[A-Za-z0-9]{20,})\b",
    r"BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY",
)


class PrivacyPolicyError(ValueError):
    """Raised when a privacy overlay or export visibility check fails closed."""


@dataclass(frozen=True)
class PrivacyPolicy:
    forbidden_segments: frozenset[str]
    never_bundle_repos: frozenset[str]
    vault_banned_path_fragments: frozenset[str]
    content_regexes: tuple[re.Pattern[str], ...]
    overlay_paths: tuple[str, ...]
    policy_sha256: str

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

    def check_repo_bundle_allowed(
        self,
        repo_id: str,
        visibility: str | None,
        allow_private: str | None = None,
    ) -> None:
        """Default-deny export gate: public only unless explicitly approved private (never-bundle is absolute)."""
        repo_low = repo_id.strip().lower()
        if not repo_low:
            raise PrivacyPolicyError("Refusing to pack repository with empty repo_id.")
        if repo_low in self.never_bundle_repos:
            raise PrivacyPolicyError(
                f"Refusing to pack never-bundle project {repo_id!r} into an audit bundle."
            )
        vis = str(visibility or "").strip().lower()
        if vis in PUBLIC_VISIBILITIES:
            return
        if vis in CONDITIONAL_PRIVATE_VISIBILITIES:
            if not allow_private or allow_private.strip().lower() != repo_low:
                raise PrivacyPolicyError(
                    f"Refusing to pack private project {repo_id!r} without explicit "
                    f"--allow-private {repo_id}"
                )
            return
        label = vis or "missing"
        raise PrivacyPolicyError(
            f"Refusing to pack non-public/unclassified ({label!r}) project {repo_id!r} "
            "into a shareable audit bundle."
        )

    def has_banned_content(self, text: str) -> bool:
        return any(rx.search(text) is not None for rx in self.content_regexes)


def _overlay_candidates(workspace_root: Path | None = None) -> tuple[list[Path], Path | None]:
    """Return ordered overlay candidate paths plus an explicit env path if configured."""
    cands: list[Path] = []
    explicit_env: Path | None = None
    env_ov = os.environ.get("HZM_PRIVACY_OVERLAY", "").strip()
    if env_ov:
        explicit_env = Path(env_ov).expanduser()
        cands.append(explicit_env)
    if workspace_root is not None:
        ws = Path(workspace_root).resolve()
        cands.append(ws / ".hzm" / "privacy_overlay.json")
    else:
        here = Path(__file__).resolve()
        for parent in here.parents:
            cand = parent / ".hzm" / "privacy_overlay.json"
            if cand.exists():
                cands.append(cand)
                break
        cands.append(Path.home() / ".config" / "hzm-auth" / "privacy_overlay.json")

    out: list[Path] = []
    seen: set[str] = set()
    for p in cands:
        key = str(p).lower()
        if key not in seen:
            seen.add(key)
            out.append(p)
    return out, explicit_env


def _read_string_list(data: dict, key: str, ov_path: Path) -> list[str]:
    val = data.get(key)
    if val is None:
        return []
    if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
        raise PrivacyPolicyError(f"Invalid privacy overlay {ov_path}: {key!r} must be a list of strings.")
    return [x.strip() for x in val if x.strip()]


def load_policy(
    workspace_root: Path | None = None,
    *,
    require_overlay: bool = False,
    allow_missing_overlay: bool = False,
) -> PrivacyPolicy:
    """Load canonical generic policy merged with operator-local overlay(s). Fails closed on error."""
    segs = set(BASE_FORBIDDEN_SEGMENTS)
    never_repos = set(BASE_NEVER_BUNDLE_REPOS)
    vault_frags = set(BASE_FORBIDDEN_SEGMENTS)
    rx_strs = list(BASE_SECRET_REGEXES)
    loaded_paths: list[str] = []

    candidates, explicit_env = _overlay_candidates(workspace_root)
    if explicit_env is not None and not explicit_env.is_file():
        raise PrivacyPolicyError(
            f"HZM_PRIVACY_OVERLAY points to missing or non-file path: {explicit_env}"
        )

    for ov_path in candidates:
        if not ov_path.exists():
            continue
        if not ov_path.is_file():
            raise PrivacyPolicyError(f"Privacy overlay path is not a regular file: {ov_path}")
        try:
            raw_text = ov_path.read_text(encoding="utf-8-sig")
            data = json.loads(raw_text)
        except (OSError, ValueError) as exc:
            raise PrivacyPolicyError(f"Unreadable or malformed privacy overlay {ov_path}: {exc}") from exc
        if not isinstance(data, dict):
            raise PrivacyPolicyError(f"Privacy overlay {ov_path} must be a JSON object.")

        loaded_paths.append(str(ov_path))
        for item in _read_string_list(data, "hard_banned_segments", ov_path):
            segs.add(item.lower())
        for item in _read_string_list(data, "never_bundle_repos", ov_path):
            never_repos.add(item.lower())
        for item in _read_string_list(data, "vault_banned_path_fragments", ov_path):
            vault_frags.add(item.lower())
        rx_strs.extend(_read_string_list(data, "vault_banned_content_regexes", ov_path))

    if require_overlay and not loaded_paths and not allow_missing_overlay:
        ws_hint = str(Path(workspace_root).resolve()) if workspace_root is not None else "<workspace>"
        raise PrivacyPolicyError(
            f"Required privacy overlay not found under {ws_hint}/.hzm/privacy_overlay.json "
            "(and HZM_PRIVACY_OVERLAY is unset). Create the overlay or pass --no-overlay-ack "
            "only on sanitized public-only environments."
        )

    compiled: list[re.Pattern[str]] = []
    for raw in rx_strs:
        try:
            compiled.append(re.compile(raw))
        except re.error as exc:
            raise PrivacyPolicyError(f"Invalid regex in privacy policy ({raw!r}): {exc}") from exc

    digest_payload = json.dumps(
        {
            "forbidden_segments": sorted(segs),
            "never_bundle_repos": sorted(never_repos),
            "vault_banned_path_fragments": sorted(vault_frags),
            "content_regexes": rx_strs,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    pol_sha = hashlib.sha256(digest_payload).hexdigest()

    return PrivacyPolicy(
        forbidden_segments=frozenset(segs),
        never_bundle_repos=frozenset(never_repos),
        vault_banned_path_fragments=frozenset(vault_frags),
        content_regexes=tuple(compiled),
        overlay_paths=tuple(loaded_paths),
        policy_sha256=pol_sha,
    )
