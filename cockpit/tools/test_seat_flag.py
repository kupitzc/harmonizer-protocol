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
