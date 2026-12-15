"""Unit tests for cockpit/tools/cockpit_init.py (zero network, isolated tmp_path)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import cockpit_hud
import cockpit_init


def test_non_interactive_bootstrap_creates_workspace_vault_and_hub(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "my_cockpit"
    vault = tmp_path / "my_vault"
    monkeypatch.setattr(cockpit_hud, "_probe_nvidia_gpu", lambda: {"available": False})

    rc = cockpit_init.main(
        [
            "--root",
            str(root),
            "--vault",
            str(vault),
            "--private-repo",
            "lab=projects/private-lab",
            "--public-repo",
            "site=projects/public-site",
            "--local-only",
            "vault=local_private",
            "--non-interactive",
            "--json",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "READY"
    assert payload["project_count"] == 3
    by_id = {r["id"]: r for r in payload["projects"]}
    assert by_id["lab"]["visibility"] == "private"
    assert by_id["site"]["visibility"] == "public"
    assert by_id["vault"]["visibility"] == "local-only"

    # Expected files created cleanly
    assert (root / "projects.json").is_file()
    assert (root / "START_HERE.md").is_file()
    assert (root / "audit_lane").is_dir()
    assert (root / "human-project-management" / "routing.json").is_file()
    assert (root / "active-campaign-plans.txt").is_file()
    assert (vault / "README.txt").is_file()


def test_refuses_root_inside_git_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    git_repo = tmp_path / "some_repo"
    (git_repo / ".git").mkdir(parents=True)
    root = git_repo / "nested_cockpit"
    vault = tmp_path / "vault"
    monkeypatch.setattr(cockpit_hud, "_probe_nvidia_gpu", lambda: {"available": False})

    rc = cockpit_init.main(["--root", str(root), "--vault", str(vault), "--non-interactive"])
    assert rc == 2
    assert "inside Git repository" in capsys.readouterr().err


def test_refuses_private_inside_public_and_local_only_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "ws"
    vault = tmp_path / "vault"
    pub = tmp_path / "pub_site"
    pub.mkdir()
    leaked_priv = pub / "secret_notes"
    leaked_priv.mkdir()
    monkeypatch.setattr(cockpit_hud, "_probe_nvidia_gpu", lambda: {"available": False})

    rc = cockpit_init.main(
        [
            "--root",
            str(root),
            "--vault",
            str(vault),
            "--public-repo",
            str(pub),
            "--private-repo",
            str(leaked_priv),
            "--non-interactive",
        ]
    )
    assert rc == 2
    assert "Boundary leak" in capsys.readouterr().err

    # Also refuse local-only inside a git repository
    local_git = tmp_path / "sensitive_git"
    (local_git / ".git").mkdir(parents=True)
    rc2 = cockpit_init.main(
        [
            "--root",
            str(root),
            "--vault",
            str(vault),
            "--local-only",
            str(local_git),
            "--non-interactive",
        ]
    )
    assert rc2 == 2
    assert "local-only boundary" in capsys.readouterr().err


def test_refuses_vault_inside_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "ws"
    bad_vault = root / "secrets_inside_ws"
    monkeypatch.setattr(cockpit_hud, "_probe_nvidia_gpu", lambda: {"available": False})

    rc = cockpit_init.main(["--root", str(root), "--vault", str(bad_vault), "--non-interactive"])
    assert rc == 2
    assert "inside HZM_ROOT" in capsys.readouterr().err
