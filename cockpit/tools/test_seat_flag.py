#!/usr/bin/env python3
"""Unit tests for Harmonizer seat knowledge flags & PROJECT_DELTA pickup (seat_flag.py)."""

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

import seat_flag as sf


def _run(root: Path, argv: list[str]) -> tuple[int, dict]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = sf.main(["--root", str(root), "--json", *argv])
    return code, json.loads(buf.getvalue())


def _init_git(repo: Path) -> str:
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Tester"], check=True)
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "initial"], check=True)
    return subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "--short", "HEAD"], text=True
    ).strip()


def test_private_in_repo_and_public_zone_firewall(tmp_path: Path) -> None:
    priv = tmp_path / "priv_repo"
    pub = tmp_path / "pub_repo"
    priv.mkdir()
    pub.mkdir()
    h1 = _init_git(priv)
    _init_git(pub)

    (tmp_path / "projects.json").write_text(
        json.dumps(
            {
                "projects": [
                    {"id": "priv-repo", "path": "priv_repo", "visibility": "private"},
                    {"id": "pub-repo", "path": "pub_repo", "visibility": "public"},
                ]
            }
        ),
        encoding="utf-8",
    )

    # Private repo plants inside <repo>/.hzm/seats/<seat>.json
    c1, p1 = _run(
        tmp_path,
        [
            "plant",
            "--seat",
            "neon",
            "--repo",
            "priv-repo",
            "--knows",
            "synced to initial",
            "--last-action",
            "init",
        ],
    )
    assert c1 == 0
    assert p1["flag"]["placement"] == "in_repo"
    assert p1["flag"]["repo_head"] == h1
    assert (priv / ".hzm" / "seats" / "neon.json").is_file()

    # Public repo MUST NOT write inside pub_repo; goes to audit_lane/seat_flags/pub-repo/
    c2, p2 = _run(
        tmp_path,
        [
            "plant",
            "--seat",
            "neon",
            "--repo",
            "pub-repo",
            "--knows",
            "checked public site",
        ],
    )
    assert c2 == 0
    assert p2["flag"]["placement"] == "zone_private"
    assert not (pub / ".hzm").exists()
    assert (tmp_path / "audit_lane" / "seat_flags" / "pub-repo" / "seats" / "neon.json").is_file()


