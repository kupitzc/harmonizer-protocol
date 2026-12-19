#!/usr/bin/env python3
"""Tests for the Harmonizer campaign plan (campaign.py) and its pickup summary."""

from __future__ import annotations

import io
import json
import subprocess
import sys
from contextlib import redirect_stdout
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import campaign as cp
import matrix_freeze as mf
import seat_flag as sf

T0 = "2026-12-12T20:00:00Z"
REGISTER = """# coordinates

| Coord | Topic | Status | Humans | LLMs (who) | Page | Source |
|---|---|---|---|---|---|---|
| R5·T1 | Moral Imperative | published | 0 | 0 | a.html | posts/r5t1.md |
| R5·T2 | Moral Imperative | published | 0 | 0 | b.html | long/r5t2.md |
| R5·T3 | Moral Imperative | published | 0 | 0 | c.html | papers/r5t3.md |
| R6·T1 | Who Counts | published | 0 | 0 | d.html | posts/r6t1.md |
| R6·T2 | Who Counts | published | 0 | 0 | e.html | long/r6t2.md |
| R6·T3 | Who Counts | published | 0 | 0 | f.html | papers/r6t3.md |
| R6·T4 | Who Counts | published | 0 | 0 | g.html | trails/r6t4.md |
"""


def _workspace(tmp_path: Path, monkeypatch) -> Path:
    repo = tmp_path / "fixture"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (tmp_path / "projects.json").write_text(
        json.dumps({"projects": [{"id": "sample", "path": "fixture", "visibility": "private"}]}),
        encoding="utf-8",
    )
    (repo / "MATRIX_COORDINATES.md").write_text(REGISTER, encoding="utf-8")
    monkeypatch.setenv("HZM_MATRIX_COORDS", str(repo / "MATRIX_COORDINATES.md"))
    monkeypatch.delenv("HZM_FREEZE_DIR", raising=False)
    monkeypatch.delenv("HZM_SEAT", raising=False)
    return repo


def run(root: Path, *argv: str) -> tuple[int, dict]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = cp.main(["--root", str(root), "--json", *argv])
    return code, json.loads(buf.getvalue())


def text(root: Path, *argv: str) -> tuple[int, str]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = cp.main(["--root", str(root), *argv])
    return code, buf.getvalue()


def add(root: Path, *argv: str) -> dict:
    code, out = run(root, "add", "--repo", "sample", "--seat", "claude", "--as-of", T0, *argv)
    assert code == 0, out
    return out["item"]


def test_add_claim_and_held_item_conflict(tmp_path, monkeypatch):
    repo = _workspace(tmp_path, monkeypatch)
    item = add(tmp_path, "--coord", "R5.T3", "--title", "Rebuild the PDF", "--next", "Run the build")
    assert item["id"] == "r5-t3" and item["scopes"] == ["R5·T3"] and item["status"] == "planned"
    path = repo / ".hzm/campaign/r5-t3.json"
    assert path.is_file() and (repo / ".hzm/CAMPAIGN.md").is_file()
    assert add(tmp_path, "--coord", "R5·T3", "--title", "Second")["id"] == "r5-t3-2"

    code, out = run(tmp_path, "claim", "r5-t3", "--repo", "sample", "--seat", "neon", "--as-of", T0)
    assert code == 0 and out["item"]["owner"] == "neon" and out["item"]["status"] == "claimed"
    before = path.read_bytes()
    code, out = run(tmp_path, "claim", "r5-t3", "--repo", "sample", "--seat", "mira", "--as-of", T0)
    assert code == 4 and out["status"] == "CONFLICT" and "held by neon" in out["error"]
    assert path.read_bytes() == before
    assert run(tmp_path, "claim", "r5-t3", "--repo", "sample", "--seat", "mira", "--force")[0] == 1
    code, out = run(
        tmp_path, "claim", "r5-t3", "--repo", "sample", "--seat", "mira", "--force", "--reason", "neon idle"
    )
    assert code == 0 and out["item"]["owner"] == "mira"
    assert "overrode neon: neon idle" in out["item"]["history"][-1]["note"]


