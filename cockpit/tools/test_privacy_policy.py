"""Unit tests for canonical cockpit/tools/privacy_policy.py."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import privacy_policy


def test_generic_defaults_and_overlay_merge(tmp_path: Path, monkeypatch) -> None:
    ws = tmp_path / "ws"
    (ws / ".hzm").mkdir(parents=True)
    overlay = ws / ".hzm" / "privacy_overlay.json"
    overlay.write_text(
        json.dumps(
            {
                "hard_banned_segments": ["restricted-vault", "secret-case"],
                "never_bundle_repos": ["voice-profile", "commercial-core"],
                "vault_banned_path_fragments": ["secret-case"],
                "vault_banned_content_regexes": [r"(?i)secret-case-id"],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("HZM_PRIVACY_OVERLAY", str(overlay))

    pol = privacy_policy.load_policy(ws)
    assert pol.is_forbidden_path(".env")
    assert not pol.is_forbidden_path(".env.example")
    assert pol.is_forbidden_path(".hzm/café.md")
    assert pol.is_forbidden_path("restricted-vault/notes.txt")
    assert pol.is_hard_banned_any_path(r"C:\restricted-vault\anything.bin")
    assert pol.is_never_bundle_repo("voice-profile")
    assert pol.has_banned_content("contains SECRET-CASE-ID inside")
    assert pol.has_banned_content("token sk-ant-1234567890abcdef12345")
    assert not pol.has_banned_content("ordinary scientific text")

    with pytest.raises(ValueError, match="never-bundle"):
        pol.check_repo_bundle_allowed("voice-profile", "private", allow_private="voice-profile")
    with pytest.raises(ValueError, match="--allow-private"):
        pol.check_repo_bundle_allowed("research-priv", "private", allow_private=None)
    pol.check_repo_bundle_allowed("research-priv", "private", allow_private="research-priv")
