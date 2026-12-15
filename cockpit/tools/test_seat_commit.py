"""Tests for seat_commit.py: plain records and no swept-in files."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import seat_commit


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "app"
    path.mkdir()
    for args in (["init", "-q"], ["config", "user.email", "t@example.com"], ["config", "user.name", "Tester"]):
        git(path, *args)
    for name in ("a.txt", "b.txt", "c.txt"):
        (path / name).write_text("one\n", encoding="utf-8")
    git(path, "add", ".")
    git(path, "commit", "-qm", "Plain commit")
    (tmp_path / "projects.json").write_text(
        json.dumps({"projects": [{"id": "app", "path": "app", "visibility": "private"}]}), encoding="utf-8"
    )
    return path


def git(path: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True, text=True).stdout


def run(repo: Path, *args: str) -> int:
    return seat_commit.main(["--root", str(repo.parent), *args])


def test_commits_only_named_files_and_keeps_others_staged(repo, capsys):
    for name in ("a.txt", "b.txt"):
        (repo / name).write_text("two\n", encoding="utf-8")
    (repo / "new.txt").write_text("new\n", encoding="utf-8")
    (repo / "c.txt").unlink()
    git(repo, "add", "b.txt")
    files = ["a.txt", "new.txt", "c.txt"]
    assert run(repo, "commit", "--repo", "app", "--by", "claude", "--built", "neon", "--built", "mira",
               "--files", *files, "-m", "Change a", "-m", "Why.\n\nCo-Authored-By: X <x@example.com>") == 0
    assert "built: neon, mira | committed: claude | audited: none" in capsys.readouterr().out
    assert git(repo, "show", "--name-only", "--format=").split() == sorted(files)
    assert git(repo, "diff", "--cached", "--name-only").split() == ["b.txt"]
    assert git(repo, "log", "-1", "--format=%(trailers)").split("\n")[:5] == [
        "Co-Authored-By: X <x@example.com>", "Built-by: neon", "Built-by: mira", "Committed-by: claude",
        "Audited-by: none"]


def test_log_separates_independent_audits(repo, capsys):
    for value, audited in (("2", []), ("3", ["--audited", "neon"]), ("4", ["--audited", "mira"])):
        (repo / "a.txt").write_text(value, encoding="utf-8")
        assert run(repo, "commit", "--repo", "app", "--by", "mira", "--built", "neon", *audited,
                   "--files", "a.txt", "-m", f"Set {value}") == 0
    capsys.readouterr()
    assert run(repo, "log", "--repo", "app") == 0
    lines = capsys.readouterr().out.splitlines()
    assert "audited: mira  Set 4" in lines[0]
    assert "audited: neon (builder only)  Set 3" in lines[1]
    assert "audited: none  Set 2" in lines[2]
    assert "built: not recorded | committed: not recorded | audited: not recorded  Plain commit" in lines[3]
    assert run(repo, "log", "--repo", "app", "--unaudited", "--json") == 0
    rows = json.loads(capsys.readouterr().out)["commits"]
    assert [r["subject"] for r in rows] == ["Set 3", "Set 2", "Plain commit"]


@pytest.mark.parametrize("extra", [["--files", "."], ["--files", "../x.txt"], ["--files", "b.txt"],
                                   ["--files", "a.txt", "--audited", "none"], ["--files", "*.txt"]])
def test_refuses_unclear_requests_without_committing(repo, extra):
    (repo / "a.txt").write_text("two\n", encoding="utf-8")
    assert run(repo, "commit", "--repo", "app", "--by", "claude", "--built", "neon", *extra, "-m", "No") == 2
    assert git(repo, "log", "-1", "--format=%s").strip() == "Plain commit"
    assert git(repo, "diff", "--cached", "--name-only") == ""