def test_pickup_reports_commit_delta_and_other_seats(tmp_path: Path) -> None:
    priv = tmp_path / "priv_repo"
    priv.mkdir()
    _init_git(priv)
    (tmp_path / "projects.json").write_text(
        json.dumps({"projects": [{"id": "priv-repo", "path": "priv_repo", "visibility": "private"}]}),
        encoding="utf-8",
    )

    # Neon plants flag at commit 1
    _run(tmp_path, ["plant", "--seat", "neon", "--repo", "priv-repo", "--knows", "at commit 1"])

    # Mira makes commit 2 and plants her own flag (disjoint file!)
    (priv / "note.md").write_text("mira update\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(priv), "add", "note.md"], check=True)
    subprocess.run(["git", "-C", str(priv), "commit", "-q", "-m", "mira shipped feature X"], check=True)
    (priv / ".hzm" / "PROJECT_DELTA.md").write_text("# Shared delta\nBaseline info.\n", encoding="utf-8")
    _run(
        tmp_path,
        [
            "plant",
            "--seat",
            "mira",
            "--repo",
            "priv-repo",
            "--knows",
            "shipped feature X",
            "--open",
            "needs neon review",
        ],
    )

    # Neon picks up -> sees commit delta, Mira's open thread, and PROJECT_DELTA.md!
    c, pk = _run(tmp_path, ["pickup", "--seat", "neon", "--repo", "priv-repo"])
    assert c == 0
    assert any("mira shipped feature X" in line for line in pk["commits_since_your_flag"])
    assert "mira" in pk["other_seat_flags"]
    assert pk["other_seat_flags"]["mira"]["open_threads"] == ["needs neon review"]
    assert "Baseline info." in pk["project_delta_excerpt"]


def test_forbidden_personal_path_rejected(tmp_path: Path) -> None:
    priv = tmp_path / "priv_repo"
    priv.mkdir()
    (tmp_path / "projects.json").write_text(
        json.dumps({"projects": [{"id": "priv-repo", "path": "priv_repo", "visibility": "private"}]}),
        encoding="utf-8",
    )
    c, p = _run(
        tmp_path,
        [
            "plant",
            "--seat",
            "neon",
            "--repo",
            "priv-repo",
            "--knows",
            "read C:/Users/alice/secret.txt",
        ],
    )
    assert c == 1 and p["status"] == "FAIL"


def _workspace(root: Path, visibility="private"):
    repo = root / "fixture"
    repo.mkdir()
    _init_git(repo)
    project = {"id": "sample", "path": "fixture"}
    if visibility is not None:
        project["visibility"] = visibility
    (root / "projects.json").write_text(json.dumps({"projects": [project]}), encoding="utf-8")
    return repo


def test_first_worker_lifecycle_and_stale_finish(tmp_path, monkeypatch):
    repo = _workspace(tmp_path)
    monkeypatch.setenv("HZM_SEAT", "new-seat-15")
    common = ["--repo", "sample"]
    _, pickup = _run(tmp_path, ["pickup", *common])
    assert pickup["history"] == "no_checkpoint" and not (repo / ".hzm").exists()
    assert "README.md" in pickup["entry_points"]
    code, started = _run(tmp_path, ["start", *common, "--task", "Cross-check", "--open", "Paper"])
    assert code == 0 and started["flag"]["phase"] == "active"
    token = started["flag"]["run_id"]
    f = repo / ".hzm/seats/new-seat-15.json"
    before = f.read_bytes()
    for cmd in [
        ["start", "--task", "Overlap", "--exclusive"],
        ["plant", "--knows", "Overwrite", "--exclusive"],
        ["stop", "--run-id", "older", "--knows", "Wrong session"],
    ]:
        code, _ = _run(tmp_path, [*cmd, *common])
        assert code == 1 and f.read_bytes() == before
    stop = ["stop", *common, "--run-id", token, "--knows", "Reviewed", "--checks", "pytest"]
    code, result = _run(tmp_path, stop)
    assert code == 0 and result["flag"]["phase"] == "stopped"
    assert result["flag"]["open_threads"] == ["Paper"]
    _, second = _run(tmp_path, ["start", *common, "--task", "Another run"])
    assert _run(tmp_path, stop)[0] == 1
    token2 = second["flag"]["run_id"]
    code, res = _run(
        tmp_path,
        [
            "stop",
            *common,
            "--run-id",
            token2,
            "--knows",
            "Waiting",
            "--blocked",
            "--open",
            "Fetch missing source",
        ],
    )
    assert code == 0 and res["flag"]["phase"] == "blocked"


def test_pickup_brief_and_history_only_receipts(tmp_path):
    repo = _workspace(tmp_path)

    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()

    head = git("rev-parse", "HEAD")
    _, _f = _run(
        tmp_path, ["plant", "--repo", "sample", "--seat", "worker", "--knows", "Base", "--head", head]
    )
    assert sf.history(repo, head, head[:8])[0] == "current"
    git("add", ".hzm")
    git("commit", "-m", "Only a receipt")
    assert sf.history(repo, head, git("rev-parse", "HEAD"))[0] == "flags_only"
    assert sf.history(repo, "abcdef123456", head)[0] == "unavailable"
    assert sf.history(repo, git("rev-parse", "HEAD"), head)[0] == "diverged"
    for i in range(3):
        (repo / "note").write_text(str(i))
        git("add", "note")
        git("commit", "-m", f"change {i}")
    relation, entries = sf.history(repo, head, git("rev-parse", "HEAD"), 2)
    assert relation == "truncated" and len(entries) == 2
    _run(tmp_path, ["start", "--repo", "sample", "--seat", "current-worker", "--task", "Current"])
    _, pk = _run(tmp_path, ["pickup", "--repo", "sample", "--seat", "newcomer", "--brief"])
    assert pk["omitted_seats"] == 1 and set(pk["other_seat_flags"]) == {"current-worker"}
    assert _run(tmp_path, ["status"])[1]["repos"][0]["seats"]["worker"]["behind"]


def test_no_registry_visibility_defaults_to_zone(tmp_path):
    repo = _workspace(tmp_path, None)
    code, res = _run(tmp_path, ["start", "--repo", "sample", "--seat", "newcomer", "--task", "Inspect"])
    assert code == 0 and res["flag"]["placement"] == "zone_private"
    assert not (repo / ".hzm").exists()
    for bad in ["--help", "../bad", "nul"]:
        assert (
            _run(tmp_path, ["start", "--repo", "sample", "--seat=" + bad, "--task", "Inspect"])[0] == 1
        )


def test_invalid_and_redirected_state_is_never_overwritten(tmp_path):
    repo = _workspace(tmp_path)
    path = repo / ".hzm/seats"
    path.mkdir(parents=True)
    flag = path / "newcomer.json"
    flag.write_text('{"seat":"other"}')
    cmd = ["start", "--repo", "sample", "--seat", "newcomer", "--task", "Check"]
    assert _run(tmp_path, cmd)[0] == 1 and flag.read_text() == '{"seat":"other"}'
    registry = tmp_path / "projects.json"
    registry.write_text(json.dumps({"projects": [{"id": "../unsafe", "path": "fixture"}]}))
    assert _run(tmp_path, cmd)[0] == 1
    registry.write_text("{")
    assert _run(tmp_path, ["status"])[0] == 1


def test_reserved_state_and_text_fields(tmp_path):
    repo = _workspace(tmp_path)
    cmd = ["plant", "--repo", "sample", "--seat", "worker", "--knows", "OK"]
    for arg in [["--branch", "C:/Users/Example/test"], ["--head=-invalid"], ["--as-of", "bad-time"]]:
        assert _run(tmp_path, cmd + arg)[0] == 1
    lock = repo / ".hzm/seats/worker.lock"
    lock.mkdir(parents=True)
    assert _run(tmp_path, cmd)[0] == 1
    assert lock.exists() and not (lock.parent / "worker.json").exists()


def test_private_child_of_public_project_is_rejected(tmp_path):
    public = _workspace(tmp_path, "public")
    (public / "child").mkdir()
    registry = tmp_path / "projects.json"
    data = json.loads(registry.read_text(encoding="utf-8"))
    data["projects"].append({"id": "child", "visibility": "private", "path": "fixture/child"})
    registry.write_text(json.dumps(data), encoding="utf-8")
    code, _ = _run(tmp_path, ["start", "--repo", "child", "--seat", "new", "--task", "Inspect"])
    assert code == 1 and not (public / "child/.hzm").exists()


def test_redirected_directory_is_rejected(tmp_path):
    import pytest

    repo = _workspace(tmp_path)
    try:
        (repo / ".hzm").symlink_to(tmp_path, target_is_directory=True)
    except OSError:
        pytest.skip("No local symlink support")
    code, _ = _run(tmp_path, ["plant", "--repo", "sample", "--seat", "new", "--knows", "Base"])
    assert code == 1 and not (tmp_path / "seats").exists()


def test_pickup_prints_non_ascii_delta_on_a_cp1252_stream(tmp_path, monkeypatch):
    priv = tmp_path / "priv_repo"
    priv.mkdir()
    _init_git(priv)
    (tmp_path / "projects.json").write_text(
        json.dumps({"projects": [{"id": "priv-repo", "path": "priv_repo", "visibility": "private"}]}),
        encoding="utf-8",
    )
    (priv / ".hzm").mkdir(exist_ok=True)
    (priv / ".hzm" / "PROJECT_DELTA.md").write_text("# Delta\nA flag is not a check: map \u2260 source.\n", encoding="utf-8")
    raw = io.BytesIO()
    narrow = io.TextIOWrapper(raw, encoding="cp1252", newline="\n")
    monkeypatch.setattr(sys, "stdout", narrow)
    code = sf.main(["--root", str(tmp_path), "pickup", "--seat", "neon", "--repo", "priv-repo"])
    narrow.flush()
    assert code == 0
    assert "map \u2260 source." in raw.getvalue().decode("utf-8")


def test_relational_delta_fingerprint_and_brief_digest(tmp_path):
    repo = _workspace(tmp_path)
    (repo / ".hzm").mkdir(exist_ok=True)
    big_delta = (
        "# Project Delta · sample\n"
        "`schema_version: harmonizer.project_delta.v1`\n\n"
        "## What changed\n"
        "- Milestone 2 latest ship.\n"
        "- Milestone 1 earlier ship.\n"
        + "".join(f"- Historical item {i}: " + ("x" * 180) + "\n" for i in range(25))
        + "\n## Carry forward\n"
        "- Keep private drafts out of public repo.\n"
    )
    (repo / ".hzm" / "PROJECT_DELTA.md").write_text(big_delta, encoding="utf-8")

    # 1. Brand-new seat in --brief gets bounded digest inline (no need to read full 5KB delta)
    c_new, pk_new = _run(tmp_path, ["pickup", "--repo", "sample", "--seat", "newcomer", "--brief"])
    assert c_new == 0
    assert pk_new["delta_state"] == "unseen"
    assert pk_new["project_delta_excerpt"] is None
    assert pk_new["delta_digest"] is not None
    assert len(pk_new["delta_digest"]) <= 800
    assert "Carry forward" in pk_new["delta_digest"]
    assert "Milestone 2 latest ship." in pk_new["delta_digest"]

    # 2. Seat plants -> delta_sha256 is recorded; subsequent full pickup skips unchanged delta!
    c_pl, pl = _run(tmp_path, ["plant", "--repo", "sample", "--seat", "neon", "--knows", "synced"])
    assert c_pl == 0 and pl["flag"]["delta_sha256"] == pk_new["delta_sha256"]
    _, pk_ret = _run(tmp_path, ["pickup", "--repo", "sample", "--seat", "neon"])
    assert pk_ret["delta_state"] == "unchanged"
    assert pk_ret["project_delta_excerpt"] is None
    assert pk_ret["approx_tokens"] < len(big_delta) // 4

    # --full-delta explicitly reprints even when unchanged
    _, pk_full = _run(tmp_path, ["pickup", "--repo", "sample", "--seat", "neon", "--full-delta"])
    assert pk_full["delta_state"] == "unchanged"
    assert pk_full["project_delta_excerpt"] == big_delta

    # 3. Updating PROJECT_DELTA flips delta_state to "updated"
    (repo / ".hzm" / "PROJECT_DELTA.md").write_text(big_delta + "- New carry note.\n", encoding="utf-8")
    _, pk_upd = _run(tmp_path, ["pickup", "--repo", "sample", "--seat", "neon", "--brief"])
    assert pk_upd["delta_state"] == "updated"
    assert pk_upd["delta_digest"] is not None


def test_relational_coord_scoping_and_brief_commit_cap(tmp_path):
    repo = _workspace(tmp_path)
    _run(tmp_path, ["plant", "--repo", "sample", "--seat", "neon", "--knows", "base", "--coords", "R34"])
    _run(tmp_path, ["plant", "--repo", "sample", "--seat", "claude", "--knows", "r34 work", "--coords", "R34·T2"])
    _run(tmp_path, ["plant", "--repo", "sample", "--seat", "mira", "--knows", "r36 work", "--coords", "R36·T3"])

    # Add 7 commits so --brief (default cap 5) truncates cleanly
    for i in range(7):
        (repo / "log.txt").write_text(f"step {i}\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "log.txt"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", f"commit {i}"], check=True)

    # Plant 3 active freezes: matching R34·T2, unrelated R36·T3, and global SINGLETON:public_site
    leases = tmp_path / "audit_lane" / "matrix_freezes" / "leases"
    leases.mkdir(parents=True)
    for name, seat, scopes in [
        ("f1.json", "claude", ["R34·T2"]),
        ("f2.json", "mira", ["R36·T3"]),
        ("f3.json", "mira", ["SINGLETON:public_site"]),
    ]:
        (leases / name).write_text(
            json.dumps(
                {
                    "schema_version": "harmonizer.matrix_freeze.v1",
                    "seat": seat,
                    "scopes": scopes,
                    "created_utc": "2020-01-01T00:00:00Z",
                    "expires_utc": "2099-01-01T00:00:00Z",
                    "note": "test",
                }
            ),
            encoding="utf-8",
        )

    c, pk = _run(tmp_path, ["pickup", "--repo", "sample", "--seat", "neon", "--brief", "--coord", "R34"])
    assert c == 0
    assert pk["history"] == "truncated"
    assert len(pk["commits_since_your_flag"]) == 5
    # Keeps matching R34·T2 peer (claude), omits unrelated R36 peer (mira)
    assert set(pk["other_seat_flags"]) == {"claude"}
    assert pk["omitted_seats"] == 1
    # Keeps matching R34·T2 freeze + global SINGLETON:public_site, omits unrelated R36·T3 freeze
    kept_scopes = {sc for fr in pk["active_matrix_freezes"] for sc in fr["scopes"]}
    assert kept_scopes == {"R34·T2", "SINGLETON:public_site"}
    assert pk["omitted_freezes"] == 1


def test_forward_node_layers_and_carry_forward(tmp_path, monkeypatch):
    repo = _workspace(tmp_path)
    common = ["--repo", "sample"]
    monkeypatch.setenv("HZM_SEAT", "writer")
    _, started = _run(tmp_path, ["start", *common, "--task", "Draft row"])
    run = started["flag"]["run_id"]
    code, stopped = _run(
        tmp_path,
        [
            "stop", *common, "--run-id", run, "--knows", "Drafted R39",
            "--next", "Independent read of R39 before staging",
            "--next-depth", "open posts/revealed_or_built.md", "run the check script", "done when a vote is recorded",
            "--next-breadth", "R39", "NEW:revealed-or-built", "tools/seat_flag.py",
        ],
    )
    assert code == 0
    node = stopped["flag"]["next"]
    assert node["step"].startswith("Independent read")
    assert node["depth"][-1] == "done when a vote is recorded"
    assert "R39" in node["breadth"]

    # A new run carries the forward node until the seat replaces or clears it.
    _, again = _run(tmp_path, ["start", *common, "--task", "Second pass"])
    assert again["flag"]["next"] == node
    code, cleared = _run(
        tmp_path, ["stop", *common, "--run-id", again["flag"]["run_id"], "--knows", "Done", "--next", ""]
    )
    assert code == 0 and "next" not in cleared["flag"]
    # Depth without a step is refused and leaves the record untouched.
    before = (repo / ".hzm/seats/writer.json").read_bytes()
    code, _ = _run(tmp_path, ["plant", *common, "--knows", "x", "--next-depth", "orphan"])
    assert code == 1 and (repo / ".hzm/seats/writer.json").read_bytes() == before