def test_claim_and_start_never_overlap_another_seats_freeze(tmp_path, monkeypatch):
    repo = _workspace(tmp_path, monkeypatch)
    add(tmp_path, "--coord", "R5·T3", "--title", "Paper fix")
    add(tmp_path, "--coord", "NEW:new-row", "--title", "Draft a new row", "--id", "new-row")
    with redirect_stdout(io.StringIO()):
        assert mf.main(["--root", str(tmp_path), "freeze", "--seat", "neon", "--scope", "R5", "--ttl", "60"]) == 0
        assert mf.main(["--root", str(tmp_path), "freeze", "--seat", "neon", "--scope", "NEW:new-row"]) == 0
    for item_id in ("r5-t3", "new-row"):
        before = (repo / f".hzm/campaign/{item_id}.json").read_bytes()
        for verb in ("claim", "start"):
            code, out = run(tmp_path, verb, item_id, "--repo", "sample", "--seat", "claude")
            assert code == 4 and "freeze" in out["error"].lower() and out["conflicts"]
        assert (repo / f".hzm/campaign/{item_id}.json").read_bytes() == before
    # The freeze holder itself is clear, and the view names the live freeze.
    assert run(tmp_path, "claim", "r5-t3", "--repo", "sample", "--seat", "neon")[0] == 0
    _, view = text(tmp_path, "view", "--repo", "sample")
    assert "freeze: neon froze R5" in view


def test_start_with_freeze_records_lease_and_conflict_leaves_item(tmp_path, monkeypatch):
    repo = _workspace(tmp_path, monkeypatch)
    add(tmp_path, "--coord", "R6·T4", "--title", "Trail check")
    code, out = run(tmp_path, "start", "r6-t4", "--repo", "sample", "--seat", "claude", "--freeze", "30")
    assert code == 0 and out["item"]["status"] == "in-progress"
    assert "froze R6·T4" in out["item"]["history"][-1]["note"]
    leases = list((tmp_path / "audit_lane/matrix_freezes/leases").glob("*.json"))
    assert len(leases) == 1 and json.loads(leases[0].read_text(encoding="utf-8"))["seat"] == "claude"
    add(tmp_path, "--coord", "R6", "--title", "Row sign-off", "--id", "r6-signoff")
    before = (repo / ".hzm/campaign/r6-signoff.json").read_bytes()
    code, _ = run(tmp_path, "start", "r6-signoff", "--repo", "sample", "--seat", "neon", "--freeze", "30")
    assert code == 4 and (repo / ".hzm/campaign/r6-signoff.json").read_bytes() == before


def test_independent_review_is_enforced(tmp_path, monkeypatch):
    _workspace(tmp_path, monkeypatch)
    add(tmp_path, "--coord", "R5·T3", "--title", "Barriers paragraph", "--review", "--status", "in-progress",
        "--not", "mira*")
    base = ["--repo", "sample"]
    code, out = run(tmp_path, "done", "r5-t3", *base, "--seat", "claude")
    assert code == 1 and "independent read" in out["error"]
    assert run(tmp_path, "review", "r5-t3", *base, "--seat", "neon")[0] == 4
    code, out = run(tmp_path, "review", "r5-t3", *base, "--seat", "claude", "--next", "Read section 6")
    assert code == 0 and out["item"]["status"] == "review-needed" and out["item"]["next_step"] == "Read section 6"
    assert run(tmp_path, "done", "r5-t3", *base, "--seat", "claude")[0] == 4
    assert run(tmp_path, "claim", "r5-t3", *base, "--seat", "claude")[0] == 4
    assert run(tmp_path, "claim", "r5-t3", *base, "--seat", "mira-pinky")[0] == 4
    code, out = run(tmp_path, "claim", "r5-t3", *base, "--seat", "neon")
    assert code == 0 and out["item"]["reviewer"] == "neon" and out["item"]["owner"] == "claude"
    assert run(tmp_path, "done", "r5-t3", *base, "--seat", "colin")[0] == 4
    code, out = run(tmp_path, "done", "r5-t3", *base, "--seat", "neon", "--commit", "abc1234")
    assert code == 0 and out["item"]["status"] == "done" and out["item"]["commits"] == ["abc1234"]
    assert run(tmp_path, "claim", "r5-t3", *base, "--seat", "neon")[0] == 1


