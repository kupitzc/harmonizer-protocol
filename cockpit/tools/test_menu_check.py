#!/usr/bin/env python3
"""Tests for menu_check.py, and an acceptance test for seat start-up packets.

The expected decisions below are written from what each change means, never from the pickup code. Run the report with
    python -B cockpit/tools/test_menu_check.py [PICKUP ARGS, default --brief]
"""

from __future__ import annotations

import io
import json
import shutil
import subprocess
import sys
from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import pytest

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import campaign
import matrix_freeze
import menu_check as mc
import seat_bus
import seat_flag

# --- The checker itself -------------------------------------------------------------------------------------------


def _states(**rows: tuple[dict, dict]) -> dict:
    return {name: {"packet": p, "decisions": d} for name, (p, d) in rows.items()}


def test_a_packet_that_hides_a_decision_is_not_exact() -> None:
    r = mc.check(_states(free=({"n": 1}, {"edit": True}), locked=({"n": 1}, {"edit": False})))
    assert not r["exact"]
    assert r["merged"] == [{"states": ["free", "locked"], "lost": ["edit"]}]


def test_needless_detail_is_exact_but_not_coarsest() -> None:
    r = mc.check(_states(a=({"mood": "x"}, {"edit": True}), b=({"mood": "y"}, {"edit": True})))
    assert r["exact"] and not r["coarsest"]


def test_pins_are_ignored_at_every_depth() -> None:
    s = _states(a=({"head": 1, "in": [{"head": 2}]}, {"edit": True}), b=({"head": 3, "in": [{"head": 4}]}, {"edit": True}))
    assert not mc.check(s)["coarsest"]
    assert mc.check(s, pins=["head"])["coarsest"]


def test_unused_fields_are_named_one_at_a_time() -> None:
    r = mc.check(_states(a=({"lock": 1, "copy": 1, "tip": 0}, {"edit": True}), b=({"lock": 2, "copy": 2, "tip": 0}, {"edit": False})))
    assert r["unused_fields"] == ["copy", "lock", "tip"]  # either of the first two may go, not both


def test_a_bigger_menu_never_needs_a_smaller_packet() -> None:
    """Menu refinement: what is exact for the big menu stays exact for any part of it."""
    big = _states(a=({"x": 0}, {"p": 0, "q": 0}), b=({"x": 1}, {"p": 0, "q": 1}), c=({"x": 2}, {"p": 1, "q": 1}))
    small = {n: {"packet": s["packet"], "decisions": {"p": s["decisions"]["p"]}} for n, s in big.items()}
    r_big, r_small = mc.check(big), mc.check(small)
    assert r_big["coarsest"] and r_small["exact"] and not r_small["coarsest"]
    assert r_small["distinct_decisions"] <= r_big["distinct_decisions"]


@pytest.mark.parametrize("states", [
    {}, _states(a=({}, {"p": 1})), _states(a=({}, {}), b=({}, {})), _states(a=({}, {"p": 1}), b=({}, {"q": 1})),
])
def test_bad_menus_are_refused(states: dict) -> None:
    with pytest.raises(ValueError):
        mc.check(states)


def test_command_line_exit_codes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    f = tmp_path / "cases.json"
    f.write_text(json.dumps({"states": _states(a=({"t": 1}, {"e": 1}), b=({"t": 2}, {"e": 1}))}), encoding="utf-8")
    assert mc.main(["check", str(f)]) == 1
    assert mc.main(["check", str(f), "--allow-split"]) == 0
    assert mc.main(["check", str(f), "--pin", "t"]) == 0
    assert mc.main(["check", str(tmp_path / "missing.json")]) == 2
    capsys.readouterr()


# --- A small workspace with one change at a time -------------------------------------------------------------------

SEAT, REPO = "claude", "demo"
QUIET = {
    "can_edit_alpha": True, "read_first": 0, "can_review": [], "resume_my_run": False,
    "new_commits": False, "reread_delta": False, "working_now": [], "blocked_peer": [], "my_item": [],
}


def _call(tool, root: Path, *argv: str) -> dict:
    out = io.StringIO()
    with redirect_stdout(out), redirect_stderr(io.StringIO()):
        code = tool.main([*argv, "--root", str(root), "--json"] if tool is not seat_flag else ["--root", str(root), "--json", *argv])
    if code:
        raise RuntimeError(f"{tool.__name__} {' '.join(argv)} failed: {out.getvalue()[:400]}")
    return json.loads(out.getvalue())


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def _commit(root: Path) -> None:
    (root / REPO / "note.txt").write_text("new\n", encoding="utf-8")
    _git(root / REPO, "add", "note.txt")
    _git(root / REPO, "commit", "-q", "-m", "more")


def _freeze(root: Path, seat: str, scope: str, *extra: str) -> None:
    out = io.StringIO()
    with redirect_stdout(out), redirect_stderr(out):
        assert matrix_freeze.main(["--root", str(root), "freeze", "--seat", seat, "--scope", scope, *extra]) == 0, out.getvalue()


def _send(root: Path, to: str, kind: str = "handoff") -> dict:
    return _call(seat_bus, root, "send", "--repo", REPO, "--from", "neon", "--to", to, "--kind", kind, "--subject", "Look at this", "--body", "text")