def test_pickup_expands_only_task_relevant_forward_nodes(tmp_path, monkeypatch):
    _workspace(tmp_path)
    common = ["--repo", "sample"]
    for seat, step, depth, breadth in (
        ("writer", "Independent read of R39 before staging", ["open the T1 draft"], ["R39", "tools/seat_flag.py"]),
        ("builder", "Rebuild the lattice benchmark", ["run make bench"], ["R34·T3", "bench/lattice.py"]),
    ):
        _run(
            tmp_path,
            ["plant", "--seat", seat, *common, "--knows", "checkpoint", "--next", step,
             "--next-depth", *depth, "--next-breadth", *breadth],
        )
    # Brief pickup with no task: stopped peers stay hidden.
    _, brief = _run(tmp_path, ["pickup", "--seat", "reader", *common, "--brief"])
    assert brief["other_seat_flags"] == {}

    # A related task surfaces and expands the matching node only.
    _, scoped = _run(
        tmp_path, ["pickup", "--seat", "reader", *common, "--brief", "--task", "Audit seat_flag.py handoff for R39"]
    )
    peers = scoped["other_seat_flags"]
    assert set(peers) == {"writer"}
    assert peers["writer"]["next"]["depth"] == ["open the T1 draft"]
    assert "seat_flag.py" in peers["writer"]["next_matches"]

    # Coordinates match the node's breadth.
    _, by_coord = _run(tmp_path, ["pickup", "--seat", "reader", *common, "--brief", "--coord", "R34"])
    assert set(by_coord["other_seat_flags"]) == {"builder"}
    assert by_coord["other_seat_flags"]["builder"]["next_matches"] == ["R34·T3"]

    # Full pickup with an unrelated task keeps every peer but shows steps only.
    _, full = _run(tmp_path, ["pickup", "--seat", "reader", *common, "--task", "Fix the homepage totals"])
    for flag in full["other_seat_flags"].values():
        assert set(flag["next"]) == {"step", "more"} and flag["next"]["more"] is True

    # Full pickup without a task shows every node in full.
    _, everything = _run(tmp_path, ["pickup", "--seat", "reader", *common])
    assert everything["other_seat_flags"]["builder"]["next"]["breadth"] == ["R34·T3", "bench/lattice.py"]

    # Text output prints the layers.
    buf = io.StringIO()
    with redirect_stdout(buf):
        sf.main(["--root", str(tmp_path), "pickup", "--seat", "reader", *common, "--brief",
                 "--task", "R39 staging"])
    text = buf.getvalue()
    assert "next: Independent read of R39 before staging  [matches task: r39" in text
    assert "depth: open the T1 draft" in text


def test_invalid_next_record_is_rejected(tmp_path):
    repo = _workspace(tmp_path)
    seats = repo / ".hzm" / "seats"
    seats.mkdir(parents=True)
    (seats / "odd.json").write_text(
        json.dumps({"schema_version": sf.FLAG_SCHEMA, "seat": "odd", "repo_id": "sample",
                    "next": {"step": "x", "depth": "not-a-list"}}),
        encoding="utf-8",
    )
    code, _ = _run(tmp_path, ["pickup", "--seat", "reader", "--repo", "sample"])
    assert code == 1


def test_parallel_threads_of_one_seat_get_versioned_names(tmp_path, monkeypatch):
    repo = _workspace(tmp_path)
    monkeypatch.setenv("HZM_SEAT", "claude")
    common = ["--repo", "sample"]
    _, first = _run(tmp_path, ["start", *common, "--task", "Thread one"])
    base = repo / ".hzm/seats/claude.json"
    before = base.read_bytes()

    code, second = _run(tmp_path, ["start", *common, "--task", "Thread two"])
    assert code == 0 and second["flag"]["seat"] == "claude-2"
    assert second["versioned_from"] == "claude" and base.read_bytes() == before
    code, third = _run(tmp_path, ["start", *common, "--task", "Thread three"])
    assert code == 0 and third["flag"]["seat"] == "claude-3"
    code, planted = _run(tmp_path, ["plant", *common, "--knows", "Read-only catchup"])
    assert code == 0 and planted["flag"]["seat"] == "claude-4" and base.read_bytes() == before

    # Stop by run ID under the base seat name; the versioned run is found.
    stop2 = ["stop", *common, "--run-id", second["flag"]["run_id"], "--knows", "Done two"]
    code, closed = _run(tmp_path, stop2)
    assert code == 0 and closed["flag"]["seat"] == "claude-2" and closed["flag"]["phase"] == "stopped"
    assert base.read_bytes() == before
    assert _run(tmp_path, stop2)[0] == 1  # a closed run cannot be closed twice

    # The freed version is reused before a new one is made.
    _, again = _run(tmp_path, ["start", *common, "--task", "Thread four"])
    assert again["flag"]["seat"] == "claude-2"

    code, closed1 = _run(
        tmp_path, ["stop", *common, "--run-id", first["flag"]["run_id"], "--knows", "Done one"]
    )
    assert code == 0 and closed1["flag"]["seat"] == "claude"
    assert "versioned_from" not in closed1


def _clear_role_env(monkeypatch):
    for name in ("HZM_MODE", "HZM_ROLE", "HZM_PARENT_RUN_ID", "HZM_SEAT", "HZM_ADAPTERS_FILE"):
        monkeypatch.delenv(name, raising=False)


def test_mode_role_and_parent_run_are_recorded_and_grouped(tmp_path, monkeypatch):
    _clear_role_env(monkeypatch)
    _workspace(tmp_path)
    base = ["--repo", "sample"]
    code, lead = _run(tmp_path, ["start", *base, "--seat", "neon", "--task", "Run the R36 swarm",
                                 "--mode", "beast", "--role", "lead"])
    assert code == 0 and lead["flag"]["mode"] == "campaign_multi_agent"
    assert lead["flag"]["role"] == "orchestrator"
    run = lead["flag"]["run_id"]
    # A called worker inherits its parent and role from the environment cross_invoke sets.
    monkeypatch.setenv("HZM_PARENT_RUN_ID", run)
    monkeypatch.setenv("HZM_ROLE", "worker")
    code, child = _run(tmp_path, ["start", *base, "--seat", "claude", "--task", "Shard 1", "--mode", "gsd"])
    assert code == 0 and child["flag"]["parent_run"] == run and child["flag"]["role"] == "worker"
    monkeypatch.delenv("HZM_PARENT_RUN_ID")
    monkeypatch.delenv("HZM_ROLE")
    # Stop keeps the run's own mode and role.
    code, stopped = _run(tmp_path, ["stop", *base, "--seat", "claude", "--run-id", child["flag"]["run_id"],
                                    "--knows", "Shard 1 tested"])
    assert code == 0 and stopped["flag"]["mode"] == "fast_solo" and stopped["flag"]["parent_run"] == run
    _, pk = _run(tmp_path, ["pickup", *base, "--seat", "neon"])
    assert pk["runs_under_you"] == ["claude"]
    _, brief = _run(tmp_path, ["pickup", *base, "--seat", "mira", "--brief"])
    assert brief["other_seat_flags"]["neon"]["role"] == "orchestrator"
    buf = io.StringIO()
    with redirect_stdout(buf):
        sf.main(["--root", str(tmp_path), "pickup", *base, "--seat", "mira"])
    text = buf.getvalue()
    assert "neon [active · Beast Mode/orchestrator]" in text
    assert "↳ claude [stopped · GSD/worker]" in text
    assert text.index("neon [active") < text.index("↳ claude")
    for bad in (["--mode", "sloppy"], ["--role", "boss"], ["--parent-run", "x y"]):
        assert _run(tmp_path, ["plant", *base, "--seat", "pip", "--knows", "x", *bad])[0] == 1


def test_auditor_on_own_family_work_is_flagged(tmp_path, monkeypatch):
    _clear_role_env(monkeypatch)
    _workspace(tmp_path)
    base = ["--repo", "sample"]
    _run(tmp_path, ["plant", *base, "--seat", "claude", "--knows", "Wrote R34 section 6",
                    "--role", "builder", "--coords", "R34·T3"])
    code, aud = _run(tmp_path, ["start", *base, "--seat", "claude-og", "--task", "Audit R34",
                                "--role", "auditor", "--coords", "R34.T3"])
    assert code == 0 and "share model family anthropic" in aud["warnings"][0]
    code, ok = _run(tmp_path, ["start", *base, "--seat", "neon", "--task", "Audit R34",
                               "--role", "auditor", "--coords", "R34·T3"])
    assert code == 0 and "warnings" not in ok
    _, pk = _run(tmp_path, ["pickup", *base, "--seat", "colin"])
    assert len(pk["role_warnings"]) == 1 and "claude-og" in pk["role_warnings"][0]
    # The workspace adapter registry overrides the name-based family.
    reg = tmp_path / "adapters.json"
    reg.write_text(json.dumps({"schema_version": "harmonizer.adapter_registry.v1",
                               "adapters": {"claude-og": {"model_family": "google"}}}), encoding="utf-8")
    monkeypatch.setenv("HZM_ADAPTERS_FILE", str(reg))
    assert sf.seat_family(tmp_path, "claude-og") == "google"
    assert sf.independence_issue(tmp_path, "claude", "claude-2") == "claude-2 and claude are the same seat"
    assert sf.independence_issue(tmp_path, "mira-pinky", "mira") == "mira and mira-pinky share model family openai"
    assert sf.independence_issue(tmp_path, "claude", "neon") is None


