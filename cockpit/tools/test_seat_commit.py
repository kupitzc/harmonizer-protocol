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


# --- Reviews recorded on the campaign board ------------------------------------------------------------------------


@pytest.fixture
def board(repo, capsys, monkeypatch):
    """Commit as a seat, act on the board, and read the log back."""
    import campaign

    for name in ("HZM_SEAT", "HZM_ADAPTERS_FILE", "HZM_FREEZE_DIR", "HZM_MATRIX_COORDS"):
        monkeypatch.delenv(name, raising=False)

    class Board:
        def commit(self, subject: str, built: str = "neon", *extra: str) -> str:
            (repo / "a.txt").write_text(subject, encoding="utf-8")
            assert run(repo, "commit", "--repo", "app", "--by", built, "--built", built, *extra,
                       "--files", "a.txt", "-m", subject) == 0
            return git(repo, "rev-parse", "HEAD").strip()

        def do(self, seat: str, *argv: str, code: int = 0) -> None:
            assert campaign.main(["--root", str(repo.parent), "--repo", "app", *argv, "--seat", seat]) == code

        def hand_over(self, item: str, seat: str, *commits: str) -> None:
            self.do(seat, "add", "--coord", f"NEW:{item}", "--title", item, "--id", item, "--status", "review-needed",
                    "--owner", seat, *(["--commit", *commits] if commits else []))

        def log(self, *argv: str, code: int = 0) -> dict:
            capsys.readouterr()
            assert run(repo, "log", "--repo", "app", *argv, "--json") == code
            out = json.loads(capsys.readouterr().out)
            return {**out, "by": {r["subject"]: r for r in out["commits"]}}

        def text(self, *argv: str) -> str:
            capsys.readouterr()
            run(repo, "log", "--repo", "app", *argv)
            return capsys.readouterr().out

    return Board()


def test_a_review_closed_on_the_board_counts_for_the_commits_it_listed(board):
    sha = board.commit("Parser")
    board.hand_over("parser", "neon", sha[:9])
    row = board.log()["by"]["Parser"]
    assert not row["independent_audit"] and row["waiting_for_review"] == ["parser"]
    assert "waiting for a reader: parser" in board.text()
    board.do("mira", "claim", "parser")
    board.do("mira", "done", "parser")
    row = board.log()["by"]["Parser"]
    assert row["independent_audit"] and row["board_reviews"] == [{"item": "parser", "reviewer": "mira"}]
    assert "Parser" not in board.log("--unaudited")["by"]


def test_a_commit_linked_after_the_review_gets_no_credit(board):
    board.hand_over("parser", "neon", board.commit("Read"))
    board.do("mira", "done", "parser")
    late = board.commit("Slipped in later")
    board.do("neon", "note", "parser", "--commit", late)
    by = board.log()["by"]
    assert by["Read"]["independent_audit"] and not by["Slipped in later"]["independent_audit"]


def test_a_reader_who_names_commits_vouches_for_those_only(board):
    first, second = board.commit("Read"), board.commit("Added while being read")
    board.hand_over("parser", "neon", first, second)
    board.do("mira", "done", "parser", "--commit", first)
    by = board.log()["by"]
    assert by["Read"]["independent_audit"] and not by["Added while being read"]["independent_audit"]


def test_a_review_cannot_clear_a_commit_with_no_recorded_builder(board, repo):
    board.hand_over("old", "neon", git(repo, "rev-parse", "HEAD").strip())
    board.do("mira", "done", "old")
    row = board.log()["by"]["Plain commit"]
    assert row["board_reviews"] and not row["independent_audit"]


def test_one_model_family_never_audits_itself(board):
    board.commit("Trailer says claude-2", "claude", "--audited", "claude-2")
    sha = board.commit("Board says neon-2", "neon")
    board.hand_over("mine", "neon", sha)
    board.do("neon-2", "done", "mine", code=4)
    # The board lets mira's handoff of neon's commit be read by neon-2. The commit record still names the builder.
    sha = board.commit("Handed over by mira", "neon")
    board.hand_over("relay", "mira", sha)
    board.do("neon-2", "done", "relay")
    out = board.log()
    assert not any(r["independent_audit"] for r in out["commits"])
    text = board.text()
    assert "audited: claude-2 (same seat or model family)" in text
    assert "neon-2 read it in relay (not independent)" in text


def test_short_unknown_and_dropped_links_give_no_credit(board):
    sha = board.commit("Parser")
    board.hand_over("short", "neon", sha[:5])
    board.hand_over("unknown", "neon", "0" * 40)
    board.hand_over("dropped", "neon", sha)
    for item in ("short", "unknown"):
        board.do("mira", "done", item)
    board.do("neon", "drop", "dropped", "--why", "no need")
    assert not board.log()["by"]["Parser"]["independent_audit"]


def test_check_covers_the_whole_range_and_fails_closed(board, repo):
    start = git(repo, "rev-parse", "HEAD").strip()
    shas = [board.commit(f"Set {n}") for n in range(23)]
    assert run(repo, "log", "--repo", "app", "--check") == 2  # a limit could hide one
    assert run(repo, "log", "--repo", "app", "--range=--output=x..y") == 2
    assert run(repo, "log", "--repo", "app", "--range", "nowhere..HEAD", "--check") == 2
    out = board.log("--range", f"{start}..HEAD", "--check", code=1)
    assert out["checked"] == out["unaudited"] == 23
    board.hand_over("all", "neon", *shas)
    board.do("mira", "done", "all")
    assert board.log("--range", f"{start}..HEAD", "--unaudited", "--check")["checked"] == 23
    assert board.log("--range", "HEAD..HEAD", "--check")["checked"] == 0


def test_an_unreadable_board_counts_nothing_and_says_so(board, repo):
    sha = board.commit("Parser")
    board.hand_over("parser", "neon", sha)
    board.do("mira", "done", "parser")
    (repo / ".hzm" / "campaign" / "parser.json").write_text("{", encoding="utf-8")
    out = board.log("--range", "HEAD~1..HEAD", "--check", code=1)
    assert out["unaudited"] == 1 and "parser.json" in out["board_error"]


def test_commit_mentions_a_lock_held_by_somebody_else(repo, capsys):
    import matrix_freeze

    for seat, name in (("mira", "a.txt"), ("neon", "b.txt")):
        assert matrix_freeze.main(["--root", str(repo.parent), "freeze", "--seat", seat, "--scope", f"FILE:app/{name}"]) == 0
        (repo / name).write_text("two\n", encoding="utf-8")
    capsys.readouterr()
    assert run(repo, "commit", "--repo", "app", "--by", "claude", "--built", "neon", "--files", "a.txt", "b.txt",
               "-m", "Both") == 0
    out = capsys.readouterr().out
    assert "Check: a.txt is locked by mira until" in out and "b.txt is locked" not in out