def _item(root: Path, name: str, owner: str, coord: str = "NEW:proof") -> None:
    _call(campaign, root, "add", "--repo", REPO, "--seat", owner, "--owner", owner, "--coord", coord, "--title", name, "--id", name,
          "--status", "review-needed", "--review")


def _start(root: Path, seat: str, task: str) -> str:
    return _call(seat_flag, root, "start", "--seat", seat, "--repo", REPO, "--task", task)["flag"]["run_id"]


def _block(root: Path, seat: str) -> None:
    run = _start(root, seat, "stuck job")
    _call(seat_flag, root, "stop", "--seat", seat, "--repo", REPO, "--run-id", run, "--blocked", "--open", "needs a key", "--knows", "stuck",
          "--last-action", "asked")


CHANGES: dict[str, tuple[Callable[[Path], object], dict]] = {
    # Each of these calls for a different decision.
    "peer locked alpha": (lambda r: _freeze(r, "neon", "NEW:alpha"), {"can_edit_alpha": False}),
    "message for me": (lambda r: _send(r, SEAT), {"read_first": 1}),
    "two messages for me": (lambda r: (_send(r, SEAT), _send(r, SEAT)), {"read_first": 2}),
    "review I can do": (lambda r: _item(r, "peer-proof", "neon"), {"can_review": ["peer-proof"]}),
    "my run is open": (lambda r: _start(r, SEAT, "half done"), {"resume_my_run": True}),
    "new commit": (_commit, {"new_commits": True}),
    "delta changed": (lambda r: (r / REPO / ".hzm" / "PROJECT_DELTA.md").write_text("# Delta\n\nNew rule.\n", encoding="utf-8"), {"reread_delta": True}),
    "peer working": (lambda r: _start(r, "neon", "parser"), {"working_now": ["neon"]}),
    "peer blocked": (lambda r: _block(r, "neon"), {"blocked_peer": ["neon"]}),
    "item reserved for me": (
        lambda r: _call(campaign, r, "add", "--repo", REPO, "--seat", "neon", "--coord", "NEW:yours", "--title", "yours", "--id", "yours", "--for", SEAT),
        {"my_item": ["yours"]}),
    # None of these changes what I should do, so the packet should not change either.
    "lock has expired": (lambda r: _freeze(r, "neon", "NEW:alpha", "--ttl", "5", "--as-of", "2026-01-01T00:00:00Z"), {}),
    "message for someone else": (lambda r: _send(r, "mira"), {}),
    "review of my own work": (lambda r: _item(r, "my-proof", SEAT), {}),
}


def build(base: Path, root: Path) -> None:
    repo = base / REPO
    (repo / ".hzm").mkdir(parents=True)
    (repo / ".hzm" / "PROJECT_DELTA.md").write_text("# Delta\n\nNothing pending.\n", encoding="utf-8")
    (repo / "README.md").write_text("demo\n", encoding="utf-8")
    (base / "projects.json").write_text(
        json.dumps({"projects": [{"id": REPO, "path": REPO, "visibility": "private"}]}), encoding="utf-8")
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True, capture_output=True)
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Tester")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-q", "-m", "first")
    for seat in (SEAT, "neon"):
        run = _start(base, seat, "setup")
        _call(seat_flag, base, "stop", "--seat", seat, "--repo", REPO, "--run-id", run, "--knows", "ready", "--last-action", "setup")
    del root


# Fields that trace where a packet came from. They move when no decision does.
PINS = ["approx_tokens", "live_head", "project_delta_path", "delta_sha256", "updated_utc", "repo_head", "run_id", "started_utc",
        "created_utc", "expires_utc", "message_id", "id_utc", "sent_utc", "generated_utc", "packet_sha256", "sha256", "alloc"]


def collect(tmp: Path, args: list[str]) -> dict[str, dict]:
    """The packet for every state, next to the decisions that state calls for."""
    base = tmp / "base"
    base.mkdir()
    build(base, base)
    out = {}
    for i, (name, (change, effect)) in enumerate({"quiet": (lambda r: None, {}), **CHANGES}.items()):
        root = tmp / f"s{i}"
        shutil.copytree(base, root)
        change(root)
        packet = _call(seat_flag, root, "pickup", "--seat", SEAT, "--repo", REPO, *args)
        text = json.dumps(packet).replace(json.dumps(str(root))[1:-1], "ROOT")
        out[name] = {"packet": json.loads(text), "decisions": {**QUIET, **effect}}
    return out


def supported(args: list[str]) -> bool:
    with redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
        try:
            seat_flag.build_parser().parse_args(["pickup", "--seat", SEAT, "--repo", REPO, *args])
        except SystemExit:
            return False
    return True


@pytest.mark.parametrize("args", [["--brief"], ["--packet"]], ids=["brief", "packet"])
def test_start_up_packet_keeps_every_decision(tmp_path: Path, args: list[str]) -> None:
    if not supported(args):
        pytest.skip(f"seat_flag.py pickup has no {args[0]} yet")
    result = mc.check(collect(tmp_path, args), PINS)
    assert result["exact"], mc.render(result)


if __name__ == "__main__":
    import tempfile

    with tempfile.TemporaryDirectory() as d:
        states = collect(Path(d), sys.argv[1:] or ["--brief"])
    print(mc.render(mc.check(states, PINS)))