def test_pickup_always_shows_how_to_send_a_seat_message(tmp_path):
    _workspace(tmp_path)
    argv = ["pickup", "--repo", "sample", "--seat", "worker"]
    for extra in ([], ["--brief"]):
        _, payload = _run(tmp_path, [*argv, *extra])
        command = payload["send_command"]
        buf = io.StringIO()
        with redirect_stdout(buf):
            sf.main(["--root", str(tmp_path), *argv, *extra])
        assert f"Send a seat message: {command}" in buf.getvalue()

    import seat_bus

    argv = command.replace("TARGET", "peer").replace('"TITLE"', "Hi").replace('"TEXT"', "Note").split()
    assert argv[:3] == ["python", "-B", "tools/seat_bus.py"]
    with redirect_stdout(io.StringIO()):
        assert seat_bus.main(["--root", str(tmp_path), *argv[3:]]) == 0
    inbox = seat_bus.list_inbox(tmp_path, repo_arg="sample", seat="peer", unread_only=True)
    assert [m["from_seat"] for m in inbox["messages"]] == ["worker"]


def test_inbound_start_and_outbound_stop_update_live_alloc_doc(tmp_path):
    _workspace(tmp_path)
    (tmp_path / "audit_lane").mkdir(exist_ok=True)
    import alloc_watch

    alloc_watch.set_anchor(tmp_path, platform="neon", remaining_pct=100.0, reset_in_hours=5.0, source="cockpit_hud")

    # Routine GSD / small turn stays silent by default (no burn double-count, no extra alloc chatter)
    code_gsd, gsd_started = _run(
        tmp_path, ["start", "--repo", "sample", "--seat", "neon", "--mode", "gsd", "--task", "Small tweak"]
    )
    assert code_gsd == 0
    assert "alloc" not in gsd_started
    code_gsd_stop, gsd_stopped = _run(
        tmp_path,
        ["stop", "--repo", "sample", "--seat", "neon", "--run-id", gsd_started["flag"]["run_id"], "--knows", "Done"],
    )
    assert code_gsd_stop == 0
    assert "alloc" not in gsd_stopped

    # Big task (--mode beast or --mode do-it-right or --alloc-track) engages automatic reserve/settle
    code, started = _run(
        tmp_path, ["start", "--repo", "sample", "--seat", "neon", "--mode", "beast", "--task", "Big campaign"]
    )
    assert code == 0
    run_id = started["flag"]["run_id"]
    assert started["alloc"]["platform"] == "google"
    assert started["alloc"]["est_remaining_pct"] == 98.5
    live_md = tmp_path / "audit_lane" / "LIVE_ALLOC.md"
    assert live_md.is_file()
    assert "98.5%" in live_md.read_text(encoding="utf-8")

    # Outbound stop settles run cleanly and supports optional fresh --alloc-pct + --alloc-note re-anchor
    code2, stopped = _run(
        tmp_path,
        [
            "stop",
            "--repo",
            "sample",
            "--seat",
            "neon",
            "--run-id",
            run_id,
            "--knows",
            "Finished pass",
            "--alloc-pct",
            "64",
            "--alloc-note",
            "save rest for audit",
        ],
    )
    assert code2 == 0
    assert stopped["alloc"]["est_remaining_pct"] == 64.0
    md_after = live_md.read_text(encoding="utf-8")
    assert "64.0%" in md_after
    assert "save rest for audit" in md_after


