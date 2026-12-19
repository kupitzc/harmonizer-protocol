#!/usr/bin/env python3
"""Hierarchical swarm orchestrator & sub-agent scaling governor (harmonizer.swarm.v1).

Coordinates multi-seat / hierarchical sub-agent waves on top of seat_bus, cross_invoke,
alloc_watch, and worktree_pool with hard structural scaling caps:
- max_depth (default 2, hard ceiling 4): prevents runaway recursive spawning
- max_children (default 4 per parent node): bounds branching factor
- max_total_runs (default 12 per swarm): hard token/quota circuit breaker
- max_concurrency (default 3 simultaneous in-flight runs, including dispatched_async)
- ancestor-cycle blocking: prevents A -> B -> A infinite ping-pong
- identical write-scope enforcement on both direct `spawn` and `fanout` (required owned_files,
  singleton protection, post-run diff verification against owned_files)
- durable artifact capture (changes.patch + manifest.json + SHA-256) BEFORE recycling any
  pooled write worktree, retaining the slot dirty if artifact collection fails or scope fails
- idempotent `complete` and `reconcile` for delayed async provider completions
- isolated read-only snapshot worktrees for read-only auditors lacking launch-time sandboxing
- instant halt circuit breaker (`swarm_ctl.py halt`)

Usage:
  python -B tools/swarm_ctl.py init      --swarm <id> --repo <id> --lead neon --authorized-by colin --objective "..."
  python -B tools/swarm_ctl.py spawn     --swarm <id> --repo <id> --from neon --to claude --role auditor --prompt "..." [--dry-run]
  python -B tools/swarm_ctl.py fanout    --swarm <id> --repo <id> --from neon --spec shards.json [--dry-run]
  python -B tools/swarm_ctl.py complete  --swarm <id> --repo <id> --node <node_id> --status completed|failed|cancelled
  python -B tools/swarm_ctl.py reconcile --swarm <id> --repo <id>
  python -B tools/swarm_ctl.py apply     --repo <id> --artifact <artifact_dir>
  python -B tools/swarm_ctl.py tree      --swarm <id> --repo <id> [--json]
  python -B tools/swarm_ctl.py halt      --swarm <id> --repo <id> --by colin --reason "..."
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path, PureWindowsPath
from typing import Any

import alloc_watch
import cross_invoke
import seat_bus
import worktree_pool
from cross_invoke import HARD_MAX_DEPTH, PolicyRefusalError
from hzm_paths import (
    GLOBAL_REPO_ID,
    atomic_write_json,
    check_safe_text,
    clean_seat,
    clean_slug,
    discover_root,
    file_lock,
    resolve_repo,
    runs_dir,
    swarm_channel,
    swarm_root,
    use_utf8_output,
    utc_compact_str,
    utc_now_str,
)

SWARM_SCHEMA = "harmonizer.swarm.v1"
ARTIFACT_SCHEMA = "harmonizer.shard_artifact.v1"
HARD_MAX_TOTAL_RUNS = 64
HARD_MAX_CONCURRENCY = 8

IN_FLIGHT_STATUSES = frozenset({"running", "dispatched_async"})
MANUAL_WAIT_STATUSES = frozenset({"queued_manual"})
TERMINAL_STATUSES = frozenset({"completed", "failed", "timeout", "cancelled", "scope_violation"})


def _swarm_paths(root: Path, repo_arg: str | None, swarm_id: str) -> tuple[str, Path, str, Path, Path, str]:
    sid = clean_slug(swarm_id, "swarm id")
    repo_id, repo_path, vis = resolve_repo(root, repo_arg)
    sroot, placement = swarm_root(root, repo_id, repo_path, vis)
    ledger = sroot / f"{sid}.json"
    lock = sroot / f"{sid}.lock"
    return repo_id, repo_path, vis, ledger, lock, placement


def _norm_rel_path(raw: str) -> str:
    cleaned = raw.replace("\\", "/")
    parts = cleaned.split("/")
    if PureWindowsPath(cleaned).anchor or ".." in parts or not cleaned.strip():
        raise ValueError(f"Invalid relative shard path: {raw!r}")
    rel = "/".join(part for part in parts if part not in {"", "."})
    if not rel:
        raise ValueError(f"Invalid relative shard path: {raw!r}")
    return rel.lower() if os.name == "nt" else rel


def _load_ledger(ledger_path: Path) -> dict[str, Any]:
    if not ledger_path.is_file():
        raise ValueError(f"Swarm ledger not found: {ledger_path.stem}. Run `swarm_ctl.py init` first.")
    data = json.loads(ledger_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schema_version") != SWARM_SCHEMA:
        raise ValueError(f"Malformed swarm ledger: {ledger_path.name}")
    return data


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if check and proc.returncode != 0:
        msg = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"git {' '.join(args)} failed ({proc.returncode}): {msg}")
    return proc


def _git_paths(wt_path: Path, *args: str, env: dict[str, str] | None = None) -> set[str]:
    proc = subprocess.run(["git", "-C", str(wt_path), *args], capture_output=True, check=False, env=env)
    if proc.returncode:
        raise RuntimeError(proc.stderr.decode("utf-8", "replace").strip())
    files = {p.decode("utf-8") for p in proc.stdout.split(b"\0") if p}
    if any("\\" in path for path in files):
        raise ValueError("A literal backslash in a Git filename cannot identify a portable shard path")
    return files


def collect_worktree_artifact(
    wt_path: Path,
    base_commit: str,
    artifact_dir: Path,
    owned_files: list[str],
) -> dict[str, Any]:
    """Capture modified tracked files + new untracked files as a verified patch BEFORE slot recycle."""
    artifact_dir.mkdir(parents=True, exist_ok=True)
    untracked = _git_paths(wt_path, "ls-files", "--others", "--exclude-standard", "-z")
    _git(wt_path, "add", "-A")
    tree = _git(wt_path, "write-tree").stdout.strip()
    # Both the manifest and the patch describe these same immutable trees.
    touched = _git_paths(wt_path, "diff", "--no-renames", "--name-only", "-z", base_commit, tree, "--")
    all_touched = sorted(touched)
    norm_owned = {_norm_rel_path(p) for p in owned_files}
    unauthorized = sorted(p for p in all_touched if _norm_rel_path(p) not in norm_owned)

    diff_proc = subprocess.run(
        ["git", "-C", str(wt_path), "diff", "--no-ext-diff", "--no-textconv", "--no-renames",
         "--binary", base_commit, tree, "--"],
        check=False,
        capture_output=True,
    )
    if diff_proc.returncode != 0:
        raise RuntimeError(f"git diff --cached failed ({diff_proc.returncode}): {diff_proc.stderr.decode('utf-8', 'replace')}")

    patch_bytes = diff_proc.stdout
    patch_path = artifact_dir / "changes.patch"
    patch_path.write_bytes(patch_bytes)
    patch_sha = hashlib.sha256(patch_bytes).hexdigest()

    # Verify the written file bytes immediately
    if hashlib.sha256(patch_path.read_bytes()).hexdigest() != patch_sha:
        raise OSError("Patch verification mismatch immediately after write")

    manifest = {
        "schema_version": ARTIFACT_SCHEMA,
        "base_commit": base_commit,
        "owned_files": sorted(norm_owned),
        "tracked_changed": sorted(touched - untracked),
        "untracked_added": sorted(touched & untracked),
        "all_touched": all_touched,
        "unauthorized_files": unauthorized,
        "scope_ok": len(unauthorized) == 0,
        "has_changes": len(patch_bytes) > 0,
        "patch_file": "changes.patch",
        "patch_bytes": len(patch_bytes),
        "patch_sha256": patch_sha,
        "collected_utc": utc_now_str(),
    }
    atomic_write_json(artifact_dir / "manifest.json", manifest)
    return {
        **manifest,
        "artifact_dir": str(artifact_dir),
        "patch_path": str(patch_path),
        "manifest_path": str(artifact_dir / "manifest.json"),
    }


def apply_artifact(target_repo: Path, artifact_dir: Path) -> dict[str, Any]:
    """Verify SHA-256 and apply a collected shard patch into an integrator checkout."""
    manifest_path = artifact_dir / "manifest.json"
    if not manifest_path.is_file():
        raise ValueError(f"Missing artifact manifest: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("schema_version") != ARTIFACT_SCHEMA:
        raise ValueError(f"Malformed artifact manifest: {manifest_path}")
    if not manifest.get("scope_ok", False):
        raise PolicyRefusalError(
            f"Refusing to apply scope-violating artifact (unauthorized files: {manifest.get('unauthorized_files')})"
        )
    if manifest.get("patch_file") != "changes.patch":
        raise ValueError("Unexpected shard patch filename")
    patch_path = artifact_dir / "changes.patch"
    patch_bytes = patch_path.read_bytes()
    if hashlib.sha256(patch_bytes).hexdigest() != manifest["patch_sha256"]:
        raise ValueError("Artifact patch SHA-256 verification failed")
    if not patch_bytes:
        return {"status": "PASS", "action": "apply", "applied": False, "all_touched": []}
    # Older v1 manifests only counted dirty files. Validate even those patches on an isolated Git index.
    base = manifest["base_commit"]
    if not isinstance(base, str) or not base or base.startswith("-"):
        raise ValueError("Invalid artifact base commit")
    if _git(target_repo, "rev-parse", "--verify", f"{base}^{{tree}}", check=False).returncode:
        base = "HEAD"
    git = ["git", "-C", str(target_repo)]
    with tempfile.TemporaryDirectory(prefix="hzm-review-index-") as tmp:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(tmp) / "index")}
        for command, data in [(["read-tree", base], None), (["apply", "--cached", "-"], patch_bytes)]:
            check = subprocess.run([*git, *command], input=data, env=env, capture_output=True, check=False)
            if check.returncode:
                raise ValueError(f"Cannot verify shard patch: {check.stderr.decode('utf-8', 'replace').strip()}")
        paths = _git_paths(target_repo, "diff", "--cached", "--no-renames", "--name-only", "-z", base, "--", env=env)
        owned = {_norm_rel_path(p) for p in manifest["owned_files"]}
        if any(_norm_rel_path(p) not in owned for p in paths):
            raise PolicyRefusalError("Shard patch includes files outside its declared scope")
        # Resolve a prospective three-way merge on a disposable index first.
        # A real conflict must leave the integrator's files and index intact.
        staged = _git(target_repo, "write-tree", check=False)
        options = []
        if staged.returncode == 0:
            prepare = subprocess.run([*git, "read-tree", staged.stdout.strip()], env=env, capture_output=True, check=False)
            if prepare.returncode == 0:
                trial = subprocess.run([*git, "apply", "--cached", "--3way", "-"], input=patch_bytes,
                                       env=env, capture_output=True, check=False)
                if trial.returncode == 0:
                    preview = subprocess.run([*git, "apply", "--3way", "--check", "-"], input=patch_bytes,
                                             capture_output=True, check=False)
                    if preview.returncode == 0:
                        options = ["--3way"]
    proc = subprocess.run([*git, "apply", *options, "-"], input=patch_bytes, capture_output=True, check=False)
    if proc.returncode:
        raise RuntimeError(f"git apply failed: {proc.stderr.decode('utf-8', 'replace').strip()}")
    return {
        "status": "PASS",
        "action": "apply",
        "applied": True,
        "target_repo": str(target_repo),
        "all_touched": sorted(paths),
        "patch_sha256": manifest["patch_sha256"],
    }


def _validate_write_scope(
    *,
    mode: str,
    owned_files: list[str],
    singletons: set[str],
    in_flight_nodes: list[dict[str, Any]],
    shard_label: str = "spawn",
) -> list[str]:
    """Single shared write-scope validator used identically by both direct spawn and fanout."""
    norm_owned = [_norm_rel_path(p) for p in owned_files]
    if mode != "workspace-write":
        return norm_owned
    if not norm_owned:
        raise PolicyRefusalError(f"Write worker {shard_label!r} must declare non-empty owned_files.")
    bad_singletons = sorted(set(norm_owned) & singletons)
    if bad_singletons:
        raise PolicyRefusalError(f"Write worker {shard_label!r} touches Integrator-only shared_singletons: {bad_singletons}")
    for other in in_flight_nodes:
        if other.get("mode") != "workspace-write":
            continue
        overlap = sorted(set(norm_owned) & set(other.get("owned_files") or []))
        if overlap:
            raise PolicyRefusalError(
                f"Owned file collision with in-flight node {other['node_id']!r}: {overlap}"
            )
    return norm_owned


def init_swarm(
    root: Path,
    *,
    swarm_id: str,
    repo_arg: str | None,
    lead_seat: str,
    authorized_by: str,
    objective: str,
    max_depth: int = 2,
    max_children: int = 4,
    max_total_runs: int = 12,
    max_concurrency: int = 3,
    shared_singletons: list[str] | None = None,
) -> dict[str, Any]:
    sid = clean_slug(swarm_id, "swarm id")
    lead = clean_seat(lead_seat)
    auth = authorized_by.strip()
    if not auth:
        raise PolicyRefusalError("Initializing a swarm requires --authorized-by <human>.")
    if not objective.strip():
        raise ValueError("Swarm objective must be non-empty.")
    if not (1 <= max_depth <= HARD_MAX_DEPTH):
        raise ValueError(f"max_depth must be between 1 and {HARD_MAX_DEPTH}")
    if not (1 <= max_children <= 16):
        raise ValueError("max_children must be between 1 and 16")
    if not (1 <= max_total_runs <= HARD_MAX_TOTAL_RUNS):
        raise ValueError(f"max_total_runs must be between 1 and {HARD_MAX_TOTAL_RUNS}")
    if not (1 <= max_concurrency <= HARD_MAX_CONCURRENCY):
        raise ValueError(f"max_concurrency must be between 1 and {HARD_MAX_CONCURRENCY}")

    check_safe_text([objective, *(shared_singletons or [])])
    repo_id, _repo_path, vis, ledger_path, lock_path, placement = _swarm_paths(root, repo_arg, sid)
    ch = swarm_channel(sid)

    with file_lock(lock_path):
        if ledger_path.exists():
            raise PolicyRefusalError(f"Swarm {sid!r} already exists in {repo_id}.")
        root_node_id = f"root_{sid}"
        ledger = {
            "schema_version": SWARM_SCHEMA,
            "swarm_id": sid,
            "repo_id": repo_id,
            "visibility": vis,
            "placement": placement,
            "channel": ch,
            "lead_seat": lead,
            "authorized_by": auth,
            "objective": objective.strip(),
            "status": "active",
            "halt_reason": None,
            "halted_by": None,
            "created_utc": utc_now_str(),
            "updated_utc": utc_now_str(),
            "limits": {
                "max_depth": max_depth,
                "max_children": max_children,
                "max_total_runs": max_total_runs,
                "max_concurrency": max_concurrency,
            },
            "shared_singletons": [_norm_rel_path(s) for s in (shared_singletons or [])],
            "root_node_id": root_node_id,
            "nodes": {
                root_node_id: {
                    "node_id": root_node_id,
                    "parent_node_id": None,
                    "depth": 0,
                    "seat": lead,
                    "role": "lead",
                    "mode": "coordinator",
                    "max_nested": max_children,
                    "status": "active",
                    "created_utc": utc_now_str(),
                }
            },
        }
        atomic_write_json(ledger_path, ledger)

    seat_bus.send_message(
        root,
        repo_arg=repo_id,
        from_seat=lead,
        to_seats=["all"],
        channel=ch,
        kind="system",
        subject=f"Swarm {sid} initialized by {lead} (authorized by {auth})",
        body=(
            f"Objective: {objective.strip()}\n"
            f"Limits: max_depth={max_depth}, max_children={max_children}, "
            f"max_total_runs={max_total_runs}, max_concurrency={max_concurrency}"
        ),
        swarm_id=sid,
    )
    return {
        "schema_version": SWARM_SCHEMA,
        "status": "PASS",
        "action": "init",
        "path": str(ledger_path),
        "swarm": ledger,
    }


def _ancestor_seats(nodes: dict[str, dict[str, Any]], parent_id: str) -> set[str]:
    seen: set[str] = set()
    cur: str | None = parent_id
    while cur and cur in nodes:
        node = nodes[cur]
        if node.get("status") in IN_FLIGHT_STATUSES and node.get("depth", 0) > 0:
            seen.add(str(node["seat"]))
        cur = node.get("parent_node_id")
    return seen


def _reserve_spawn_slot(
    ledger_path: Path,
    lock_path: Path,
    *,
    from_seat: str,
    to_seat: str,
    role: str,
    mode: str,
    parent_node_id: str | None,
    max_nested: int,
    owned_files: list[str],
    dry_run: bool,
) -> tuple[dict[str, Any], str, int, str, list[str]]:
    """Atomically verify all hierarchical caps & write-scope rules and reserve a node on the ledger."""
    caller = clean_seat(from_seat)
    target = clean_seat(to_seat)

    with file_lock(lock_path):
        ledger = _load_ledger(ledger_path)
        if ledger["status"] != "active":
            raise PolicyRefusalError(
                f"Swarm {ledger['swarm_id']!r} is {ledger['status']} ({ledger.get('halt_reason') or 'halted'})."
            )
        limits = ledger["limits"]
        nodes: dict[str, dict[str, Any]] = ledger["nodes"]
        parent_id = parent_node_id or ledger["root_node_id"]
        if parent_id not in nodes:
            raise ValueError(f"Unknown parent_node_id {parent_id!r} in swarm {ledger['swarm_id']!r}")
        parent = nodes[parent_id]

        parent_max_nested = int(parent.get("max_nested", 0))
        if parent_max_nested <= 0:
            raise PolicyRefusalError(f"Parent node {parent_id!r} ({parent['seat']}) has max_nested=0.")

        next_depth = int(parent["depth"]) + 1
        if next_depth > int(limits["max_depth"]):
            raise PolicyRefusalError(
                f"Spawn depth {next_depth} exceeds swarm max_depth={limits['max_depth']}."
            )

        children = [n for n in nodes.values() if n.get("parent_node_id") == parent_id]
        effective_child_cap = min(int(limits["max_children"]), parent_max_nested)
        if len(children) >= effective_child_cap:
            raise PolicyRefusalError(
                f"Parent {parent_id!r} already reached child cap ({len(children)}/{effective_child_cap})."
            )

        spawned_nodes = [n for n in nodes.values() if int(n.get("depth", 0)) > 0]
        if len(spawned_nodes) >= int(limits["max_total_runs"]):
            raise PolicyRefusalError(
                f"Swarm {ledger['swarm_id']!r} exhausted max_total_runs={limits['max_total_runs']}."
            )

        # Count BOTH running AND dispatched_async against concurrency!
        in_flight = [n for n in spawned_nodes if n.get("status") in IN_FLIGHT_STATUSES]
        if len(in_flight) >= int(limits["max_concurrency"]):
            raise PolicyRefusalError(
                f"Swarm {ledger['swarm_id']!r} at max_concurrency={limits['max_concurrency']} "
                f"({len(in_flight)} in-flight)."
            )

        if target in _ancestor_seats(nodes, parent_id):
            raise PolicyRefusalError(
                f"Cycle detected: seat {target!r} is already an active ancestor of {parent_id!r}."
            )

        norm_owned = _validate_write_scope(
            mode=mode,
            owned_files=owned_files,
            singletons=set(ledger.get("shared_singletons") or []),
            in_flight_nodes=in_flight,
            shard_label=f"{caller}->{target}",
        )

        eff_nested = 0 if role == "auditor" else max(0, int(max_nested))
        node_id = f"n_{utc_compact_str()}_{target}_{uuid.uuid4().hex[:6]}"
        if not dry_run:
            nodes[node_id] = {
                "node_id": node_id,
                "parent_node_id": parent_id,
                "depth": next_depth,
                "from_seat": caller,
                "seat": target,
                "role": role,
                "mode": mode,
                "max_nested": eff_nested,
                "owned_files": norm_owned,
                "status": "running",
                "worktree_slot": None,
                "worktree_seat": None,
                "worktree_path": None,
                "worktree_base_commit": None,
                "worktree_held": False,
                "worktree_same_depth": False,
                "run_id": None,
                "driver": None,
                "provider_handle": None,
                "artifact": None,
                "exit_code": None,
                "elapsed_ms": None,
                "started_utc": utc_now_str(),
                "finished_utc": None,
            }
            ledger["updated_utc"] = utc_now_str()
            atomic_write_json(ledger_path, ledger)
        return ledger, node_id, next_depth, parent_id, norm_owned


def _update_node(ledger_path: Path, lock_path: Path, node_id: str, updates: dict[str, Any]) -> dict[str, Any]:
    with file_lock(lock_path):
        ledger = _load_ledger(ledger_path)
        if node_id in ledger["nodes"]:
            ledger["nodes"][node_id].update(updates)
            ledger["updated_utc"] = utc_now_str()
            atomic_write_json(ledger_path, ledger)
            return ledger["nodes"][node_id]
        raise ValueError(f"Unknown node_id {node_id!r}")


def _finalize_worktree(
    root: Path,
    repo_path: Path,
    node_id: str,
    *,
    run_id: str | None,
    mode: str,
    status: str,
    owned_files: list[str],
    slot_id: str,
    slot_seat: str,
    wt_path: Path,
    base_commit: str,
    keep_dirty: bool,
    same_depth: bool,
) -> tuple[str, dict[str, Any] | None, bool, str]:
    """Collect durable patch before recycling a write worktree; retain dirty if collection or scope fails."""
    artifact: dict[str, Any] | None = None
    final_status = status
    detail = ""
    should_release = True
    eff_keep_dirty = keep_dirty

    if mode == "workspace-write" and status == "completed":
        art_dir = runs_dir(root) / (run_id or node_id) / "artifacts"
        try:
            artifact = collect_worktree_artifact(wt_path, base_commit, art_dir, owned_files)
            if not artifact["scope_ok"]:
                final_status = "scope_violation"
                detail = f"Worker edited files outside owned_files: {artifact['unauthorized_files']}"
                # Retain the slot dirty for forensic inspection!
                should_release = False
        except (OSError, RuntimeError, ValueError) as exc:
            final_status = "failed"
            detail = f"Artifact collection failed (worktree retained dirty): {exc}"
            should_release = False

    released = False
    if should_release:
        try:
            worktree_pool.release_slot(
                repo_path,
                slot_id=slot_id,
                seat=slot_seat,
                keep_dirty=eff_keep_dirty,
                same_depth=same_depth,
            )
            released = True
        except (OSError, RuntimeError, PermissionError, ValueError):
            released = False
    return final_status, artifact, released, detail


def spawn_worker(
    root: Path,
    *,
    swarm_id: str,
    repo_arg: str | None,
    from_seat: str,
    to_seat: str,
    prompt: str,
    role: str = "worker",
    mode: str = "read-only",
    parent_node_id: str | None = None,
    max_nested: int = 0,
    owned_files: list[str] | None = None,
    use_worktree: bool = False,
    keep_dirty: bool = False,
    same_depth: bool = False,
    driver_override: str | None = None,
    model_override: str | None = None,
    timeout_sec: int = 300,
    coords: list[str] | None = None,
    refs: list[str] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    repo_id, repo_path, _vis, ledger_path, lock_path, _place = _swarm_paths(root, repo_arg, swarm_id)
    ledger, node_id, depth, resolved_parent, norm_owned = _reserve_spawn_slot(
        ledger_path,
        lock_path,
        from_seat=from_seat,
        to_seat=to_seat,
        role=role,
        mode=mode,
        parent_node_id=parent_node_id,
        max_nested=max_nested,
        owned_files=owned_files or [],
        dry_run=dry_run,
    )

    # For read-only auditors using an adapter without launch-time read-only enforcement,
    # isolate automatically inside a detached worktree snapshot when use_worktree is requested.
    spec_preview = cross_invoke.resolve_adapter(root, to_seat, driver_override=driver_override, model_override=model_override)
    need_snapshot = bool(use_worktree) or (mode == "workspace-write" and (repo_path / ".git").exists())
    isolated_ro_snapshot = bool(role == "auditor" and use_worktree and (repo_path / ".git").exists())
    if role == "auditor" and not spec_preview.enforceable_read_only and not isolated_ro_snapshot and not dry_run:
        # Roll back reserved running node before surfacing policy refusal
        _update_node(ledger_path, lock_path, node_id, {"status": "failed", "finished_utc": utc_now_str()})
        raise PolicyRefusalError(
            f"Auditor adapter {to_seat!r} ({spec_preview.driver}) lacks enforceable read-only launch flags; "
            "pass --worktree for an isolated read-only snapshot or use an enforceable read-only adapter."
        )

    slot_info: dict[str, Any] | None = None
    work_cwd = repo_path
    hold_slot_async = False
    try:
        if need_snapshot and not dry_run and (repo_path / ".git").exists():
            slot_info = worktree_pool.acquire_slot(
                repo_path,
                seat=f"{clean_seat(to_seat)}-{node_id[-6:]}",
                task=f"swarm:{swarm_id}:{role}",
                same_depth=same_depth,
            )
            work_cwd = Path(slot_info["path"])
            _update_node(
                ledger_path,
                lock_path,
                node_id,
                {
                    "worktree_slot": slot_info["slot_id"],
                    "worktree_seat": slot_info["seat"],
                    "worktree_path": slot_info["path"],
                    "worktree_base_commit": slot_info["head"],
                    "worktree_held": True,
                    "worktree_same_depth": same_depth,
                },
            )

        receipt = cross_invoke.invoke_seat(
            root,
            from_seat=from_seat,
            to_seat=to_seat,
            repo_arg=repo_id,
            prompt=prompt,
            subject=f"[{swarm_id}] {role} -> {to_seat}",
            mode=mode,
            role=role,
            authorized_by=ledger["authorized_by"],
            channel=ledger["channel"],
            driver_override=driver_override,
            model_override=model_override,
            cwd_override=work_cwd,
            timeout_sec=timeout_sec,
            swarm_id=ledger["swarm_id"],
            parent_run_id=resolved_parent,
            depth=depth,
            max_depth=int(ledger["limits"]["max_depth"]),
            max_nested=0 if role == "auditor" else max(0, int(max_nested)),
            owned_files=norm_owned or None,  # None = no scope given; an explicit [] is refused
            isolated_readonly_snapshot=isolated_ro_snapshot,
            coords=coords,
            refs=refs,
            post_to_bus=not dry_run,
            dry_run=dry_run,
        )

        if dry_run:
            return {
                "schema_version": SWARM_SCHEMA,
                "status": "DRY_RUN",
                "action": "spawn",
                "swarm_id": ledger["swarm_id"],
                "node_id": node_id,
                "parent_node_id": resolved_parent,
                "depth": depth,
                "owned_files": norm_owned,
                "worktree_slot": None,
                "artifact": None,
                "receipt": receipt,
            }

        raw_status = receipt["status"]
        node_status = raw_status.lower()
        artifact: dict[str, Any] | None = None
        extra_error = ""

        if raw_status == "DISPATCHED_ASYNC":
            # Keep reservation, concurrency slot, and worktree held until confirmed completion/cancellation!
            hold_slot_async = True
            _update_node(
                ledger_path,
                lock_path,
                node_id,
                {
                    "status": "dispatched_async",
                    "allocation_platform": receipt.get("model_family"),
                    "run_id": receipt["run_id"],
                    "driver": receipt.get("driver"),
                    "provider_handle": receipt.get("provider_handle") or receipt.get("remote_session_id"),
                    "elapsed_ms": receipt.get("elapsed_ms"),
                    "finished_utc": None,
                },
            )
            return {
                "schema_version": SWARM_SCHEMA,
                "status": "DISPATCHED_ASYNC",
                "action": "spawn",
                "swarm_id": ledger["swarm_id"],
                "node_id": node_id,
                "parent_node_id": resolved_parent,
                "depth": depth,
                "worktree_slot": slot_info["slot_id"] if slot_info else None,
                "provider_handle": receipt.get("provider_handle") or receipt.get("remote_session_id"),
                "artifact": None,
                "receipt": receipt,
            }

        if raw_status == "QUEUED_MANUAL":
            _update_node(
                ledger_path,
                lock_path,
                node_id,
                {
                    "status": "queued_manual",
                    "run_id": receipt["run_id"],
                    "driver": receipt.get("driver"),
                    "elapsed_ms": receipt.get("elapsed_ms"),
                    "finished_utc": None,
                },
            )
            if slot_info is not None:
                worktree_pool.release_slot(
                    repo_path, slot_id=slot_info["slot_id"], seat=slot_info["seat"], same_depth=same_depth
                )
                _update_node(ledger_path, lock_path, node_id, {"worktree_held": False})
                slot_info = None
            return {
                "schema_version": SWARM_SCHEMA,
                "status": "QUEUED_MANUAL",
                "action": "spawn",
                "swarm_id": ledger["swarm_id"],
                "node_id": node_id,
                "parent_node_id": resolved_parent,
                "depth": depth,
                "worktree_slot": None,
                "artifact": None,
                "receipt": receipt,
            }

        # Synchronous terminal path: collect write artifacts BEFORE releasing the worktree!
        wt_released = False
        if slot_info is not None:
            node_status, artifact, wt_released, extra_error = _finalize_worktree(
                root,
                repo_path,
                node_id,
                run_id=receipt["run_id"],
                mode=mode,
                status=node_status,
                owned_files=norm_owned,
                slot_id=slot_info["slot_id"],
                slot_seat=slot_info["seat"],
                wt_path=Path(slot_info["path"]),
                base_commit=slot_info["head"],
                keep_dirty=keep_dirty,
                same_depth=same_depth,
            )
            slot_info = None  # already handled (released or intentionally retained dirty)

        if artifact is not None:
            receipt["artifact"] = artifact
            if extra_error:
                receipt["status"] = node_status.upper()
                receipt["error"] = extra_error
            atomic_write_json(Path(receipt["receipt_path"]), receipt)

        _update_node(
            ledger_path,
            lock_path,
            node_id,
            {
                "status": node_status,
                "run_id": receipt["run_id"],
                "driver": receipt.get("driver"),
                "provider_handle": receipt.get("provider_handle") or receipt.get("remote_session_id"),
                "exit_code": receipt.get("exit_code"),
                "elapsed_ms": receipt.get("elapsed_ms"),
                "reply_msg_id": receipt.get("reply_msg_id"),
                "artifact": artifact,
                "worktree_held": not wt_released and bool(need_snapshot),
                "error": extra_error or receipt.get("error") or "",
                "finished_utc": utc_now_str(),
            },
        )
        return {
            "schema_version": SWARM_SCHEMA,
            "status": node_status.upper(),
            "action": "spawn",
            "swarm_id": ledger["swarm_id"],
            "node_id": node_id,
            "parent_node_id": resolved_parent,
            "depth": depth,
            "worktree_slot": receipt.get("worktree_slot") or (artifact and "collected") or None,
            "artifact": artifact,
            "receipt": receipt,
        }
    except Exception as exc:
        if not dry_run:
            _update_node(
                ledger_path,
                lock_path,
                node_id,
                {"status": "failed", "error": str(exc), "finished_utc": utc_now_str()},
            )
        raise
    finally:
        # Release only if an unexpected exception aborted before normal handling (and NOT for held async jobs!)
        if slot_info is not None and not hold_slot_async:
            try:
                worktree_pool.release_slot(
                    repo_path,
                    slot_id=slot_info["slot_id"],
                    seat=slot_info["seat"],
                    keep_dirty=keep_dirty,
                    same_depth=same_depth,
                )
                _update_node(ledger_path, lock_path, node_id, {"worktree_held": False})
            except (OSError, RuntimeError, PermissionError, ValueError):
                pass


def _settle_node_allocation(root: Path, node: dict[str, Any]) -> None:
    run_id = node.get("run_id")
    if not run_id or node.get("driver") == "mailbox_bridge":
        return
    family = node.get("allocation_platform")
    if not family:
        # Older ledgers saved the original adapter identity in the local run receipt.
        receipt = runs_dir(root) / run_id / "receipt.json"
        if receipt.is_file():
            family = json.loads(receipt.read_text(encoding="utf-8")).get("model_family")
    if family and family != "unknown":
        alloc_watch.settle_run(root, platform=family, run_id=run_id, pending_only=True)


def complete_node(
    root: Path,
    *,
    swarm_id: str,
    repo_arg: str | None,
    node_id: str,
    status: str = "completed",
    reply_text: str = "",
    by_seat: str = "system",
    keep_dirty: bool = False,
) -> dict[str, Any]:
    """Idempotently transition an in-flight/waiting node to terminal and release its worktree at most once."""
    norm_status = status.strip().lower()
    if norm_status not in ("completed", "failed", "cancelled", "timeout"):
        raise ValueError(f"Invalid completion status {status!r}")
    repo_id, repo_path, _vis, ledger_path, lock_path, _place = _swarm_paths(root, repo_arg, swarm_id)

    with file_lock(lock_path):
        ledger = _load_ledger(ledger_path)
        if node_id not in ledger["nodes"]:
            raise ValueError(f"Unknown node_id {node_id!r} in swarm {ledger['swarm_id']!r}")
        node = ledger["nodes"][node_id]
        if node["status"] in TERMINAL_STATUSES:
            _settle_node_allocation(root, node)
            return {
                "schema_version": SWARM_SCHEMA,
                "status": "PASS",
                "action": "complete",
                "already_terminal": True,
                "worktree_released": False,
                "node": node,
            }

        final_status = norm_status
        artifact = node.get("artifact")
        wt_released = False
        extra_error = ""

        if node.get("worktree_held") and node.get("worktree_slot") and node.get("worktree_path"):
            final_status, artifact, wt_released, extra_error = _finalize_worktree(
                root,
                repo_path,
                node_id,
                run_id=node.get("run_id"),
                mode=str(node.get("mode") or "read-only"),
                status=norm_status,
                owned_files=list(node.get("owned_files") or []),
                slot_id=str(node["worktree_slot"]),
                slot_seat=str(node.get("worktree_seat") or node["seat"]),
                wt_path=Path(str(node["worktree_path"])),
                base_commit=str(node.get("worktree_base_commit") or "HEAD"),
                keep_dirty=keep_dirty,
                same_depth=bool(node.get("worktree_same_depth", False)),
            )

        node["status"] = final_status
        node["artifact"] = artifact
        node["worktree_held"] = bool(node.get("worktree_held")) and not wt_released
        node["finished_utc"] = utc_now_str()
        if extra_error:
            node["error"] = extra_error
        if reply_text:
            node["completion_reply"] = reply_text
        ledger["updated_utc"] = utc_now_str()
        atomic_write_json(ledger_path, ledger)

    _settle_node_allocation(root, node)

    if reply_text or extra_error:
        seat_bus.send_message(
            root,
            repo_arg=repo_id,
            from_seat=clean_seat(node["seat"]) if by_seat == "system" else clean_seat(by_seat),
            to_seats=[str(node.get("from_seat") or ledger["lead_seat"])],
            channel=ledger["channel"],
            kind="reply" if final_status == "completed" else "escalation",
            subject=f"[{ledger['swarm_id']}] {node_id} {final_status}",
            body=(reply_text or extra_error).strip(),
            swarm_id=ledger["swarm_id"],
            parent_run_id=node.get("run_id"),
            depth=int(node.get("depth", 1)),
        )
    return {
        "schema_version": SWARM_SCHEMA,
        "status": "PASS",
        "action": "complete",
        "already_terminal": False,
        "worktree_released": wt_released,
        "node": node,
    }


def reconcile_swarm(root: Path, *, swarm_id: str, repo_arg: str | None) -> dict[str, Any]:
    """Reconcile dispatched_async nodes against their recorded provider handles after restarts."""
    _repo_id, _repo_path, _vis, ledger_path, _lock_path, _place = _swarm_paths(root, repo_arg, swarm_id)
    ledger = _load_ledger(ledger_path)
    checked: list[dict[str, Any]] = []
    for nid, node in sorted(ledger["nodes"].items()):
        if node.get("status") != "dispatched_async":
            continue
        handle = node.get("provider_handle")
        drv = node.get("driver")
        if drv == "agy_service" and handle:
            st = cross_invoke.query_agy_service_status(str(handle))
            if st["reachable"] and st["run_state"] == "RUN_STATE_IDLE":
                complete_node(
                    root,
                    swarm_id=swarm_id,
                    repo_arg=repo_arg,
                    node_id=nid,
                    status="completed",
                    reply_text=st.get("summary") or f"Reconciled idle conversation {handle}",
                )
                checked.append({"node_id": nid, "handle": handle, "result": "completed"})
            else:
                checked.append({"node_id": nid, "handle": handle, "result": "still_pending", "detail": st})
        else:
            checked.append({"node_id": nid, "handle": handle, "result": "awaiting_complete"})
    return {
        "schema_version": SWARM_SCHEMA,
        "status": "PASS",
        "action": "reconcile",
        "swarm_id": ledger["swarm_id"],
        "checked": checked,
    }


def fanout_wave(
    root: Path,
    *,
    swarm_id: str,
    repo_arg: str | None,
    from_seat: str,
    shards: list[dict[str, Any]],
    parent_node_id: str | None = None,
    max_workers: int | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Execute a bounded parallel wave after Wave 0 disjointness & budget validation."""
    if not shards:
        raise ValueError("Fanout spec must contain at least one shard")
    repo_id, _repo_path, _vis, ledger_path, lock_path, _place = _swarm_paths(root, repo_arg, swarm_id)

    with file_lock(lock_path):
        ledger = _load_ledger(ledger_path)
        if ledger["status"] != "active":
            raise PolicyRefusalError(f"Swarm {ledger['swarm_id']!r} is {ledger['status']}.")
        limits = ledger["limits"]
        singletons = set(ledger.get("shared_singletons") or [])
        spawned_nodes = [n for n in ledger["nodes"].values() if int(n.get("depth", 0)) > 0]
        in_flight = [n for n in spawned_nodes if n.get("status") in IN_FLIGHT_STATUSES]
        if len(spawned_nodes) + len(shards) > int(limits["max_total_runs"]):
            raise PolicyRefusalError(
                f"Wave of {len(shards)} shards would exceed max_total_runs={limits['max_total_runs']} "
                f"(already used {len(spawned_nodes)})."
            )

        # Wave 0 disjoint owned_files check across all write shards using shared validator
        claimed_write_files: dict[str, str] = {}
        for idx, shard in enumerate(shards):
            sid_label = str(shard.get("id") or f"shard-{idx + 1}")
            mode = str(shard.get("mode") or "read-only")
            norm_owned = _validate_write_scope(
                mode=mode,
                owned_files=[str(p) for p in (shard.get("owned_files") or [])],
                singletons=singletons,
                in_flight_nodes=in_flight,
                shard_label=sid_label,
            )
            if mode == "workspace-write":
                for path_norm in norm_owned:
                    if path_norm in claimed_write_files:
                        raise PolicyRefusalError(
                            f"Wave 0 file collision on {path_norm!r} between {claimed_write_files[path_norm]!r} and {sid_label!r}"
                        )
                    claimed_write_files[path_norm] = sid_label

        avail_conc = max(0, int(limits["max_concurrency"]) - len(in_flight))
        if not dry_run and avail_conc == 0:
            raise PolicyRefusalError(
                f"Swarm {ledger['swarm_id']!r} has 0 available concurrency slots ({len(in_flight)}/{limits['max_concurrency']} in-flight)."
            )
        eff_workers = min(
            len(shards),
            avail_conc if not dry_run else int(limits["max_concurrency"]),
            max_workers if max_workers is not None else int(limits["max_concurrency"]),
        )

    results: list[dict[str, Any]] = []

    def run_one(shard: dict[str, Any]) -> dict[str, Any]:
        return spawn_worker(
            root,
            swarm_id=swarm_id,
            repo_arg=repo_id,
            from_seat=from_seat,
            to_seat=str(shard["seat"]),
            prompt=str(shard["prompt"]),
            role=str(shard.get("role") or "worker"),
            mode=str(shard.get("mode") or "read-only"),
            parent_node_id=parent_node_id,
            max_nested=int(shard.get("max_nested", 0)),
            owned_files=[str(p) for p in (shard.get("owned_files") or [])],
            use_worktree=bool(shard.get("worktree", shard.get("mode") == "workspace-write")),
            keep_dirty=bool(shard.get("keep_dirty", False)),
            same_depth=bool(shard.get("same_depth", False)),
            driver_override=shard.get("driver"),
            model_override=shard.get("model"),
            timeout_sec=int(shard.get("timeout_sec", 300)),
            coords=[str(c) for c in (shard.get("coords") or [])],
            refs=[str(r) for r in (shard.get("refs") or [])],
            dry_run=dry_run,
        )

    if eff_workers <= 1 or dry_run:
        for shard in shards:
            results.append(run_one(shard))
    else:
        with ThreadPoolExecutor(max_workers=eff_workers) as pool:
            futures = [pool.submit(run_one, shard) for shard in shards]
            for fut in as_completed(futures):
                results.append(fut.result())

    statuses = [r["status"] for r in results]
    if dry_run:
        wave_status = "DRY_RUN"
    elif any(s in ("DISPATCHED_ASYNC", "QUEUED_MANUAL") for s in statuses):
        wave_status = "PENDING"
    elif all(s == "COMPLETED" for s in statuses):
        wave_status = "PASS"
    else:
        wave_status = "PARTIAL_FAIL"

    return {
        "schema_version": SWARM_SCHEMA,
        "status": wave_status,
        "action": "fanout",
        "swarm_id": ledger["swarm_id"],
        "repo_id": repo_id,
        "workers": eff_workers,
        "shard_count": len(results),
        "pending_count": sum(1 for s in statuses if s in ("DISPATCHED_ASYNC", "QUEUED_MANUAL")),
        "results": results,
    }