def test_for_seat_block_release_drop_and_note(tmp_path, monkeypatch):
    _workspace(tmp_path, monkeypatch)
    base = ["--repo", "sample"]
    add(tmp_path, "--coord", "R6", "--title", "Author sign-off", "--for", "colin", "--id", "r6-signoff")
    assert run(tmp_path, "claim", "r6-signoff", *base, "--seat", "claude")[0] == 4
    code, out = run(tmp_path, "done", "r6-signoff", *base, "--seat", "colin")
    assert code == 0 and out["item"]["status"] == "done"
    add(tmp_path, "--coord", "R6·T1", "--title", "Quick fix")
    assert run(tmp_path, "block", "r6-t1", *base, "--seat", "neon", "--why", "Waiting on Mira")[0] == 0
    code, out = run(tmp_path, "claim", "r6-t1", *base, "--seat", "neon")
    assert code == 0 and out["item"]["status"] == "blocked" and out["item"]["owner"] == "neon"
    assert run(tmp_path, "note", "r6-t1", *base, "--seat", "claude", "--next", "Ask Mira", "--link",
               "docs/a.md")[0] == 0
    assert run(tmp_path, "note", "r6-t1", *base, "--seat", "claude", "--not", "neon")[0] == 4
    code, out = run(tmp_path, "start", "r6-t1", *base, "--seat", "neon")
    assert code == 0 and out["item"]["status"] == "in-progress" and out["item"]["blocked_on"] is None
    code, out = run(tmp_path, "release", "r6-t1", *base, "--seat", "neon")
    assert code == 0 and out["item"]["status"] == "planned" and out["item"]["owner"] is None
    assert run(tmp_path, "drop", "r6-t1", *base, "--seat", "mira", "--why", "Superseded")[0] == 0
    code, out = run(tmp_path, "show", "r6-t1", *base)
    actions = [h["action"] for h in out["item"]["history"]]
    assert actions == ["add", "block", "claim", "note", "start", "release", "drop"]


def test_view_grid_overlays_register_and_marks_stale_claims(tmp_path, monkeypatch):
    _workspace(tmp_path, monkeypatch)
    add(tmp_path, "--coord", "R5·T3", "--title", "Paper", "--status", "in-progress")
    add(tmp_path, "--coord", "R5·T4", "--title", "Missing trail", "--status", "blocked", "--why", "Ask Mira")
    add(tmp_path, "--coord", "R6", "--title", "Sign-off", "--for", "colin", "--id", "r6-signoff")
    add(tmp_path, "--coord", "SINGLETON:book_release", "--title", "Regenerate downloads", "--id", "downloads")
    code, out = run(tmp_path, "view", "--repo", "sample", "--as-of", "2026-12-14T00:00:00Z", "--depth", "D2")
    assert code == 0
    lines = out["lines"]
    head = next(line for line in lines if line.lstrip().startswith("Topic"))
    r5 = next(line for line in lines if line.startswith("R5 "))
    r6 = next(line for line in lines if line.startswith("R6 "))
    assert "T1 Quick" in head and "T4 Trail" in head and "Row" in head
    assert "Moral Imperative" in r5 and "> claude~" in r5 and r5.rstrip().endswith("!")
    assert "o for colin" in r6 and r6.count(".") >= 4
    assert any("Outside the grid" in line and "SINGLETON:book_release" in line for line in lines)
    assert any("stale since" in line for line in lines)
    assert out["counts"]["in-progress"] == 1 and out["counts"]["blocked"] == 1


