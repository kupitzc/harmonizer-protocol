"""Unit and end-to-end worktree tests for tools/swarm_ctl.py hierarchical scaling.

Covers depth/child/total/concurrency caps, halt circuit breaker, Wave 0 disjointness,
Mira's 3 oversight acceptance checks:
  1. Async provider pending lifetime, concurrency lock, PENDING wave, idempotent completion.
  2. Durable write-worker artifact capture (tracked edit + untracked new file) recovered by
     a fresh integrator even after the worktree slot is recycled and reused, plus scope violation retention.
  3. Identical write-scope enforcement on direct spawn and fanout, envelope owned_files propagation,
     and uniform read-only isolation boundary for auditors.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import cross_invoke
import pytest
import swarm_ctl
import worktree_pool


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    for args in (
        ["init"],
        ["config", "user.email", "test@example.com"],
        ["config", "user.name", "Test User"],
    ):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
    (repo / "README.md").write_text("# test repo\n", encoding="utf-8")
    (repo / "tracked.txt").write_text("line 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)


def _setup_workspace(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "demo_repo"
    _init_git_repo(repo)
    (tmp_path / "audit_lane").mkdir()
    manifest = {"projects": [{"id": "demo-repo", "path": "demo_repo", "visibility": "private"}]}
    (tmp_path / "projects.json").write_text(json.dumps(manifest), encoding="utf-8")

    mock_script = tmp_path / "mock_worker.py"
    mock_script.write_text(
        "import json, os, sys\n"
        "prompt = sys.stdin.read()\n"
        "print(json.dumps({'result': f'OK seat={os.environ.get(\"HZM_SEAT\")} depth={os.environ.get(\"HZM_CALL_DEPTH\")}'}))\n",
        encoding="utf-8",
        newline="\n",
    )
    for seat, fam in (("neon", "google"), ("claude", "anthropic"), ("mira", "openai"), ("worker-1", "openai"), ("worker-2", "anthropic")):
        cross_invoke.register_adapter(
            tmp_path,
            cross_invoke.AdapterSpec(
                seat=seat,
                driver="command",
                model_family=fam,
                hosting="cloud",
                supports_write=True,
                enforceable_read_only=True,
                cmd_template=["{python}", str(mock_script)],
            ),
        )
    return tmp_path, repo


def test_patch_inventory_includes_worker_commits_and_literal_git_names(tmp_path: Path) -> None:
    _, repo = _setup_workspace(tmp_path)
    base = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    names = [".notes", "notes", "small arrow →.txt"]
    for name in names:
        (repo / name).write_text(name, encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "--all"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "Record worker edits"], check=True)
    artifact = swarm_ctl.collect_worktree_artifact(repo, base, tmp_path / "result", names)
    assert artifact["scope_ok"]
    assert artifact["all_touched"] == sorted(names)
    assert len(artifact["owned_files"]) == 3


def test_hierarchical_depth_child_total_and_halt_caps(tmp_path: Path) -> None:
    root, _repo = _setup_workspace(tmp_path)

    init = swarm_ctl.init_swarm(
        root,
        swarm_id="alpha",
        repo_arg="demo-repo",
        lead_seat="neon",
        authorized_by="colin",
        objective="Test hierarchical scaling caps",
        max_depth=2,
        max_children=2,
        max_total_runs=4,
        max_concurrency=2,
        shared_singletons=["README.md"],
    )
    assert init["status"] == "PASS"

    s1 = swarm_ctl.spawn_worker(
        root,
        swarm_id="alpha",
        repo_arg="demo-repo",
        from_seat="neon",
        to_seat="mira",
        role="builder",
        mode="read-only",
        max_nested=1,
        prompt="Coordinate shard",
    )
    assert s1["depth"] == 1
    assert s1["status"] == "COMPLETED"

    s2 = swarm_ctl.spawn_worker(
        root,
        swarm_id="alpha",
        repo_arg="demo-repo",
        from_seat="mira",
        to_seat="claude",
        role="auditor",
        mode="read-only",
        parent_node_id=s1["node_id"],
        max_nested=0,
        prompt="Audit shard",
    )
    assert s2["depth"] == 2
    assert s2["status"] == "COMPLETED"

    with pytest.raises(cross_invoke.PolicyRefusalError, match="child cap"):
        swarm_ctl.spawn_worker(
            root,
            swarm_id="alpha",
            repo_arg="demo-repo",
            from_seat="mira",
            to_seat="worker-2",
            parent_node_id=s1["node_id"],
            prompt="Exceed parent nested cap",
        )

    with pytest.raises(cross_invoke.PolicyRefusalError):
        swarm_ctl.spawn_worker(
            root,
            swarm_id="alpha",
            repo_arg="demo-repo",
            from_seat="claude",
            to_seat="worker-1",
            parent_node_id=s2["node_id"],
            prompt="Too deep",
        )

    # Finding 3: direct spawn enforces same non-empty owned_files + singleton rules as fanout
    with pytest.raises(cross_invoke.PolicyRefusalError, match="non-empty owned_files"):
        swarm_ctl.spawn_worker(
            root,
            swarm_id="alpha",
            repo_arg="demo-repo",
            from_seat="neon",
            to_seat="worker-1",
            mode="workspace-write",
            owned_files=[],
            prompt="Undeclared write",
        )

    with pytest.raises(cross_invoke.PolicyRefusalError, match="shared_singletons"):
        swarm_ctl.spawn_worker(
            root,
            swarm_id="alpha",
            repo_arg="demo-repo",
            from_seat="neon",
            to_seat="worker-1",
            mode="workspace-write",
            owned_files=["README.md"],
            prompt="Illegal singleton edit",
        )

    # Dry-run envelope propagates owned_files explicitly
    dr = swarm_ctl.spawn_worker(
        root,
        swarm_id="alpha",
        repo_arg="demo-repo",
        from_seat="neon",
        to_seat="worker-1",
        mode="workspace-write",
        owned_files=["tracked.txt"],
        prompt="Scoped edit",
        dry_run=True,
    )
    assert "owned_files=tracked.txt" in dr["receipt"]["envelope_preview"]

    swarm_ctl.halt_swarm(root, swarm_id="alpha", repo_arg="demo-repo", by_seat="colin", reason="Budget stop")
    with pytest.raises(cross_invoke.PolicyRefusalError, match="halted"):
        swarm_ctl.spawn_worker(
            root,
            swarm_id="alpha",
            repo_arg="demo-repo",
            from_seat="neon",
            to_seat="worker-1",
            prompt="Should be blocked",
        )

    tree = swarm_ctl.inspect_tree(root, swarm_id="alpha", repo_arg="demo-repo")
    assert tree["swarm_status"] == "halted"
    assert tree["budget"]["runs_used"] == 2
    assert tree["budget"]["depth_used"] == 2


def test_async_job_holds_capacity_and_worktree_until_idempotent_complete(tmp_path: Path) -> None:
    """Mira Acceptance Check 1: capacity 1, fake async provider holds job open; double complete releases once."""
    root, repo = _setup_workspace(tmp_path)
    worktree_pool.warm_pool(repo, count=2)

    async_mock = tmp_path / "mock_async.py"
    async_mock.write_text(
        "import json; print(json.dumps({'async': True, 'handle': 'remote-job-101'}))\n",
        encoding="utf-8",
        newline="\n",
    )
    cross_invoke.register_adapter(
        root,
        cross_invoke.AdapterSpec(
            seat="async-mira",
            driver="command",
            model_family="openai",
            hosting="cloud",
            supports_write=True,
            enforceable_read_only=True,
            cmd_template=["{python}", str(async_mock)],
        ),
    )

    swarm_ctl.init_swarm(
        root,
        swarm_id="async-cap1",
        repo_arg="demo-repo",
        lead_seat="neon",
        authorized_by="colin",
        objective="Verify async pending lifecycle at concurrency=1",
        max_depth=2,
        max_children=4,
        max_total_runs=6,
        max_concurrency=1,
    )

    # Wave with 1 async shard must return PENDING (NOT PASS) and hold capacity & worktree
    wave = swarm_ctl.fanout_wave(
        root,
        swarm_id="async-cap1",
        repo_arg="demo-repo",
        from_seat="neon",
        shards=[
            {
                "id": "s1",
                "seat": "async-mira",
                "mode": "workspace-write",
                "owned_files": ["tracked.txt"],
                "worktree": True,
                "prompt": "Async job 1",
            }
        ],
    )
    assert wave["status"] == "PENDING"
    assert wave["pending_count"] == 1
    node_id = wave["results"][0]["node_id"]
    assert wave["results"][0]["provider_handle"] == "remote-job-101"

    # Dashboard shows 1 in-flight pending async job; worktree pool shows 1 busy slot
    tree = swarm_ctl.inspect_tree(root, swarm_id="async-cap1", repo_arg="demo-repo")
    assert tree["budget"]["active_running"] == 1
    assert tree["budget"]["pending_async"] == 1
    assert worktree_pool.pool_status(repo)["busy"] == 1

    # Second spawn is refused while first job stays open
    with pytest.raises(cross_invoke.PolicyRefusalError, match="max_concurrency=1"):
        swarm_ctl.spawn_worker(
            root,
            swarm_id="async-cap1",
            repo_arg="demo-repo",
            from_seat="neon",
            to_seat="claude",
            prompt="Should be blocked by capacity 1",
        )

    # Delivering completion twice releases the slot exactly once (idempotent)
    c1 = swarm_ctl.complete_node(
        root,
        swarm_id="async-cap1",
        repo_arg="demo-repo",
        node_id=node_id,
        status="completed",
        reply_text="Remote job done.",
    )
    assert c1["already_terminal"] is False
    assert c1["worktree_released"] is True
    assert worktree_pool.pool_status(repo)["busy"] == 0

    c2 = swarm_ctl.complete_node(
        root,
        swarm_id="async-cap1",
        repo_arg="demo-repo",
        node_id=node_id,
        status="completed",
        reply_text="Duplicate callback.",
    )
    assert c2["already_terminal"] is True
    assert c2["worktree_released"] is False

    # Capacity is now free for a subsequent spawn
    s_next = swarm_ctl.spawn_worker(
        root,
        swarm_id="async-cap1",
        repo_arg="demo-repo",
        from_seat="neon",
        to_seat="claude",
        prompt="Runs cleanly after completion",
    )
    assert s_next["status"] == "COMPLETED"
    worktree_pool.prune_pool(repo)


def test_durable_write_artifact_survives_slot_reuse_and_enforces_scope(tmp_path: Path) -> None:
    """Mira Acceptance Check 2 & 3: tracked edit + new file recovered after slot reuse; scope breach retained."""
    root, repo = _setup_workspace(tmp_path)
    worktree_pool.warm_pool(repo, count=1)

    # Worker 1 edits tracked.txt AND creates new_file.py inside its worktree
    writer_ok = tmp_path / "writer_ok.py"
    writer_ok.write_text(
        "import json, pathlib\n"
        "pathlib.Path('tracked.txt').write_text('line 1\\nline 2 from shard\\n', encoding='utf-8')\n"
        "pathlib.Path('new_file.py').write_text('VALUE = 42\\n', encoding='utf-8')\n"
        "print(json.dumps({'result': 'Edited tracked.txt and added new_file.py'}))\n",
        encoding="utf-8",
        newline="\n",
    )
    # Worker 2 violates scope by editing README.md (not in owned_files)
    writer_bad = tmp_path / "writer_bad.py"
    writer_bad.write_text(
        "import json, pathlib\n"
        "pathlib.Path('tracked.txt').write_text('ok\\n', encoding='utf-8')\n"
        "pathlib.Path('README.md').write_text('HIJACKED\\n', encoding='utf-8')\n"
        "print(json.dumps({'result': 'Touched README illegally'}))\n",
        encoding="utf-8",
        newline="\n",
    )
    cross_invoke.register_adapter(
        root,
        cross_invoke.AdapterSpec(
            seat="writer-ok", driver="command", model_family="openai", hosting="cloud",
            supports_write=True, cmd_template=["{python}", str(writer_ok)],
        ),
    )
    cross_invoke.register_adapter(
        root,
        cross_invoke.AdapterSpec(
            seat="writer-bad", driver="command", model_family="anthropic", hosting="cloud",
            supports_write=True, cmd_template=["{python}", str(writer_bad)],
        ),
    )

    swarm_ctl.init_swarm(
        root,
        swarm_id="durable",
        repo_arg="demo-repo",
        lead_seat="neon",
        authorized_by="colin",
        objective="Verify durable patch capture across slot reuse",
        max_depth=2,
        max_children=4,
        max_total_runs=6,
        max_concurrency=2,
    )

    # 1. Run scoped write worker in slot-01 -> collects durable patch + recycles slot-01
    res1 = swarm_ctl.spawn_worker(
        root,
        swarm_id="durable",
        repo_arg="demo-repo",
        from_seat="neon",
        to_seat="writer-ok",
        mode="workspace-write",
        owned_files=["tracked.txt", "new_file.py"],
        use_worktree=True,
        prompt="Update tracked.txt and create new_file.py",
    )
    assert res1["status"] == "COMPLETED"
    art = res1["artifact"]
    assert art is not None and art["scope_ok"] is True
    assert set(art["all_touched"]) == {"tracked.txt", "new_file.py"}
    assert worktree_pool.pool_status(repo)["idle"] == 1

    # 2. Reuse the EXACT same slot-01 for another worker so the slot folder is wiped/reused
    res_reuse = swarm_ctl.spawn_worker(
        root,
        swarm_id="durable",
        repo_arg="demo-repo",
        from_seat="neon",
        to_seat="worker-1",
        mode="read-only",
        use_worktree=True,
        prompt="Reuse slot-01",
    )
    assert res_reuse["status"] == "COMPLETED"

    # 3. Fresh integrator clone applies ONLY the saved artifact from res1 -> recovers BOTH files!
    integrator = tmp_path / "integrator_clone"
    subprocess.run(["git", "clone", str(repo), str(integrator)], check=True, capture_output=True)
    applied = swarm_ctl.apply_artifact(integrator, Path(art["artifact_dir"]))
    assert applied["applied"] is True
    assert "line 2 from shard" in (integrator / "tracked.txt").read_text(encoding="utf-8")
    assert (integrator / "new_file.py").read_text(encoding="utf-8") == "VALUE = 42\n"

    # 4. Out-of-scope write worker -> flagged SCOPE_VIOLATION, slot retained dirty, apply refused!
    res_bad = swarm_ctl.spawn_worker(
        root,
        swarm_id="durable",
        repo_arg="demo-repo",
        from_seat="neon",
        to_seat="writer-bad",
        mode="workspace-write",
        owned_files=["tracked.txt"],
        use_worktree=True,
        prompt="Only touch tracked.txt",
    )
    assert res_bad["status"] == "SCOPE_VIOLATION"
    assert res_bad["artifact"]["scope_ok"] is False
    assert "README.md" in res_bad["artifact"]["unauthorized_files"]
    assert worktree_pool.pool_status(repo)["busy"] == 1  # Slot retained dirty!
    with pytest.raises(cross_invoke.PolicyRefusalError, match="scope-violating"):
        swarm_ctl.apply_artifact(integrator, Path(res_bad["artifact"]["artifact_dir"]))

    worktree_pool.prune_pool(repo, force=True)


def test_auditor_snapshot_isolation_for_unenforced_adapter(tmp_path: Path) -> None:
    """Mira Acceptance Check 3: unenforced adapter refused directly, allowed with isolated --worktree snapshot."""
    root, repo = _setup_workspace(tmp_path)
    cross_invoke.register_adapter(
        root,
        cross_invoke.AdapterSpec(
            seat="gemini-like",
            driver="command",
            model_family="openai",
            hosting="cloud",
            enforceable_read_only=False,
            cmd_template=["{python}", "-c", "import json; print(json.dumps({'result': 'SNAPSHOT_AUDIT_OK'}))"],
        ),
    )
    swarm_ctl.init_swarm(
        root,
        swarm_id="audit-iso",
        repo_arg="demo-repo",
        lead_seat="neon",
        authorized_by="colin",
        objective="Verify auditor read-only isolation",
    )

    # Without isolated snapshot -> refused
    with pytest.raises(cross_invoke.PolicyRefusalError, match="lacks enforceable read-only"):
        swarm_ctl.spawn_worker(
            root,
            swarm_id="audit-iso",
            repo_arg="demo-repo",
            from_seat="neon",
            to_seat="gemini-like",
            role="auditor",
            mode="read-only",
            use_worktree=False,
            prompt="Audit",
        )

    # With isolated worktree snapshot -> succeeds and leaves primary repo untouched
    res = swarm_ctl.spawn_worker(
        root,
        swarm_id="audit-iso",
        repo_arg="demo-repo",
        from_seat="neon",
        to_seat="gemini-like",
        role="auditor",
        mode="read-only",
        use_worktree=True,
        prompt="Audit in snapshot",
    )
    assert res["status"] == "COMPLETED"
    assert res["receipt"]["isolated_readonly_snapshot"] is True
    worktree_pool.prune_pool(repo)


def test_wave0_disjoint_fanout_and_worktree_pool_isolation(tmp_path: Path) -> None:
    root, repo = _setup_workspace(tmp_path)
    worktree_pool.warm_pool(repo, count=2)

    swarm_ctl.init_swarm(
        root,
        swarm_id="wave-wt",
        repo_arg="demo-repo",
        lead_seat="neon",
        authorized_by="colin",
        objective="Parallel isolated worktree fanout",
        max_depth=2,
        max_children=4,
        max_total_runs=6,
        max_concurrency=2,
        shared_singletons=["README.md"],
    )

    with pytest.raises(cross_invoke.PolicyRefusalError, match="Wave 0 file collision"):
        swarm_ctl.fanout_wave(
            root,
            swarm_id="wave-wt",
            repo_arg="demo-repo",
            from_seat="neon",
            shards=[
                {"id": "s1", "seat": "worker-1", "mode": "workspace-write", "owned_files": ["a.py", "shared.py"], "prompt": "p1"},
                {"id": "s2", "seat": "worker-2", "mode": "workspace-write", "owned_files": ["shared.py", "b.py"], "prompt": "p2"},
            ],
        )

    res = swarm_ctl.fanout_wave(
        root,
        swarm_id="wave-wt",
        repo_arg="demo-repo",
        from_seat="neon",
        shards=[
            {"id": "s1", "seat": "worker-1", "mode": "workspace-write", "owned_files": ["a.py"], "worktree": True, "prompt": "Edit a.py"},
            {"id": "s2", "seat": "worker-2", "mode": "workspace-write", "owned_files": ["b.py"], "worktree": True, "prompt": "Edit b.py"},
        ],
    )
    assert res["status"] == "PASS"
    assert res["shard_count"] == 2
    assert worktree_pool.pool_status(repo)["busy"] == 0
    assert worktree_pool.pool_status(repo)["idle"] == 2
    worktree_pool.prune_pool(repo)