def halt_swarm(root: Path, *, swarm_id: str, repo_arg: str | None, by_seat: str, reason: str) -> dict[str, Any]:
    actor = clean_seat(by_seat)
    check_safe_text([reason])
    repo_id, _repo_path, _vis, ledger_path, lock_path, _place = _swarm_paths(root, repo_arg, swarm_id)
    with file_lock(lock_path):
        ledger = _load_ledger(ledger_path)
        ledger["status"] = "halted"
        ledger["halted_by"] = actor
        ledger["halt_reason"] = reason.strip() or "manual halt"
        ledger["updated_utc"] = utc_now_str()
        atomic_write_json(ledger_path, ledger)
    seat_bus.send_message(
        root,
        repo_arg=repo_id,
        from_seat=actor,
        to_seats=["all"],
        channel=ledger["channel"],
        kind="escalation",
        priority="urgent",
        subject=f"Swarm {ledger['swarm_id']} HALTED by {actor}",
        body=f"Reason: {ledger['halt_reason']}",
        swarm_id=ledger["swarm_id"],
    )
    return {"schema_version": SWARM_SCHEMA, "status": "PASS", "action": "halt", "swarm": ledger}


def inspect_tree(root: Path, *, swarm_id: str, repo_arg: str | None) -> dict[str, Any]:
    _repo_id, _repo_path, _vis, ledger_path, _lock_path, _place = _swarm_paths(root, repo_arg, swarm_id)
    ledger = _load_ledger(ledger_path)
    nodes = ledger["nodes"]
    spawned = [n for n in nodes.values() if int(n.get("depth", 0)) > 0]
    max_seen_depth = max((int(n.get("depth", 0)) for n in nodes.values()), default=0)
    in_flight = sum(1 for n in spawned if n.get("status") in IN_FLIGHT_STATUSES)
    pending_async = sum(1 for n in spawned if n.get("status") == "dispatched_async")
    waiting_manual = sum(1 for n in spawned if n.get("status") in MANUAL_WAIT_STATUSES)
    return {
        "schema_version": SWARM_SCHEMA,
        "status": "PASS",
        "action": "tree",
        "swarm_id": ledger["swarm_id"],
        "repo_id": ledger["repo_id"],
        "swarm_status": ledger["status"],
        "channel": ledger["channel"],
        "budget": {
            "runs_used": len(spawned),
            "max_total_runs": ledger["limits"]["max_total_runs"],
            "depth_used": max_seen_depth,
            "max_depth": ledger["limits"]["max_depth"],
            "active_running": in_flight,
            "pending_async": pending_async,
            "waiting_manual": waiting_manual,
            "max_concurrency": ledger["limits"]["max_concurrency"],
        },
        "swarm": ledger,
    }