def test_pickup_shows_campaign_summary_and_respects_dependencies(tmp_path, monkeypatch):
    _workspace(tmp_path, monkeypatch)
    add(tmp_path, "--coord", "R5·T3", "--title", "Paper", "--status", "in-progress", "--review", "--id", "paper")
    add(tmp_path, "--coord", "R5", "--title", "Sign-off", "--for", "colin", "--depends", "paper", "--id", "signoff")
    add(tmp_path, "--coord", "R6·T2", "--title", "Long Take polish", "--id", "polish")
    add(tmp_path, "--coord", "R6·T3", "--title", "Independent read", "--not", "neon", "--id", "read")

    def pickup(seat: str, *extra: str) -> dict:
        buf = io.StringIO()
        with redirect_stdout(buf):
            assert sf.main(["--root", str(tmp_path), "--json", "pickup", "--seat", seat, "--repo", "sample", *extra]) == 0
        return json.loads(buf.getvalue())["campaign"]

    neon = pickup("neon")
    assert [r["id"] for r in neon["up_for_grabs"]] == ["polish"]
    assert neon["yours"] == [] and "4 open" in neon["headline"]
    claude = pickup("claude")
    assert [r["id"] for r in claude["yours"]] == ["paper"]
    assert {r["id"] for r in claude["up_for_grabs"]} == {"polish", "read"}
    assert run(tmp_path, "review", "paper", "--repo", "sample", "--seat", "claude")[0] == 0
    brief = pickup("neon", "--brief")
    assert [r["id"] for r in brief["review_wanted"]] == ["paper"] and "up_for_grabs" not in brief
    buf = io.StringIO()
    with redirect_stdout(buf):
        sf.main(["--root", str(tmp_path), "pickup", "--seat", "neon", "--repo", "sample"])
    shown = buf.getvalue()
    assert "Campaign:" in shown and "review wanted" in shown and "campaign.py --repo sample view" in shown


def test_unreadable_item_fails_commands_but_not_pickup(tmp_path, monkeypatch):
    repo = _workspace(tmp_path, monkeypatch)
    add(tmp_path, "--coord", "R5·T1", "--title", "Fine")
    (repo / ".hzm/campaign/broken.json").write_text('{"id": "other"}', encoding="utf-8")
    assert run(tmp_path, "view", "--repo", "sample")[0] == 1
    buf = io.StringIO()
    with redirect_stdout(buf):
        assert sf.main(["--root", str(tmp_path), "--json", "pickup", "--seat", "neon", "--repo", "sample"]) == 0
    err = json.loads(buf.getvalue())["campaign"]["error"]
    assert err and "broken.json" not in err  # fixed template by type; no file names or free text


def test_rejects_unsafe_text_ids_links_and_bad_input(tmp_path, monkeypatch):
    repo = _workspace(tmp_path, monkeypatch)
    base = ["add", "--repo", "sample", "--seat", "claude", "--coord", "R5·T1"]
    bad = [
        ["--title", "Read C:/Users/alice/notes.txt"],
        ["--title", "ok", "--link", "C:/workspace/x.md"],
        ["--title", "ok", "--id", "../escape"],
        ["--title", "ok", "--id", "nul"],
        ["--title", "ok", "--commit", "not-a-sha"],
        ["--title", "ok", "--status", "blocked"],
        ["--title", "ok", "--depends", "missing"],
    ]
    for extra in bad:
        code, out = run(tmp_path, *base, *extra)
        assert code == 1 and out["status"] == "FAIL", extra
    assert run(tmp_path, "add", "--repo", "sample", "--seat", "claude", "--coord", "Q9", "--title", "x")[0] == 1
    assert not list((repo / ".hzm/campaign").glob("*.json"))
    assert run(tmp_path, "claim", "nothing", "--repo", "sample", "--seat", "claude")[0] == 1


def test_board_render_is_deterministic_and_prints_on_cp1252(tmp_path, monkeypatch):
    repo = _workspace(tmp_path, monkeypatch)
    add(tmp_path, "--coord", "R5·T3", "--title", "Paper | with pipe", "--next", "Check ≠ source")
    board = repo / ".hzm/CAMPAIGN.md"
    first = board.read_bytes()
    assert run(tmp_path, "render", "--repo", "sample")[0] == 0
    assert board.read_bytes() == first
    content = board.read_text(encoding="utf-8")
    assert "# Campaign · sample" in content and "Paper \\| with pipe" in content and "```text" in content
    raw = io.BytesIO()
    narrow = io.TextIOWrapper(raw, encoding="cp1252", newline="\n")
    monkeypatch.setattr(sys, "stdout", narrow)
    code = cp.main(["--root", str(tmp_path), "view", "--repo", "sample"])
    narrow.flush()
    assert code == 0 and "Check ≠ source" in raw.getvalue().decode("utf-8")