def test_pickup_packet_json_and_text_full_bundle(tmp_path, monkeypatch):
    import alloc_watch
    import campaign as cp
    import matrix_freeze as mf
    import seat_bus

    _clear_role_env(monkeypatch)
    monkeypatch.delenv("HZM_FREEZE_DIR", raising=False)
    monkeypatch.delenv("HZM_MATRIX_COORDS", raising=False)
    monkeypatch.delenv("HZM_ALLOC_FILE", raising=False)

    repo = _workspace(tmp_path)
    (tmp_path / "audit_lane").mkdir(exist_ok=True)
    coords_md = repo / "MATRIX_COORDINATES.md"
    coords_md.write_text(
        "# coordinates\n\n"
        "| Coord | Topic | Status | Humans | LLMs (who) | Page | Source |\n"
        "|---|---|---|---|---|---|---|\n"
        "| R34·T1 | Topic 34 | published | 0 | 0 | a.html | posts/r34t1.md |\n"
        "| R34·T2 | Topic 34 | published | 0 | 0 | b.html | long/r34t2.md |\n"
        "| R35·T1 | Topic 35 | published | 0 | 0 | c.html | posts/r35t1.md |\n"
        "| R35·T2 | Topic 35 | published | 0 | 0 | d.html | long/r35t2.md |\n"
        "| R35·T3 | Topic 35 | published | 0 | 0 | e.html | papers/r35t3.md |\n"
        "| R35·T4 | Topic 35 | published | 0 | 0 | f.html | trails/r35t4.md |\n"
        "| R36·T3 | Topic 36 | published | 0 | 0 | g.html | papers/r36t3.md |\n"
        "| R37·T1 | Topic 37 | published | 0 | 0 | h.html | posts/r37t1.md |\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HZM_MATRIX_COORDS", str(coords_md))

    # Neon plants initial checkpoint, then 7 commits land (verifies clean default 5-commit cap).
    _run(tmp_path, ["plant", "--repo", "sample", "--seat", "neon", "--knows", "base checkpoint"])
    for i in range(7):
        (repo / "work.txt").write_text(f"step {i}\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "work.txt"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", f"packet commit {i}"], check=True)
    head = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "--short", "HEAD"], text=True).strip()
    branch = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "--abbrev-ref", "HEAD"], text=True
    ).strip()

    (repo / ".hzm" / "PROJECT_DELTA.md").write_text("# Delta\nLatest milestone.\n", encoding="utf-8")

    # Peers: active (claude), blocked (mira), stopped (pip), standalone checkpoint (advisor).
    _run(
        tmp_path,
        [
            "start",
            "--repo",
            "sample",
            "--seat",
            "claude",
            "--task",
            "Audit R34",
            "--mode",
            "do-it-right",
            "--role",
            "auditor",
            "--coords",
            "R34·T2",
        ],
    )
    _, mira_start = _run(
        tmp_path, ["start", "--repo", "sample", "--seat", "mira", "--task", "Check R36", "--coords", "R36·T3"]
    )
    _run(
        tmp_path,
        [
            "stop",
            "--repo",
            "sample",
            "--seat",
            "mira",
            "--run-id",
            mira_start["flag"]["run_id"],
            "--knows",
            "Waiting on data",
            "--blocked",
            "--open",
            "Need raw CSV",
        ],
    )
    _, pip_start = _run(tmp_path, ["start", "--repo", "sample", "--seat", "pip", "--task", "Done job"])
    _run(
        tmp_path,
        [
            "stop",
            "--repo",
            "sample",
            "--seat",
            "pip",
            "--run-id",
            pip_start["flag"]["run_id"],
            "--knows",
            "Finished",
        ],
    )
    _run(tmp_path, ["plant", "--repo", "sample", "--seat", "advisor", "--knows", "Read only"])

    # Seat bus: one unread DM to neon, one acked DM to neon, one self-sent message.
    m_unread = seat_bus.send_message(
        tmp_path,
        repo_arg="sample",
        from_seat="claude",
        to_seats=["neon"],
        kind="handoff",
        priority="high",
        subject="Ready for cross-family check",
        body="Full detailed body that should not bloat the compact boot packet.",
    )["message"]
    m_read = seat_bus.send_message(
        tmp_path,
        repo_arg="sample",
        from_seat="mira",
        to_seats=["neon"],
        kind="note",
        priority="normal",
        subject="Already read note",
        body="Old note",
    )["message"]
    seat_bus.ack_channel(tmp_path, repo_arg="sample", seat="neon", channel=m_read["channel"], up_to_id=m_read["id"])
    seat_bus.send_message(
        tmp_path,
        repo_arg="sample",
        from_seat="neon",
        to_seats=["claude"],
        kind="note",
        subject="Outgoing note",
        body="Should not show in neon unread",
    )

    # Campaign items: eligible cross-family, same-family, excluded, claimed, frozen, non-review.
    def cp_run(*argv: str) -> None:
        with redirect_stdout(io.StringIO()):
            assert cp.main(["--root", str(tmp_path), "--json", *argv]) == 0

    cp_run(
        "add", "--repo", "sample", "--seat", "mira-pinky", "--coord", "R35·T1", "--title", "Eligible Mira draft",
        "--status", "in-progress", "--owner", "mira-pinky", "--review", "--id", "eligible-r35",
    )
    cp_run("review", "eligible-r35", "--repo", "sample", "--seat", "mira-pinky", "--next", "Verify Theorem 2")

    cp_run(
        "add", "--repo", "sample", "--seat", "mira-pinky", "--coord", "R34·T1", "--title", "Eligible R34 draft",
        "--status", "in-progress", "--owner", "mira-pinky", "--review", "--id", "eligible-r34",
    )
    cp_run("review", "eligible-r34", "--repo", "sample", "--seat", "mira-pinky")

    cp_run(
        "add", "--repo", "sample", "--seat", "gemini-app", "--coord", "R35·T2", "--title", "Same family draft",
        "--status", "in-progress", "--owner", "gemini-app", "--review", "--id", "same-fam",
    )
    cp_run("review", "same-fam", "--repo", "sample", "--seat", "gemini-app")

    cp_run(
        "add", "--repo", "sample", "--seat", "claude", "--coord", "R35·T3", "--title", "No google review",
        "--status", "in-progress", "--owner", "claude", "--not", "family:google", "--review", "--id", "excl-google",
    )
    cp_run("review", "excl-google", "--repo", "sample", "--seat", "claude")

    cp_run(
        "add", "--repo", "sample", "--seat", "claude", "--coord", "R35·T4", "--title", "Claimed review",
        "--status", "in-progress", "--owner", "claude", "--review", "--id", "claimed-rev",
    )
    cp_run("review", "claimed-rev", "--repo", "sample", "--seat", "claude")
    cp_run("claim", "claimed-rev", "--repo", "sample", "--seat", "mira")

    cp_run(
        "add", "--repo", "sample", "--seat", "mira-pinky", "--coord", "R34·T2", "--title", "Frozen by claude",
        "--status", "in-progress", "--owner", "mira-pinky", "--review", "--id", "frozen-r34",
    )
    cp_run("review", "frozen-r34", "--repo", "sample", "--seat", "mira-pinky")

    cp_run("add", "--repo", "sample", "--seat", "claude", "--coord", "R37·T1", "--title", "Still planned", "--id", "planned")

    # Freezes: active R34·T2 (claude), active R36·T3 (mira), global SINGLETON, and one expired.
    with redirect_stdout(io.StringIO()):
        assert mf.main(["--root", str(tmp_path), "freeze", "--seat", "claude", "--scope", "R34·T2", "--ttl", "60"]) == 0
        assert mf.main(["--root", str(tmp_path), "freeze", "--seat", "mira", "--scope", "R36·T3", "--ttl", "60"]) == 0
        assert (
            mf.main(
                [
                    "--root",
                    str(tmp_path),
                    "freeze",
                    "--seat",
                    "mira",
                    "--scope",
                    "SINGLETON:public_site",
                    "--ttl",
                    "60",
                ]
            )
            == 0
        )
    leases = tmp_path / "audit_lane" / "matrix_freezes" / "leases"
    (leases / "expired.json").write_text(
        json.dumps(
            {
                "schema_version": "harmonizer.matrix_freeze.v1",
                "seat": "pip",
                "scopes": ["R99·T1"],
                "resolved_files": [],
                "created_utc": "2020-01-01T00:00:00Z",
                "expires_utc": "2020-01-02T00:00:00Z",
                "note": "old",
            }
        ),
        encoding="utf-8",
    )

    # Calibrate google allocation (no_alloc_track / read-only check happens in separate test too).
    alloc_watch.set_anchor(
        tmp_path, platform="neon", remaining_pct=64.0, reset_in_hours=2.0, note="save rest for audit"
    )

    code, pkt = _run(tmp_path, ["pickup", "--repo", "sample", "--seat", "neon", "--packet"])
    assert code == 0
    assert pkt["schema_version"] == sf.PACKET_SCHEMA
    assert pkt["action"] == "pickup_packet"
    assert pkt["repo_head"] == head
    assert pkt["branch"] == branch
    assert pkt["history"] == "truncated"
    assert len(pkt["commits_since_last_flag"]) == 5
    assert pkt["delta_state"] == "updated"
    assert pkt["delta_sha256"] is not None

    # Active peers: ONLY active + blocked peers (excludes stopped pip & checkpoint advisor).
    assert [p["seat"] for p in pkt["active_peers"]] == ["claude", "mira"]
    by_seat = {p["seat"]: p for p in pkt["active_peers"]}
    assert by_seat["claude"]["phase"] == "active"
    assert by_seat["claude"]["role"] == "auditor"
    assert by_seat["mira"]["phase"] == "blocked"
    assert by_seat["mira"]["open_threads"] == ["Need raw CSV"]

    # Freezes: active only (excludes expired R99·T1).
    freeze_scopes = {sc for fr in pkt["overlapping_freezes"] for sc in fr["scopes"]}
    assert freeze_scopes == {"R34·T2", "R36·T3", "SINGLETON:public_site"}

    # Unread messages: compact headers only, no body, excludes acked & outgoing.
    assert len(pkt["unread_messages"]) == 1
    msg = pkt["unread_messages"][0]
    assert msg == {
        "id": m_unread["id"],
        "from": "claude",
        "channel": m_unread["channel"],
        "kind": "handoff",
        "priority": "high",
        "subject": "Ready for cross-family check",
    }
    assert "body" not in msg

    # Eligible reviews: only unclaimed cross-family non-excluded non-frozen review-needed items.
    assert [r["id"] for r in pkt["eligible_reviews"]] == ["eligible-r34", "eligible-r35"]
    assert pkt["eligible_reviews"][1]["next_step"] == "Verify Theorem 2"

    # Alloc summary: 1-line calibrated status for neon's platform (google).
    assert isinstance(pkt["alloc_summary"], str)
    assert "\n" not in pkt["alloc_summary"]
    assert pkt["alloc_summary"].startswith("google=OK(~64.0%,rst=")
    assert "[save rest for audit]" in pkt["alloc_summary"]

    # Packet SHA-256 is 64-char hex.
    assert len(pkt["packet_sha256"]) == 64

    # Explicit --commit-limit and --coord R34 scoping work cleanly with --packet.
    code_sc, pkt_sc = _run(
        tmp_path, ["pickup", "--repo", "sample", "--seat", "neon", "--packet", "--coord", "R34", "--commit-limit", "2"]
    )
    assert code_sc == 0
    assert len(pkt_sc["commits_since_last_flag"]) == 2
    assert [p["seat"] for p in pkt_sc["active_peers"]] == ["claude"]
    assert {sc for fr in pkt_sc["overlapping_freezes"] for sc in fr["scopes"]} == {
        "R34·T2",
        "SINGLETON:public_site",
    }
    assert [r["id"] for r in pkt_sc["eligible_reviews"]] == ["eligible-r34"]

    # Compact human text output prints all sections and renders cleanly even on cp1252 stdout.
    raw = io.BytesIO()
    narrow = io.TextIOWrapper(raw, encoding="cp1252", newline="\n")
    monkeypatch.setattr(sys, "stdout", narrow)
    code_txt = sf.main(["--root", str(tmp_path), "pickup", "--repo", "sample", "--seat", "neon", "--packet"])
    narrow.flush()
    assert code_txt == 0
    text = raw.getvalue().decode("utf-8")
    assert f"=== BOOT PACKET: seat=neon | repo=sample | {branch}@{head} (in_repo) ===" in text
    assert "Alloc: google=OK(~64.0%" in text
    assert "Counts: commits=5 peers=2 freezes=3 unread=1 reviews=2" in text
    assert "claude [active" in text and "mira [blocked]" in text
    assert "Ready for cross-family check" in text
    assert "eligible-r35 [R35·T1]" in text
    assert f"Packet SHA-256: {pkt['packet_sha256']}" in text