def _render_tree_lines(ledger: dict[str, Any]) -> list[str]:
    nodes = ledger["nodes"]
    by_parent: dict[str | None, list[dict[str, Any]]] = {}
    for n in nodes.values():
        by_parent.setdefault(n.get("parent_node_id"), []).append(n)
    for children in by_parent.values():
        children.sort(key=lambda x: (x.get("started_utc") or x.get("created_utc") or "", x["node_id"]))
    lines: list[str] = []

    def walk(nid: str, indent: int) -> None:
        n = nodes[nid]
        wt = f" wt={n['worktree_slot']}{'(held)' if n.get('worktree_held') else ''}" if n.get("worktree_slot") else ""
        drv = f" via={n['driver']}" if n.get("driver") else ""
        hdl = f" handle={n['provider_handle']}" if n.get("provider_handle") else ""
        lines.append(
            f"{'  ' * indent}- [{n['status']}] {n['node_id']} seat={n['seat']} role={n['role']} "
            f"mode={n['mode']} d={n['depth']}{drv}{wt}{hdl}"
        )
        for child in by_parent.get(nid, []):
            walk(child["node_id"], indent + 1)

    walk(ledger["root_node_id"], 0)
    return lines


def _emit(payload: dict[str, Any], as_json: bool, code: int = 0) -> int:
    if as_json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return code
    if payload.get("status") == "FAIL":
        print(f"[FAIL] {payload.get('error')}", file=sys.stderr)
        return code
    act = payload.get("action")
    if act == "init":
        s = payload["swarm"]
        print(f"[SWARM INIT] {s['swarm_id']} @ {s['repo_id']} | lead={s['lead_seat']} | ch={s['channel']}")
    elif act == "spawn":
        print(
            f"[SPAWN {payload['status']}] swarm={payload['swarm_id']} node={payload['node_id']} "
            f"d={payload['depth']} wt={payload.get('worktree_slot') or '-'}"
        )
    elif act == "fanout":
        print(
            f"[FANOUT {payload['status']}] swarm={payload['swarm_id']} shards={payload['shard_count']} "
            f"pending={payload.get('pending_count', 0)} workers={payload['workers']}"
        )
        for r in payload["results"]:
            print(f"  - {r['node_id']} -> {r['receipt']['to_seat']} [{r['status']}]")
    elif act == "complete":
        n = payload["node"]
        dup = " (already terminal)" if payload.get("already_terminal") else ""
        print(f"[COMPLETE] {n['node_id']} -> {n['status']}{dup} wt_released={payload.get('worktree_released')}")
    elif act == "reconcile":
        print(f"[RECONCILE] {payload['swarm_id']} checked={len(payload['checked'])}")
    elif act == "apply":
        print(f"[APPLY] applied={payload['applied']} files={payload.get('all_touched')}")
    elif act == "halt":
        s = payload["swarm"]
        print(f"[HALTED] {s['swarm_id']} by {s['halted_by']}: {s['halt_reason']}")
    elif act == "tree":
        b = payload["budget"]
        print(
            f"=== SWARM {payload['swarm_id']} [{payload['swarm_status']}] @ {payload['repo_id']} "
            f"| runs={b['runs_used']}/{b['max_total_runs']} depth={b['depth_used']}/{b['max_depth']} "
            f"in_flight={b['active_running']}/{b['max_concurrency']} "
            f"(async={b['pending_async']} manual={b['waiting_manual']}) ==="
        )
        for line in _render_tree_lines(payload["swarm"]):
            print(line)
    return code


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Harmonizer hierarchical swarm orchestrator.")
    p.add_argument("--root", help="Workspace root containing projects.json")
    p.add_argument("--json", action="store_true")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--root", default=argparse.SUPPRESS)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    common.add_argument("--swarm", dest="swarm_id", required=True)
    common.add_argument("--repo", default=GLOBAL_REPO_ID)

    sub = p.add_subparsers(dest="cmd", required=True)

    pi = sub.add_parser("init", parents=[common], help="Initialize a bounded swarm ledger and channel")
    pi.add_argument("--lead", default=os.environ.get("HZM_SEAT"), required=not os.environ.get("HZM_SEAT"))
    pi.add_argument("--authorized-by", required=True)
    pi.add_argument("--objective", required=True)
    pi.add_argument("--max-depth", type=int, default=2)
    pi.add_argument("--max-children", type=int, default=4)
    pi.add_argument("--max-total-runs", type=int, default=12)
    pi.add_argument("--max-concurrency", type=int, default=3)
    pi.add_argument("--singletons", nargs="*", default=[])

    ps = sub.add_parser("spawn", parents=[common], help="Spawn a single child worker under swarm budget caps")
    ps.add_argument("--from", dest="from_seat", default=os.environ.get("HZM_SEAT"), required=not os.environ.get("HZM_SEAT"))
    ps.add_argument("--to", dest="to_seat", required=True)
    ps.add_argument("--role", default="worker", choices=cross_invoke.VALID_ROLES)
    ps.add_argument("--mode", default="read-only", choices=cross_invoke.VALID_MODES)
    ps.add_argument("--prompt", required=True)
    ps.add_argument("--parent-node")
    ps.add_argument("--max-nested", type=int, default=0)
    ps.add_argument("--owned-files", nargs="*", default=[])
    ps.add_argument("--worktree", action="store_true")
    ps.add_argument("--keep-dirty", action="store_true")
    ps.add_argument("--same-depth", action="store_true")
    ps.add_argument("--driver", choices=cross_invoke.VALID_DRIVERS)
    ps.add_argument("--model")
    ps.add_argument("--timeout", type=int, default=300)
    ps.add_argument("--coords", nargs="*")
    ps.add_argument("--refs", nargs="*")
    ps.add_argument("--dry-run", action="store_true")

    pf = sub.add_parser("fanout", parents=[common], help="Execute a disjoint parallel wave from a JSON spec")
    pf.add_argument("--from", dest="from_seat", default=os.environ.get("HZM_SEAT"), required=not os.environ.get("HZM_SEAT"))
    pf.add_argument("--spec", type=Path, required=True, help="JSON file containing {'shards': [...]}")
    pf.add_argument("--parent-node")
    pf.add_argument("--max-workers", type=int)
    pf.add_argument("--dry-run", action="store_true")

    pc = sub.add_parser("complete", parents=[common], help="Idempotently complete or cancel an in-flight/waiting node")
    pc.add_argument("--node", dest="node_id", required=True)
    pc.add_argument("--status", default="completed", choices=("completed", "failed", "cancelled", "timeout"))
    pc.add_argument("--reply", default="")
    pc.add_argument("--by", default="system")
    pc.add_argument("--keep-dirty", action="store_true")

    sub.add_parser("reconcile", parents=[common], help="Reconcile pending async provider handles after a restart")

    pa = sub.add_parser("apply", help="Verify and apply a saved shard artifact patch to a target repo")
    pa.add_argument("--root", default=argparse.SUPPRESS)
    pa.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    pa.add_argument("--repo", required=True)
    pa.add_argument("--artifact", type=Path, required=True)

    sub.add_parser("tree", parents=[common], help="Inspect hierarchical call tree and budget")

    ph = sub.add_parser("halt", parents=[common], help="Trip circuit breaker to block all further spawns")
    ph.add_argument("--by", default=os.environ.get("HZM_SEAT"), required=not os.environ.get("HZM_SEAT"))
    ph.add_argument("--reason", required=True)
    return p