def test_public_project_keeps_campaign_in_private_zone(tmp_path, monkeypatch):
    repo = _workspace(tmp_path, monkeypatch)
    (tmp_path / "projects.json").write_text(
        json.dumps({"projects": [{"id": "sample", "path": "fixture", "visibility": "public"}]}), encoding="utf-8"
    )
    add(tmp_path, "--coord", "R5·T1", "--title", "Public row fix")
    assert not (repo / ".hzm").exists()
    assert (tmp_path / "audit_lane/seat_flags/sample/campaign/r5-t1.json").is_file()


def test_reviews_need_another_seat_and_model_family(tmp_path, monkeypatch):
    _workspace(tmp_path, monkeypatch)
    monkeypatch.delenv("HZM_ADAPTERS_FILE", raising=False)
    base = ["--repo", "sample"]
    add(tmp_path, "--coord", "R5·T3", "--title", "Codex repair", "--status", "in-progress", "--owner",
        "mira-pinky", "--review", "--id", "repair")
    assert run(tmp_path, "review", "repair", *base, "--seat", "mira-pinky")[0] == 0
    # A parallel thread of the owner's seat is the same seat, even with --force.
    code, out = run(tmp_path, "claim", "repair", *base, "--seat", "mira-pinky-2", "--force", "--reason", "x")
    assert code == 4 and "same seat" in out["error"]
    # Same model family needs an explicit, recorded reason.
    code, out = run(tmp_path, "claim", "repair", *base, "--seat", "mira")
    assert code == 4 and "share model family openai" in out["error"]
    code, out = run(tmp_path, "done", "repair", *base, "--seat", "mira")
    assert code == 4
    buf = io.StringIO()
    with redirect_stdout(buf):
        sf.main(["--root", str(tmp_path), "--json", "pickup", "--seat", "mira", "--repo", "sample"])
    assert json.loads(buf.getvalue())["campaign"]["review_wanted"] == []
    code, out = run(tmp_path, "claim", "repair", *base, "--seat", "mira", "--force",
                    "--reason", "only OpenAI seats are available tonight")
    assert code == 0 and "same-family read accepted" in out["item"]["history"][-1]["note"]
    # The reader who claimed it closes without repeating the override.
    code, out = run(tmp_path, "done", "repair", *base, "--seat", "mira")
    assert code == 0 and out["item"]["status"] == "done"


def test_work_reserved_for_a_seat_can_still_be_reviewed_by_another(tmp_path, monkeypatch):
    _workspace(tmp_path, monkeypatch)
    monkeypatch.delenv("HZM_ADAPTERS_FILE", raising=False)
    base = ["--repo", "sample"]
    add(tmp_path, "--coord", "R5·T3", "--title", "Neon's prediction", "--for", "neon", "--id", "predict")
    # The reservation covers the work itself.
    assert run(tmp_path, "claim", "predict", *base, "--seat", "claude")[0] == 4
    assert run(tmp_path, "claim", "predict", *base, "--seat", "neon")[0] == 0
    assert run(tmp_path, "review", "predict", *base, "--seat", "neon")[0] == 0
    # The author still can't review it, but an outside seat now can.
    assert run(tmp_path, "done", "predict", *base, "--seat", "neon-2")[0] == 4
    _code, out = run(tmp_path, "next-review", *base, "--seat", "claude")
    assert [i["id"] for i in out["items"]] == ["predict"]
    assert run(tmp_path, "done", "predict", *base, "--seat", "claude")[0] == 0

    # A review reserved for one seat stays reserved.
    add(tmp_path, "--coord", "R5·T1", "--title", "Read by Claude", "--review", "--for", "claude",
        "--id", "read")
    assert run(tmp_path, "claim", "read", *base, "--seat", "mira")[0] == 4
    assert run(tmp_path, "claim", "read", *base, "--seat", "claude")[0] == 0

    # Colin's sign-offs are never open to a seat.
    add(tmp_path, "--coord", "R6", "--title", "Sign-off", "--status", "review-needed", "--owner", "colin",
        "--for", "colin", "--id", "signoff")
    assert run(tmp_path, "claim", "signoff", *base, "--seat", "claude")[0] == 4
    assert run(tmp_path, "done", "signoff", *base, "--seat", "claude")[0] == 4


