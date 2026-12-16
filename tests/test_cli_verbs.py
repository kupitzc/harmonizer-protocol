"""Tests for unified `hzm <verb>` cockpit CLI dispatch and wheel/sdist engine parity."""

from __future__ import annotations

import json
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from harmonizer_protocol import cli

ROOT = Path(__file__).resolve().parents[1]


def test_all_cockpit_verbs_resolve_to_packaged_wheel_engines() -> None:
    """Every verb in COCKPIT_VERBS must resolve on disk and ship in the wheel allowlist."""
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    wheel_includes = set(pyproject["tool"]["hatch"]["build"]["targets"]["wheel"]["include"])
    sdist_includes = set(pyproject["tool"]["hatch"]["build"]["targets"]["sdist"]["include"])

    for verb, (script, _prefix, help_text) in cli.COCKPIT_VERBS.items():
        assert help_text.strip(), f"Empty help text for verb {verb!r}"
        engine = cli._resolve_cockpit_engine(script)
        assert engine is not None and engine.is_file(), f"Missing engine for {verb!r}: {script}"
        expected_entry = f"/cockpit/tools/{script}"
        assert expected_entry in wheel_includes, f"{expected_entry} missing from wheel.include"
        assert expected_entry in sdist_includes, f"{expected_entry} missing from sdist.include"


def test_hzm_help_lists_unified_verbs(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(["--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    for verb in ("check", "boot", "flag", "bus", "commit", "bundle", "sync", "hud", "swarm"):
        assert verb in out


def test_hzm_boot_dispatches_pickup_packet(tmp_path: Path) -> None:
    repo = tmp_path / "demo"
    repo.mkdir()
    (tmp_path / "projects.json").write_text(
        json.dumps({"projects": [{"id": "demo", "path": "demo", "visibility": "private"}]}),
        encoding="utf-8",
    )
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "harmonizer_protocol.cli",
            "boot",
            "--root",
            str(tmp_path),
            "--repo",
            "demo",
            "--seat",
            "neon",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["action"] == "pickup_packet"
    assert payload["repo_id"] == "demo"
    assert payload["seat"] == "neon"


def test_hzm_bundle_and_sync_help_succeed() -> None:
    for verb in ("bundle", "sync", "flag", "bus"):
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "harmonizer_protocol.cli", verb, "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"hzm {verb} --help failed: {proc.stderr}"