def main(argv: list[str] | None = None) -> int:
    use_utf8_output()
    args = build_parser().parse_args(argv)
    root = discover_root(args.root)
    try:
        if args.cmd == "init":
            return _emit(
                init_swarm(
                    root,
                    swarm_id=args.swarm_id,
                    repo_arg=args.repo,
                    lead_seat=args.lead,
                    authorized_by=args.authorized_by,
                    objective=args.objective,
                    max_depth=args.max_depth,
                    max_children=args.max_children,
                    max_total_runs=args.max_total_runs,
                    max_concurrency=args.max_concurrency,
                    shared_singletons=args.singletons,
                ),
                args.json,
            )
        if args.cmd == "spawn":
            res = spawn_worker(
                root,
                swarm_id=args.swarm_id,
                repo_arg=args.repo,
                from_seat=args.from_seat,
                to_seat=args.to_seat,
                prompt=args.prompt,
                role=args.role,
                mode=args.mode,
                parent_node_id=args.parent_node,
                max_nested=args.max_nested,
                owned_files=args.owned_files,
                use_worktree=args.worktree,
                keep_dirty=args.keep_dirty,
                same_depth=args.same_depth,
                driver_override=args.driver,
                model_override=args.model,
                timeout_sec=args.timeout,
                coords=args.coords,
                refs=args.refs,
                dry_run=args.dry_run,
            )
            ok = res["status"] in ("COMPLETED", "DRY_RUN", "QUEUED_MANUAL", "DISPATCHED_ASYNC")
            return _emit(res, args.json, code=0 if ok else 1)
        if args.cmd == "fanout":
            raw = json.loads(args.spec.read_text(encoding="utf-8"))
            shards = raw["shards"] if isinstance(raw, dict) else raw
            res = fanout_wave(
                root,
                swarm_id=args.swarm_id,
                repo_arg=args.repo,
                from_seat=args.from_seat,
                shards=shards,
                parent_node_id=args.parent_node,
                max_workers=args.max_workers,
                dry_run=args.dry_run,
            )
            return _emit(res, args.json, code=0 if res["status"] in ("PASS", "PENDING", "DRY_RUN") else 1)
        if args.cmd == "complete":
            return _emit(
                complete_node(
                    root,
                    swarm_id=args.swarm_id,
                    repo_arg=args.repo,
                    node_id=args.node_id,
                    status=args.status,
                    reply_text=args.reply,
                    by_seat=args.by,
                    keep_dirty=args.keep_dirty,
                ),
                args.json,
            )
        if args.cmd == "reconcile":
            return _emit(reconcile_swarm(root, swarm_id=args.swarm_id, repo_arg=args.repo), args.json)
        if args.cmd == "apply":
            _rid, repo_path, _vis = resolve_repo(root, args.repo)
            return _emit(apply_artifact(repo_path, args.artifact.resolve()), args.json)
        if args.cmd == "tree":
            return _emit(inspect_tree(root, swarm_id=args.swarm_id, repo_arg=args.repo), args.json)
        if args.cmd == "halt":
            return _emit(
                halt_swarm(root, swarm_id=args.swarm_id, repo_arg=args.repo, by_seat=args.by, reason=args.reason),
                args.json,
            )
        raise ValueError(f"Unknown command: {args.cmd}")
    except PolicyRefusalError as exc:
        return _emit({"status": "FAIL", "error": str(exc), "code": "POLICY_REFUSAL"}, args.json, code=4)
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, TimeoutError, json.JSONDecodeError) as exc:
        return _emit({"status": "FAIL", "error": str(exc)}, args.json, code=1)


if __name__ == "__main__":
    raise SystemExit(main())