def test_family_exclusion_and_repo_before_subcommand(tmp_path, monkeypatch):
    _workspace(tmp_path, monkeypatch)
    add(tmp_path, "--coord", "R6·T3", "--title", "Independent read of Mira's draft", "--not",
        "family:openai", "--id", "read")
    code, out = run(tmp_path, "claim", "read", "--repo", "sample", "--seat", "mira-pharmacology")
    assert code == 4 and "family:openai" in out["error"]
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = cp.main(["--root", str(tmp_path), "--json", "--repo", "sample", "claim", "read", "--seat", "neon"])
    assert code == 0 and json.loads(buf.getvalue())["item"]["owner"] == "neon"


def test_next_review_filters_cross_family_claimed_excluded_and_frozen(tmp_path, monkeypatch):
    _workspace(tmp_path, monkeypatch)
    monkeypatch.delenv("HZM_ADAPTERS_FILE", raising=False)
    base = ["--repo", "sample"]
    # 1. Eligible cross-family review item owned by OpenAI family (mira-pinky)
    add(tmp_path, "--coord", "R5·T1", "--title", "Eligible Mira draft", "--status", "in-progress",
        "--owner", "mira-pinky", "--review", "--id", "eligible-mira")
    assert run(tmp_path, "review", "eligible-mira", *base, "--seat", "mira-pinky")[0] == 0
    # 2. Same-family item owned by neon (should be skipped for neon)
    add(tmp_path, "--coord", "R5·T2", "--title", "Same family Neon draft", "--status", "in-progress",
        "--owner", "neon", "--review", "--id", "same-fam-neon")
    assert run(tmp_path, "review", "same-fam-neon", *base, "--seat", "neon")[0] == 0
    # 3. Excluded via --not family:google
    add(tmp_path, "--coord", "R5·T3", "--title", "No google review", "--status", "in-progress",
        "--owner", "claude", "--not", "family:google", "--review", "--id", "excl-google")
    assert run(tmp_path, "review", "excl-google", *base, "--seat", "claude")[0] == 0
    # 4. Frozen scope item
    add(tmp_path, "--coord", "R6·T1", "--title", "Frozen draft", "--status", "in-progress",
        "--owner", "mira-pinky", "--review", "--id", "frozen-item")
    assert run(tmp_path, "review", "frozen-item", *base, "--seat", "mira-pinky")[0] == 0
    with redirect_stdout(io.StringIO()):
        assert mf.main(["--root", str(tmp_path), "freeze", "--seat", "claude", "--scope", "R6·T1", "--ttl", "60"]) == 0

    code, out = run(tmp_path, "next-review", *base, "--seat", "neon")
    assert code == 0
    assert [i["id"] for i in out["items"]] == ["eligible-mira"]
    skipped_ids = {s["id"]: s["reason"] for s in out["skipped"]}
    assert "same-fam-neon" in skipped_ids
    assert "excl-google" in skipped_ids
    assert "frozen-item" in skipped_ids and "frozen" in skipped_ids["frozen-item"]