def test_pickup_packet_sha256_determinism_and_sensitivity(tmp_path, monkeypatch):
    import hashlib

    import seat_bus

    _clear_role_env(monkeypatch)
    monkeypatch.delenv("HZM_FREEZE_DIR", raising=False)
    monkeypatch.delenv("HZM_ALLOC_FILE", raising=False)
    repo = _workspace(tmp_path)

    stamps = iter(["2026-12-15T10:00:00Z", "2026-12-15T11:45:00Z", "2026-12-15T12:00:00Z"])
    monkeypatch.setattr(sf, "utc_now_str", lambda: next(stamps))

    c1, p1 = _run(tmp_path, ["pickup", "--repo", "sample", "--seat", "neon", "--packet"])
    c2, p2 = _run(tmp_path, ["pickup", "--repo", "sample", "--seat", "neon", "--packet"])
    assert c1 == 0 and c2 == 0
    assert p1["generated_utc"] == "2026-12-15T10:00:00Z"
    assert p2["generated_utc"] == "2026-12-15T11:45:00Z"
    assert p1["packet_sha256"] == p2["packet_sha256"]

    # Independently recompute canonical SHA-256 excluding generated_utc and packet_sha256.
    core = {k: v for k, v in p1.items() if k not in ("generated_utc", "packet_sha256")}
    expected = hashlib.sha256(
        json.dumps(core, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    assert p1["packet_sha256"] == expected

    # Mutating underlying state (new unread message) changes packet_sha256 immediately.
    seat_bus.send_message(
        tmp_path,
        repo_arg="sample",
        from_seat="claude",
        to_seats=["neon"],
        subject="State delta",
        body="Body",
    )
    c3, p3 = _run(tmp_path, ["pickup", "--repo", "sample", "--seat", "neon", "--packet"])
    assert c3 == 0
    assert p3["packet_sha256"] != p1["packet_sha256"]
    assert len(p3["unread_messages"]) == 1
    assert repo.is_dir()


def test_packet_recovers_original_line_only_for_matching_tasks(tmp_path, capsys):
    _workspace(tmp_path)
    who = ["--repo", "sample", "--seat", "writer"]
    line = "One faulty gauge could fool all three charts. Check with a second instrument."
    _, start = _run(tmp_path, ["start", *who, "--task", "Inspect charts"])
    code, closed = _run(tmp_path, [
        "stop", *who, "--run-id", start["flag"]["run_id"], "--knows", "checked",
        "--next", line, "--next-breadth", "R12", "--next-depth", "Extra working detail",
    ])
    assert code == 0
    pick = ["pickup", "--repo", "sample", "--seat", "reader", "--packet"]
    for opts in ([], ["--task", "Fix homepage"], ["--coord", "R13"]):
        assert "related_handoffs" not in _run(tmp_path, [*pick, *opts])[1]
    for opts in (["--task", "Calibrate gauge"], ["--coord", "R12"]):
        _, packet = _run(tmp_path, [*pick, *opts])
        assert not packet["active_peers"]
        note, = packet["related_handoffs"]
        assert note["step"] == line and note["seat"] == "writer"
        assert note["repo_head"] == closed["flag"]["repo_head"] and note["matches"]
        assert "Extra working detail" not in json.dumps(packet)
        assert sf.main(["--root", str(tmp_path), *pick, *opts]) == 0
        assert line in capsys.readouterr().out
    _run(tmp_path, ["plant", *who, "--knows", "resolved", "--next", ""])
    _, changed = _run(tmp_path, [*pick, *opts, "--if-changed", packet["packet_sha256"]])
    assert changed["action"] == "pickup_packet" and "related_handoffs" not in changed


def test_packet_saved_step_and_quiet_repeat(tmp_path, monkeypatch, capsys):
    _clear_role_env(monkeypatch)
    _workspace(tmp_path)
    who = ["--repo", "sample", "--seat", "mira"]
    pick = ["pickup", *who, "--packet"]
    _, started = _run(tmp_path, ["start", *who, "--task", "Check proof"])
    run = started["flag"]["run_id"]
    code, _ = _run(tmp_path, [
        "stop", *who, "--run-id", run, "--knows", "checked", "--last-action", "read",
        "--next", "Check lemma", "--next-depth", "Second pass",
    ])
    assert code == 0
    _, pkt = _run(tmp_path, pick)
    assert pkt["my_run"] is None and pkt["saved_next"] == {"step": "Check lemma", "more": True}
    repeat = [*pick, "--if-changed", pkt["packet_sha256"]]
    _, receipt = _run(tmp_path, repeat)
    assert receipt["action"] == "packet_unchanged"
    assert receipt["packet_sha256"] == pkt["packet_sha256"]
    assert "unread_messages" not in receipt
    assert sf.main(["--root", str(tmp_path), *pick]) == 0
    assert "Saved next step: Check lemma" in capsys.readouterr().out
    assert _run(tmp_path, [*pick, "--if-changed", "bad"])[0] == 1
    assert _run(tmp_path, ["pickup", *who, "--if-changed", pkt["packet_sha256"]])[0] == 1
    _run(tmp_path, ["plant", *who, "--knows", "read", "--next", ""])
    _, changed = _run(tmp_path, repeat)
    assert changed["action"] == "pickup_packet" and "saved_next" not in changed
    for key in ("errors", "my_items_omitted", "eligible_reviews_omitted", "unread_omitted"):
        assert not sf._can_reuse_packet({**pkt, key: 1}, pkt["packet_sha256"])


def test_packet_routes_older_exceptions_before_cap(tmp_path, monkeypatch, capsys):
    import seat_bus

    _clear_role_env(monkeypatch)
    _workspace(tmp_path, visibility="public")
    pick = ["pickup", "--repo", "sample", "--seat", "mira", "--packet", "--brief"]

    def send(repo, **kw):
        return seat_bus.send_message(
            tmp_path, repo_arg=repo, from_seat="neon", to_seats=["mira"],
            subject="Note", body="Body must stay private", **kw,
        )

    for scope in ("sample", "_global"):
        old = send(scope, kind="escalation", priority="high", requires_human_clearance=True)
        for i in range(5):
            send(scope, requires_human_clearance=(i == 4))
    _, pkt = _run(tmp_path, pick)
    for prefix, key in (("", "unread_messages"), ("global_", "global_unread")):
        assert len(pkt[key]) == 5 and pkt[key][-1]["requires_human_clearance"]
        assert pkt[prefix + "unread_omitted"] == 1
        tags = pkt[prefix + "unread_overflow"]["tags"]
        assert set(tags) == {"high", "human_clearance", "escalation"}
        assert all(t["count"] == 1 for t in tags.values())
    assert "Body must stay private" not in json.dumps(pkt)
    assert sf.main(["--root", str(tmp_path), *pick]) == 0
    text = capsys.readouterr().out
    assert text.count("[HUMAN CLEARANCE]") == 2 and old["message"]["id"] in text
    repeat = [*pick, "--if-changed", pkt["packet_sha256"]]
    assert _run(tmp_path, repeat)[1]["action"] == "packet_unchanged"
    # Counterfactual fixture. Same timestamps, count, and newest five headers.
    path = Path(old["path"])
    path.write_text(json.dumps({**old["message"], "priority": "urgent"}), encoding="utf-8")
    _, changed = _run(tmp_path, repeat)
    assert changed["action"] == "pickup_packet" and changed["global_unread"] == pkt["global_unread"]
    assert changed["global_unread_overflow"]["tags"]["urgent"]["latest_id"] == old["message"]["id"]
    seat_bus.ack_all_channels(tmp_path, repo_arg="_global", seat="mira")
    _, acked = _run(tmp_path, [*pick, "--if-changed", changed["packet_sha256"]])
    assert acked["global_unread"] == [] and "global_unread_overflow" not in acked
    assert acked["unread_messages"] == pkt["unread_messages"]


def test_pickup_packet_zero_alloc_mutation_and_platform_resolution(tmp_path, monkeypatch):
    from datetime import UTC, datetime, timedelta

    import alloc_watch
    import hzm_paths

    _clear_role_env(monkeypatch)
    monkeypatch.delenv("HZM_ALLOC_FILE", raising=False)
    _workspace(tmp_path)

    # 1. When alloc_state.json does not exist yet, --packet creates ZERO files/dirs under .hzm/.
    assert not (tmp_path / ".hzm").exists()
    c_neon, p_neon = _run(tmp_path, ["pickup", "--repo", "sample", "--seat", "neon", "--packet"])
    c_pip, p_pip = _run(tmp_path, ["pickup", "--repo", "sample", "--seat", "pip", "--packet"])
    assert c_neon == 0 and p_neon["alloc_summary"] == "google=UNKNOWN"
    assert c_pip == 0 and p_pip["alloc_summary"] == "local_oss=UNLIMITED"
    assert not (tmp_path / ".hzm").exists()

    # 2. After set_anchor (where last_receipt_scan_utc is None, which would mutate in get_status),
    #    running --packet in JSON and text mode leaves alloc_state.json, directory listing, and LIVE_ALLOC.md untouched.
    alloc_watch.set_anchor(tmp_path, platform="google", remaining_pct=82.5, note="steady")
    alloc_watch.set_anchor(tmp_path, platform="anthropic", remaining_pct=41.0)
    state_path = hzm_paths.alloc_state_path(tmp_path)
    live_md = alloc_watch.live_alloc_doc_path(tmp_path)
    before_bytes = state_path.read_bytes()
    before_mtime = state_path.stat().st_mtime_ns
    before_live_bytes = live_md.read_bytes()
    before_hzm_entries = sorted(p.name for p in state_path.parent.iterdir())
    assert json.loads(before_bytes)["last_receipt_scan_utc"] is None

    # Versioned seat neon-2 resolves to google; claude-og resolves to anthropic.
    c1, p1 = _run(tmp_path, ["pickup", "--repo", "sample", "--seat", "neon-2", "--packet"])
    c2, p2 = _run(tmp_path, ["pickup", "--repo", "sample", "--seat", "claude-og", "--packet"])
    assert c1 == 0 and p1["alloc_summary"] == "google=OK(~82.5%) [steady]"
    assert c2 == 0 and p2["alloc_summary"] == "anthropic=OK(~41.0%)"
    with redirect_stdout(io.StringIO()):
        assert sf.main(["--root", str(tmp_path), "pickup", "--repo", "sample", "--seat", "neon", "--packet"]) == 0

    assert state_path.read_bytes() == before_bytes
    assert state_path.stat().st_mtime_ns == before_mtime
    assert live_md.read_bytes() == before_live_bytes
    assert sorted(p.name for p in state_path.parent.iterdir()) == before_hzm_entries

    # 3. Expired reset window evaluates to OK(~100.0%) in memory, expires the stale pre-reset note,
    #    and keeps alloc_state.json byte-identical.
    past_utc = (datetime.now(UTC) - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    alloc_watch.set_anchor(tmp_path, platform="google", remaining_pct=0.0, reset_utc=past_utc)
    past_bytes = state_path.read_bytes()
    past_mtime = state_path.stat().st_mtime_ns
    c3, p3 = _run(tmp_path, ["pickup", "--repo", "sample", "--seat", "neon", "--packet"])
    assert c3 == 0 and p3["alloc_summary"] == "google=OK(~100.0%)"
    assert state_path.read_bytes() == past_bytes
    assert state_path.stat().st_mtime_ns == past_mtime


def test_pickup_packet_backwards_compat_public_firewall_and_error_isolation(tmp_path, monkeypatch):
    _clear_role_env(monkeypatch)
    monkeypatch.delenv("HZM_FREEZE_DIR", raising=False)
    monkeypatch.delenv("HZM_ALLOC_FILE", raising=False)

    pub = _workspace(tmp_path, visibility="public")
    (tmp_path / "audit_lane").mkdir(exist_ok=True)

    # Regular pickup and --brief pickup remain 100% backwards-compatible.
    c_reg, reg = _run(tmp_path, ["pickup", "--repo", "sample", "--seat", "neon"])
    assert c_reg == 0
    assert reg["schema_version"] == sf.FLAG_SCHEMA
    assert reg["action"] == "pickup"
    assert "live_head" in reg and "commits_since_your_flag" in reg and "approx_tokens" in reg
    assert "packet_sha256" not in reg and "eligible_reviews" not in reg

    c_br, br = _run(tmp_path, ["pickup", "--repo", "sample", "--seat", "neon", "--brief"])
    assert c_br == 0
    assert br["action"] == "pickup"
    assert "packet_sha256" not in br

    # Public repo --packet keeps zone_private placement and never writes inside public checkout.
    c_pkt, pkt = _run(tmp_path, ["pickup", "--repo", "sample", "--seat", "neon", "--packet"])
    assert c_pkt == 0
    assert pkt["placement"] == "zone_private"
    assert pkt["active_peers"] == []
    assert pkt["overlapping_freezes"] == []
    assert pkt["unread_messages"] == []
    assert pkt["eligible_reviews"] == []
    assert not (pub / ".hzm").exists()

    # Corrupted campaign item & alloc_state.json isolate cleanly into errors without crashing pickup.
    camp_dir = tmp_path / "audit_lane" / "seat_flags" / "sample" / "campaign"
    camp_dir.mkdir(parents=True)
    (camp_dir / "broken.json").write_text('{"id": "wrong"}', encoding="utf-8")
    alloc_dir = tmp_path / ".hzm"
    alloc_dir.mkdir(parents=True)
    (alloc_dir / "alloc_state.json").write_text("{bad json", encoding="utf-8")

    c_err, pkt_err = _run(tmp_path, ["pickup", "--repo", "sample", "--seat", "neon", "--packet"])
    assert c_err == 0
    assert pkt_err["eligible_reviews"] == []
    assert pkt_err["alloc_summary"] is None
    assert "campaign" in pkt_err["errors"]
    assert "alloc" in pkt_err["errors"]
    assert len(pkt_err["packet_sha256"]) == 64


def test_pickup_packet_minimal_lease_fallback_singleton_and_case_insensitive_seat(tmp_path, monkeypatch):
    import campaign as cp

    _clear_role_env(monkeypatch)
    monkeypatch.delenv("HZM_FREEZE_DIR", raising=False)
    monkeypatch.delenv("HZM_MATRIX_COORDS", raising=False)
    monkeypatch.delenv("HZM_ALLOC_FILE", raising=False)

    _workspace(tmp_path)

    def cp_run(*argv: str) -> None:
        with redirect_stdout(io.StringIO()):
            assert cp.main(["--root", str(tmp_path), "--json", *argv]) == 0

    # Three cross-family review-needed items:
    # 1. R35·T1 (must stay eligible despite mira's minimal SINGLETON:public_site lease and NEON's own lease)
    cp_run(
        "add", "--repo", "sample", "--seat", "mira-pinky", "--coord", "R35·T1", "--title", "Cell review",
        "--status", "in-progress", "--owner", "mira-pinky", "--review", "--id", "rev-r35-t1",
    )
    cp_run("review", "rev-r35-t1", "--repo", "sample", "--seat", "mira-pinky")

    # 2. R35·T2 (must be excluded by claude's overlapping minimal R35·T2 lease)
    cp_run(
        "add", "--repo", "sample", "--seat", "mira-pinky", "--coord", "R35·T2", "--title", "Frozen cell review",
        "--status", "in-progress", "--owner", "mira-pinky", "--review", "--id", "rev-r35-t2",
    )
    cp_run("review", "rev-r35-t2", "--repo", "sample", "--seat", "mira-pinky")

    # 3. SINGLETON:public_site (must be excluded by mira's matching minimal SINGLETON:public_site lease)
    cp_run(
        "add", "--repo", "sample", "--seat", "claude", "--coord", "SINGLETON:public_site", "--title", "Site release",
        "--status", "in-progress", "--owner", "claude", "--review", "--id", "rev-singleton",
    )
    cp_run("review", "rev-singleton", "--repo", "sample", "--seat", "claude")

    # Plant minimal leases omitting resolved_files (forces campaign.freeze_conflicts fallback path).
    leases = tmp_path / "audit_lane" / "matrix_freezes" / "leases"
    leases.mkdir(parents=True)
    for fname, seat_name, scopes in [
        ("singleton.json", "mira", ["SINGLETON:public_site"]),
        ("cell_other.json", "claude", ["R35·T2"]),
        ("cell_self_upper.json", "NEON", ["R35·T1"]),
    ]:
        (leases / fname).write_text(
            json.dumps(
                {
                    "schema_version": "harmonizer.matrix_freeze.v1",
                    "seat": seat_name,
                    "scopes": scopes,
                    "created_utc": "2020-01-01T00:00:00Z",
                    "expires_utc": "2099-01-01T00:00:00Z",
                    "note": "minimal lease without resolved_files",
                }
            ),
            encoding="utf-8",
        )

    code, pkt = _run(tmp_path, ["pickup", "--repo", "sample", "--seat", "neon", "--packet"])
    assert code == 0
    assert [r["id"] for r in pkt["eligible_reviews"]] == ["rev-r35-t1"]


def test_pickup_packet_my_run_my_items_role_warnings_delta_digest_and_global_unread(tmp_path, monkeypatch):
    import campaign as cp
    import seat_bus

    _clear_role_env(monkeypatch)
    monkeypatch.delenv("HZM_FREEZE_DIR", raising=False)
    monkeypatch.delenv("HZM_MATRIX_COORDS", raising=False)
    monkeypatch.delenv("HZM_ALLOC_FILE", raising=False)

    repo = _workspace(tmp_path)
    (repo / ".hzm").mkdir(exist_ok=True)
    big_delta = (
        "# Project Delta · sample\n\n"
        "## What changed\n"
        "- Shipped R38 packet exactness.\n"
        + "".join(f"- Old bullet {i}: " + ("z" * 160) + "\n" for i in range(15))
        + "\n## Carry forward\n"
        "- Never drop menu decisions.\n"
    )
    (repo / ".hzm" / "PROJECT_DELTA.md").write_text(big_delta, encoding="utf-8")

    # 1. Start an active run for neon -> my_run populated; also create a same-family auditor conflict.
    _, neon_run = _run(
        tmp_path, ["start", "--repo", "sample", "--seat", "neon", "--task", "Finish R38", "--coords", "R38·T1"]
    )
    _run(
        tmp_path,
        ["plant", "--repo", "sample", "--seat", "claude", "--knows", "Authored R34", "--role", "builder", "--coords", "R34·T3"],
    )
    _run(
        tmp_path,
        ["start", "--repo", "sample", "--seat", "claude-og", "--task", "Audit R34", "--role", "auditor", "--coords", "R34·T3"],
    )

    # 2. Campaign items: reserved for neon, owned in-progress by neon, claimed review by neon,
    #    and neon's own handed-off review-needed item (must NOT appear in my_items).
    def cp_run(*argv: str) -> None:
        with redirect_stdout(io.StringIO()):
            assert cp.main(["--root", str(tmp_path), "--json", *argv]) == 0

    cp_run("add", "--repo", "sample", "--seat", "claude", "--coord", "NEW:reserved", "--title", "Reserved item", "--id", "res-neon", "--for", "neon")
    cp_run("add", "--repo", "sample", "--seat", "neon", "--owner", "neon", "--coord", "NEW:active", "--title", "Active work", "--status", "in-progress", "--id", "act-neon")
    cp_run("add", "--repo", "sample", "--seat", "claude", "--owner", "claude", "--coord", "NEW:claimed-rev", "--title", "Claimed rev", "--status", "in-progress", "--review", "--id", "rev-claimed")
    cp_run("review", "rev-claimed", "--repo", "sample", "--seat", "claude")
    cp_run("claim", "rev-claimed", "--repo", "sample", "--seat", "neon")
    cp_run("add", "--repo", "sample", "--seat", "neon", "--owner", "neon", "--coord", "NEW:handed-off", "--title", "My handed off review", "--status", "in-progress", "--review", "--id", "own-handed-off")
    cp_run("review", "own-handed-off", "--repo", "sample", "--seat", "neon")

    # 3. 7 unread _global messages for neon (repo itself has ZERO channels!) -> capped at 5 + global_unread_omitted=2.
    for i in range(7):
        seat_bus.send_message(
            tmp_path,
            repo_arg="_global",
            from_seat="colin",
            to_seats=["neon"],
            channel="inbox--neon",
            kind="directive",
            priority="high",
            subject=f"Global directive {i}",
            body=f"Detailed global directive body {i}",
        )

    code, pkt = _run(tmp_path, ["pickup", "--repo", "sample", "--seat", "neon", "--packet"])
    assert code == 0
    assert pkt["my_run"] is not None
    assert pkt["my_run"]["run_id"] == neon_run["flag"]["run_id"]
    assert pkt["my_run"]["phase"] == "active"
    assert pkt["my_run"]["task"] == "Finish R38"

    assert {i["id"] for i in pkt["my_items"]} == {"res-neon", "act-neon", "rev-claimed"}
    assert "own-handed-off" not in {i["id"] for i in pkt["my_items"]}
    assert "own-handed-off" not in {r["id"] for r in pkt["eligible_reviews"]}

    assert len(pkt["role_warnings"]) == 1 and "claude-og" in pkt["role_warnings"][0]

    assert pkt["delta_state"] == "unchanged" or pkt["delta_state"] in {"unseen", "updated"}
    # neon started AFTER PROJECT_DELTA was created so delta_sha256 matches -> delta_digest is None.
    assert pkt["delta_state"] == "unchanged" and pkt["delta_digest"] is None

    assert pkt["unread_messages"] == []
    assert len(pkt["global_unread"]) == 5
    assert pkt["global_unread_omitted"] == 2
    assert pkt["global_unread"][-1]["subject"] == "Global directive 6"
    assert "body" not in pkt["global_unread"][0]

    # Updating PROJECT_DELTA triggers bounded delta_digest in --packet.
    (repo / ".hzm" / "PROJECT_DELTA.md").write_text(big_delta + "- Fresh rule.\n", encoding="utf-8")
    code2, pkt2 = _run(tmp_path, ["pickup", "--repo", "sample", "--seat", "neon", "--packet"])
    assert code2 == 0
    assert pkt2["delta_state"] == "updated"
    assert pkt2["delta_digest"] is not None and len(pkt2["delta_digest"]) <= 800
    assert "Never drop menu decisions." in pkt2["delta_digest"]

    # Text rendering includes all new sections cleanly.
    buf = io.StringIO()
    with redirect_stdout(buf):
        assert sf.main(["--root", str(tmp_path), "pickup", "--repo", "sample", "--seat", "neon", "--packet"]) == 0
    text = buf.getvalue()
    assert "Your open run" in text and "Finish R38" in text
    assert "[ROLE CHECK]" in text
    assert "Global unread (5) (+2 more):" in text
    assert "Your campaign items (3):" in text
    assert "--- PROJECT_DELTA digest ---" in text

    # Closing neon's run clears my_run back to None.
    _run(
        tmp_path,
        ["stop", "--repo", "sample", "--seat", "neon", "--run-id", neon_run["flag"]["run_id"], "--knows", "Done"],
    )
    _, pkt3 = _run(tmp_path, ["pickup", "--repo", "sample", "--seat", "neon", "--packet"])
    assert pkt3["my_run"] is None


def test_status_filters_and_no_git(tmp_path):
    _workspace(tmp_path)
    _, r1 = _run(tmp_path, ["start", "--repo", "sample", "--seat", "worker-a", "--task", "Done work"])
    _run(tmp_path, ["stop", "--repo", "sample", "--seat", "worker-a", "--run-id", r1["flag"]["run_id"], "--knows", "OK"])
    _run(tmp_path, ["start", "--repo", "sample", "--seat", "worker-b", "--task", "Active work"])

    c_act, st_act = _run(tmp_path, ["status", "--active-only"])
    assert c_act == 0
    assert len(st_act["repos"]) == 1
    assert set(st_act["repos"][0]["seats"]) == {"worker-b"}

    c_ng, st_ng = _run(tmp_path, ["status", "--no-git", "--repo", "sample"])
    assert c_ng == 0
    assert st_ng["repos"][0]["live_head"] is None
    assert st_ng["repos"][0]["seats"]["worker-b"]["history"] == "skipped"
    assert not st_ng["repos"][0]["seats"]["worker-b"]["behind"]


def test_explicit_incursion_depth_persists_and_validates(tmp_path):
    repo = _workspace(tmp_path)
    # Valid --depth D3 normalizes to int 3, shows in packet my_run & active_peers, and persists on stop
    c_start, r_start = _run(
        tmp_path,
        [
            "start",
            "--repo",
            "sample",
            "--seat",
            "neon",
            "--task",
            "Deep audit",
            "--mode",
            "gsd",
            "--role",
            "builder",
            "--depth",
            "D3",
        ],
    )
    assert c_start == 0
    assert r_start["flag"]["depth"] == 3

    c_pkt, pkt = _run(tmp_path, ["pickup", "--repo", "sample", "--seat", "neon", "--packet"])
    assert c_pkt == 0
    assert pkt["my_run"]["depth"] == 3

    c_peer, peer_pkt = _run(tmp_path, ["pickup", "--repo", "sample", "--seat", "mira", "--packet"])
    assert c_peer == 0
    assert peer_pkt["active_peers"][0]["depth"] == 3

    c_stop, r_stop = _run(
        tmp_path,
        [
            "stop",
            "--repo",
            "sample",
            "--seat",
            "neon",
            "--run-id",
            r_start["flag"]["run_id"],
            "--knows",
            "Audited cleanly",
        ],
    )
    assert c_stop == 0
    assert r_stop["flag"]["depth"] == 3

    c_st, st = _run(tmp_path, ["status", "--no-git", "--repo", "sample"])
    assert c_st == 0
    assert st["repos"][0]["seats"]["neon"]["depth"] == 3

    # Invalid depth rejected cleanly
    c_bad, bad = _run(
        tmp_path,
        ["plant", "--repo", "sample", "--seat", "mira", "--knows", "Bad depth", "--depth", "5"],
    )
    assert c_bad != 0
    assert "Invalid depth" in bad["error"]

    # Corrupt boolean depth on disk fails closed in _read_flag
    flag_path = repo / ".hzm" / "seats" / "neon.json"
    raw = json.loads(flag_path.read_text(encoding="utf-8"))
    raw["depth"] = True
    flag_path.write_text(json.dumps(raw), encoding="utf-8")
    c_corrupt, corrupt = _run(tmp_path, ["pickup", "--repo", "sample", "--seat", "mira", "--packet"])
    assert c_corrupt != 0
    assert "Invalid depth" in corrupt["error"]


def test_pickup_packet_caps_huge_open_threads_and_flags_concurrent_active(tmp_path, monkeypatch):
    _clear_role_env(monkeypatch)
    monkeypatch.delenv("HZM_FREEZE_DIR", raising=False)
    monkeypatch.delenv("HZM_ALLOC_FILE", raising=False)
    _workspace(tmp_path, visibility="private")
    (tmp_path / "audit_lane").mkdir(exist_ok=True)

    # Seed two concurrently active peers, one with 80 long open_threads (mirrors real 15 KB bloat case).
    huge_opens = [f"Thread #{i:03d}: " + ("detail " * 30) for i in range(80)]
    c1, _ = _run(
        tmp_path,
        [
            "start",
            "--repo",
            "sample",
            "--seat",
            "mira",
            "--task",
            "Large matrix sweep",
            "--open",
            *huge_opens,
        ],
    )
    assert c1 == 0
    c2, _ = _run(
        tmp_path,
        ["start", "--repo", "sample", "--seat", "claude-2", "--task", "Parallel edit"],
    )
    assert c2 == 0

    c_pk, pkt = _run(tmp_path, ["pickup", "--repo", "sample", "--seat", "claude", "--packet"])
    assert c_pk == 0
    peers = {p["seat"]: p for p in pkt["active_peers"]}
    assert len(peers["mira"]["open_threads"]) == sf._PACKET_MAX_OPEN_THREADS
    assert peers["mira"]["open_threads_omitted"] == 80 - sf._PACKET_MAX_OPEN_THREADS
    assert all(len(t) <= sf._PACKET_OPEN_THREAD_MAX_CHARS for t in peers["mira"]["open_threads"])
    assert pkt.get("concurrent_active_seats") == ["claude-2", "mira"]

    # Hard byte budget on both JSON and rendered text pickup packets.
    json_bytes = len(json.dumps(pkt, ensure_ascii=False).encode("utf-8"))
    assert json_bytes < 8192, f"pickup JSON bloated: {json_bytes} bytes"
    buf = io.StringIO()
    with redirect_stdout(buf):
        assert sf.main(["--root", str(tmp_path), "pickup", "--repo", "sample", "--seat", "claude", "--packet"]) == 0
    text_out = buf.getvalue()
    assert len(text_out.encode("utf-8")) < 4096
    assert "(+77 more; full pickup)" in text_out
    assert "[CONCURRENT ACTIVE]" in text_out


def test_delta_digest_preserves_rejected_hypotheses_bounded() -> None:
    text = (
        "# Project delta · sample\n"
        "`schema_version: harmonizer.project_delta.v1`\n\n"
        "## What changed\n"
        "- Added v2 parser.\n"
        "- Added smoke check.\n"
        "- Older bullet omitted.\n\n"
        "## Rejected\n"
        "- Fixed 1% lapse on unanchored tau — biased beta and hit R-hat 1.53.\n"
        "- Whitespace hypothesis — whitespace-only control passed.\n"
        "- Third rejected hypothesis omitted from compact digest.\n\n"
        "## Carry forward\n"
        "Keep tests green.\n"
    )
    digest = sf._delta_digest(text, max_chars=800)
    assert "## Rejected" in digest
    assert "Fixed 1% lapse on unanchored tau" in digest
    assert "Whitespace hypothesis" in digest
    assert "Third rejected hypothesis" not in digest
    assert "Keep tests green." in digest
    assert len(digest) <= 800