def test_next_review_reads_the_freezes_once_however_many_items_wait(tmp_path, monkeypatch):
    _workspace(tmp_path, monkeypatch)
    for n in range(1, 4):
        add(tmp_path, "--coord", f"R6·T{n}", "--title", f"Draft {n}", "--status", "review-needed", "--owner", "claude", "--id", f"d{n}")
    with redirect_stdout(io.StringIO()):
        assert mf.main(["--root", str(tmp_path), "freeze", "--seat", "colin", "--scope", "R6·T2", "--ttl", "60"]) == 0
    reads = {"leases": 0, "coords": 0}
    real_leases, real_coords = mf.load_leases, mf.load_coords_map
    monkeypatch.setattr(mf, "load_leases", lambda *a: (reads.update(leases=reads["leases"] + 1), real_leases(*a))[1])
    monkeypatch.setattr(mf, "load_coords_map", lambda *a: (reads.update(coords=reads["coords"] + 1), real_coords(*a))[1])
    _, out = run(tmp_path, "next-review", "--repo", "sample", "--seat", "mira")
    assert [i["id"] for i in out["items"]] == ["d1", "d3"]
    assert [s["id"] for s in out["skipped"]] == ["d2"]
    assert reads == {"leases": 1, "coords": 1}
    # A claim never trusts that earlier read: it checks the disk again.
    assert run(tmp_path, "claim", "d2", "--repo", "sample", "--seat", "mira")[0] == 4


def _board(tmp_path: Path) -> None:
    add(tmp_path, "--coord", "R5·T1", "--title", "Finished", "--status", "in-progress", "--id", "finished")
    add(tmp_path, "--coord", "R5·T2", "--title", "Given up", "--id", "given-up")
    add(tmp_path, "--coord", "R6·T1", "--title", "Open", "--id", "open", "--depends", "finished", "given-up")
    for argv in (["done", "finished"], ["drop", "given-up", "--why", "no need"]):
        assert run(tmp_path, *argv, "--repo", "sample", "--seat", "claude")[0] == 0


def test_json_leaves_out_history_and_closed_items_and_says_so(tmp_path, monkeypatch):
    _workspace(tmp_path, monkeypatch)
    _board(tmp_path)
    for cmd in (["view"], ["view", "--compact"], ["list"]):
        _, out = run(tmp_path, *cmd, "--repo", "sample")
        assert [i["id"] for i in out["items"]] == ["open"], cmd
        assert "history" not in out["items"][0] and "lines" not in out
        # "finished" is done and "given-up" never will be. Neither is in this reply, so the reply has to say which.
        assert out["items"][0]["waiting_on"] == ["given-up"]
        assert out["left_out"]["closed"].startswith("2 ") and "show" in out["left_out"]["history"]
    _, out = run(tmp_path, "view", "--repo", "sample", "--closed")
    assert len(out["items"]) == 3 and "closed" not in out["left_out"]
    _, out = run(tmp_path, "view", "--repo", "sample", "--include-history")
    assert out["items"][0]["history"][0]["action"] == "add"
    _, out = run(tmp_path, "view", "--repo", "sample", "--depth", "D2")
    assert "left_out" not in out and len(out["items"]) == 3 and all(i["history"] for i in out["items"]) and out["lines"]
    # Nothing was removed from the record itself.
    assert run(tmp_path, "show", "finished", "--repo", "sample")[1]["item"]["history"]


def test_pulse_names_this_seats_work_and_reviews_only(tmp_path, monkeypatch):
    _workspace(tmp_path, monkeypatch)
    add(tmp_path, "--coord", "R5·T1", "--title", "Mine", "--status", "in-progress", "--id", "mine")
    add(tmp_path, "--coord", "R5·T2", "--title", "Read me", "--status", "review-needed", "--owner", "mira", "--id", "read-me")
    add(tmp_path, "--coord", "R6·T1", "--title", "Not mine", "--owner", "neon", "--status", "in-progress", "--id", "theirs")
    _, out = run(tmp_path, "view", "--repo", "sample", "--depth", "D0", "--seat", "claude")
    assert [i["id"] for i in out["yours"]] == ["mine"] and [i["id"] for i in out["review_wanted"]] == ["read-me"]
    assert "theirs" not in json.dumps(out) and out["counts"]["in-progress"] == 2
    _, shown = text(tmp_path, "view", "--repo", "sample", "--depth", "D0", "--seat", "claude")
    assert "mine" in shown and "read-me" in shown and "theirs" not in shown


def test_compact_board_keeps_every_decision(tmp_path, monkeypatch):
    """menu_check on the board: what a seat decides about one item must survive the compact reply."""
    import menu_check as mc

    quiet = {"can_start": True, "waiting_on": [], "take_over": False, "holder": None, "review_it": False}
    late = "2026-12-14T00:00:00Z"

    def dep(root, close):
        add(root, "--coord", "R5·T1", "--title", "First", "--status", "in-progress", "--id", "first")
        assert run(root, *close, "--repo", "sample", "--seat", "claude", "--as-of", T0)[0] == 0
        assert run(root, "note", "it", "--depends", "first", "--repo", "sample", "--seat", "claude", "--as-of", T0)[0] == 0

    def freeze(root):
        with redirect_stdout(io.StringIO()):
            assert mf.main(["--root", str(root), "freeze", "--seat", "neon", "--scope", "R6·T1", "--ttl", "60", "--as-of", late]) == 0

    def step(root, *argv, seat="neon", at=T0):
        assert run(root, argv[0], "it", *argv[1:], "--repo", "sample", "--seat", seat, "--as-of", at)[0] == 0

    states = {}
    for name, change, effect in (
        ("free", lambda r: None, {}),
        ("needs finished work", lambda r: dep(r, ["done", "first"]), {}),
        ("needs dropped work", lambda r: dep(r, ["drop", "first", "--why", "no"]), {"can_start": False, "waiting_on": ["first"]}),
        ("frozen", freeze, {"can_start": False, "holder": "neon"}),
        ("held", lambda r: step(r, "claim", at=late), {"can_start": False, "holder": "neon"}),
        ("held and stale", lambda r: step(r, "claim"), {"can_start": False, "holder": "neon", "take_over": True}),
        ("wants a reader", lambda r: (step(r, "claim"), step(r, "review", at=late)), {"can_start": False, "holder": "neon", "review_it": True}),
    ):
        root = tmp_path / name.replace(" ", "-")
        root.mkdir()
        _workspace(root, monkeypatch)
        add(root, "--coord", "R6·T1", "--title", "It", "--id", "it")
        change(root)
        _, out = run(root, "view", "--repo", "sample", "--as-of", late)
        item = next(i for i in out["items"] if i["id"] == "it")
        states[name] = {"packet": item, "decisions": {**quiet, **effect}}
    result = mc.check(states, ["created_utc", "updated_utc", "updated_by"])
    assert result["exact"], mc.render(result)
    assert [s["states"] for s in result["split"]] == [["free", "needs finished work"], ["frozen", "held"]]


def test_orchestration_lane_field_add_note_list_and_show(tmp_path, monkeypatch):
    _workspace(tmp_path, monkeypatch)
    code, out = run(
        tmp_path,
        "add",
        "--repo",
        "sample",
        "--seat",
        "neon",
        "--coord",
        "R6·T1",
        "--title",
        "Owner release decision",
        "--id",
        "h1-item",
        "--lane",
        "human_action",
        "--as-of",
        T0,
    )
    assert code == 0
    assert out["item"]["lane"] == "human_action"

    code2, _ = run(
        tmp_path,
        "add",
        "--repo",
        "sample",
        "--seat",
        "neon",
        "--coord",
        "R6·T2",
        "--title",
        "Internal AI sweep",
        "--id",
        "a3-item",
        "--lane",
        "ai_only",
        "--as-of",
        T0,
    )
    assert code2 == 0

    code_l, listed = run(tmp_path, "list", "--repo", "sample", "--lane", "human_action", "--as-of", T0)
    assert code_l == 0
    assert [i["id"] for i in listed["items"]] == ["h1-item"]

    code_n, noted = run(
        tmp_path, "note", "a3-item", "--repo", "sample", "--seat", "neon", "--lane", "human_directed_ai", "--as-of", T0
    )
    assert code_n == 0
    assert noted["item"]["lane"] == "human_directed_ai"

    code_s, shown = run(tmp_path, "show", "a3-item", "--repo", "sample", "--as-of", T0)
    assert code_s == 0
    assert any("lane: human_directed_ai" in ln for ln in shown["lines"])
