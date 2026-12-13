"""
Harmonizer Pre-Warmed Git Worktree Pool (harmonizer.worktree_pool.v1).

Fast, isolated, reusable git worktree sandboxes for parallel AI workers
(HZM / Beast Mode / Owl Factory / local-mira) without cold full clones or
leaked worktrees.

- Shares one `.git` object store across all slots (zero history copy).
- Pre-warms detached worktree slots so `acquire` resets an idle slot in place
  (`git reset --hard <ref>` + `git clean -fdx`) instead of cold-provisioning.
- Uses atomic `O_CREAT | O_EXCL` per-slot lease files so concurrent seats never
  claim the same sandbox.
- Defaults to a sibling pool directory (`<repo_parent>/.hzm_pool/<repo_name>`)
  or `--same-depth` (`<repo_parent>/<repo_name>__slot-NN`) when relative `../`
  sibling paths must stay at identical directory depth.

Usage:
  python tools/worktree_pool.py warm    --repo <path> --count 4 [--ref HEAD] [--same-depth] [--json]
  python tools/worktree_pool.py acquire --repo <path> --seat <seat> [--ref HEAD] [--task <desc>] [--max-slots 8] [--same-depth] [--json]
  python tools/worktree_pool.py release --repo <path> --slot <slot_id> --seat <seat> [--keep-dirty] [--json]
  python tools/worktree_pool.py status  --repo <path> [--same-depth] [--json]
  python tools/worktree_pool.py prune   --repo <path> [--force] [--same-depth] [--json]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "harmonizer.worktree_pool.v1"
SLOT_RE = re.compile(r"^slot-(\d{2,4})$")


def utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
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


def _resolve_repo(repo_arg: str | Path) -> Path:
    p = Path(repo_arg).resolve()
    top = _git(p, "rev-parse", "--show-toplevel").stdout.strip()
    return Path(top).resolve()


def _resolve_ref(repo: Path, ref: str) -> str:
    return _git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}").stdout.strip()


def _pool_meta_dir(repo: Path) -> Path:
    meta = repo.parent / ".hzm_pool" / f"{repo.name}__meta"
    meta.mkdir(parents=True, exist_ok=True)
    return meta


def _slot_path(repo: Path, slot_id: str, same_depth: bool = False) -> Path:
    if same_depth:
        return repo.parent / f"{repo.name}__{slot_id}"
    base = repo.parent / ".hzm_pool" / repo.name
    base.mkdir(parents=True, exist_ok=True)
    return base / slot_id


def _lease_path(repo: Path, slot_id: str) -> Path:
    return _pool_meta_dir(repo) / f"{slot_id}.lease.json"


def _discover_slots(repo: Path, same_depth: bool = False) -> list[tuple[str, Path]]:
    found: dict[str, Path] = {}
    registered = {
        Path(field.removeprefix("worktree "))
        for field in _git(repo, "worktree", "list", "--porcelain", "-z").stdout.split("\0")
        if field.startswith("worktree ")
    }
    if same_depth:
        prefix = f"{repo.name}__"
        for child in repo.parent.iterdir():
            if child.is_dir() and child.name.startswith(prefix):
                sid = child.name[len(prefix):]
                if SLOT_RE.match(sid) and (child / ".git").exists():
                    found[sid] = child
    else:
        base = repo.parent / ".hzm_pool" / repo.name
        if base.is_dir():
            for child in base.iterdir():
                if child.is_dir() and SLOT_RE.match(child.name) and (child / ".git").exists():
                    found[child.name] = child
    for wt in found.values():
        if wt not in registered or wt.resolve() != wt:
            raise RuntimeError(f"Refusing unregistered or redirected pool directory: {wt}")
    return sorted(found.items(), key=lambda kv: int(kv[0].split("-")[1]))


def _read_lease(lease_file: Path) -> dict[str, Any] | None:
    if not lease_file.exists():
        return None
    try:
        return json.loads(lease_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"seat": "unknown", "corrupt": True}


def _try_lock_slot(lease_file: Path, payload: dict[str, Any]) -> bool:
    lease_file.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(payload, indent=2).encode("utf-8")
    try:
        fd = os.open(str(lease_file), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return False
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    return True


def _reset_worktree(wt_path: Path, commit: str) -> None:
    _git(wt_path, "checkout", "--detach", "--force", commit)
    _git(wt_path, "reset", "--hard", commit)
    _git(wt_path, "clean", "-fdx")


def _create_worktree(repo: Path, wt_path: Path, commit: str) -> None:
    if wt_path.resolve() != wt_path or wt_path.exists():
        raise FileExistsError(f"Pool path already exists or is redirected: {wt_path}")
    wt_path.parent.mkdir(parents=True, exist_ok=True)
    _git(repo, "worktree", "add", "--detach", str(wt_path), commit)


def _next_slot_id(existing: list[tuple[str, Path]]) -> str:
    used = {int(sid.split("-")[1]) for sid, _ in existing}
    n = 1
    while n in used:
        n += 1
    return f"slot-{n:02d}"


def warm_pool(repo_arg: str | Path, count: int, ref: str = "HEAD", same_depth: bool = False) -> dict[str, Any]:
    if count < 1:
        raise ValueError("count must be >= 1")
    t0 = time.monotonic()
    repo = _resolve_repo(repo_arg)
    commit = _resolve_ref(repo, ref)
    existing = _discover_slots(repo, same_depth=same_depth)
    created: list[str] = []
    reused: list[str] = []

    for sid, wt in existing:
        lease_file = _lease_path(repo, sid)
        lock_payload = {
            "schema_version": SCHEMA_VERSION,
            "slot_id": sid,
            "seat": "_pool_warm",
            "task": "warm_reset",
            "repo": str(repo),
            "path": str(wt),
            "base_commit": commit,
            "acquired_utc": utc_now(),
            "pid": os.getpid(),
        }
        if _try_lock_slot(lease_file, lock_payload):
            try:
                _reset_worktree(wt, commit)
                reused.append(sid)
            finally:
                lease_file.unlink(missing_ok=True)

    while len(existing) < count:
        sid = _next_slot_id(existing)
        wt = _slot_path(repo, sid, same_depth=same_depth)
        _create_worktree(repo, wt, commit)
        existing.append((sid, wt))
        created.append(sid)

    return {
        "schema_version": SCHEMA_VERSION,
        "action": "warm",
        "repo": str(repo),
        "head": commit,
        "same_depth": same_depth,
        "total_slots": len(existing),
        "created": created,
        "reset_idle": reused,
        "elapsed_ms": int((time.monotonic() - t0) * 1000),
        "timestamp_utc": utc_now(),
    }


def acquire_slot(
    repo_arg: str | Path,
    seat: str,
    ref: str = "HEAD",
    task: str = "",
    max_slots: int = 8,
    same_depth: bool = False,
) -> dict[str, Any]:
    if not seat or not seat.strip():
        raise ValueError("seat must be non-empty")
    t0 = time.monotonic()
    repo = _resolve_repo(repo_arg)
    commit = _resolve_ref(repo, ref)
    existing = _discover_slots(repo, same_depth=same_depth)

    # Fast path: atomically claim the first free pre-warmed slot and reset in place.
    for sid, wt in existing:
        lease_file = _lease_path(repo, sid)
        payload = {
            "schema_version": SCHEMA_VERSION,
            "slot_id": sid,
            "seat": seat.strip(),
            "task": task.strip(),
            "repo": str(repo),
            "path": str(wt),
            "base_commit": commit,
            "acquired_utc": utc_now(),
            "pid": os.getpid(),
        }
        if _try_lock_slot(lease_file, payload):
            try:
                _reset_worktree(wt, commit)
            except Exception:
                lease_file.unlink(missing_ok=True)
                raise
            return {
                "schema_version": SCHEMA_VERSION,
                "action": "acquire",
                "slot_id": sid,
                "seat": seat.strip(),
                "task": task.strip(),
                "repo": str(repo),
                "path": str(wt),
                "head": commit,
                "reused": True,
                "lease_path": str(lease_file),
                "elapsed_ms": int((time.monotonic() - t0) * 1000),
                "timestamp_utc": utc_now(),
            }

    # Slow path: grow pool up to max_slots.
    if len(existing) >= max_slots:
        raise RuntimeError(f"Pool exhausted: all {len(existing)}/{max_slots} slots are busy")

    sid = _next_slot_id(existing)
    wt = _slot_path(repo, sid, same_depth=same_depth)
    lease_file = _lease_path(repo, sid)
    payload = {
        "schema_version": SCHEMA_VERSION,
        "slot_id": sid,
        "seat": seat.strip(),
        "task": task.strip(),
        "repo": str(repo),
        "path": str(wt),
        "base_commit": commit,
        "acquired_utc": utc_now(),
        "pid": os.getpid(),
    }
    if not _try_lock_slot(lease_file, payload):
        raise RuntimeError(f"Concurrent claim race on new slot {sid}; retry acquire")
    try:
        _create_worktree(repo, wt, commit)
    except Exception:
        lease_file.unlink(missing_ok=True)
        raise

    return {
        "schema_version": SCHEMA_VERSION,
        "action": "acquire",
        "slot_id": sid,
        "seat": seat.strip(),
        "task": task.strip(),
        "repo": str(repo),
        "path": str(wt),
        "head": commit,
        "reused": False,
        "lease_path": str(lease_file),
        "elapsed_ms": int((time.monotonic() - t0) * 1000),
        "timestamp_utc": utc_now(),
    }


def release_slot(
    repo_arg: str | Path,
    slot_id: str,
    seat: str,
    keep_dirty: bool = False,
    force: bool = False,
    same_depth: bool = False,
) -> dict[str, Any]:
    t0 = time.monotonic()
    repo = _resolve_repo(repo_arg)
    if not SLOT_RE.match(slot_id):
        raise ValueError(f"Invalid slot_id {slot_id!r}")
    lease_file = _lease_path(repo, slot_id)
    lease = _read_lease(lease_file)
    if lease is None:
        raise RuntimeError(f"Slot {slot_id} is not currently leased")
    owner = str(lease.get("seat") or "")
    if not force and owner != seat.strip():
        raise PermissionError(f"Slot {slot_id} is owned by {owner!r}, not {seat!r} (use --force to override)")

    wt = Path(lease["path"]) if lease.get("path") else _slot_path(repo, slot_id, same_depth=same_depth)
    valid_paths = {_slot_path(repo, slot_id, same_depth=layout) for layout in (True, False)}
    if wt not in valid_paths or wt.resolve() != wt:
        raise RuntimeError(f"Lease does not identify the expected pool directory: {wt}")
    if wt.exists() and (slot_id, wt) not in _discover_slots(repo, same_depth=wt.parent == repo.parent):
        raise RuntimeError(f"Lease directory is not a registered pool worktree: {wt}")
    cleaned = False
    if not keep_dirty and wt.is_dir() and (wt / ".git").exists():
        head = _resolve_ref(repo, "HEAD")
        _reset_worktree(wt, head)
        cleaned = True

    lease_file.unlink(missing_ok=True)
    return {
        "schema_version": SCHEMA_VERSION,
        "action": "release",
        "slot_id": slot_id,
        "seat": seat.strip(),
        "cleaned": cleaned,
        "path": str(wt),
        "elapsed_ms": int((time.monotonic() - t0) * 1000),
        "timestamp_utc": utc_now(),
    }


def pool_status(repo_arg: str | Path, same_depth: bool = False) -> dict[str, Any]:
    repo = _resolve_repo(repo_arg)
    slots_out: list[dict[str, Any]] = []
    for sid, wt in _discover_slots(repo, same_depth=same_depth):
        lease = _read_lease(_lease_path(repo, sid))
        head_proc = _git(wt, "rev-parse", "--short", "HEAD", check=False)
        dirty_proc = _git(wt, "status", "--porcelain", check=False)
        slots_out.append({
            "slot_id": sid,
            "path": str(wt),
            "state": "busy" if lease else "idle",
            "seat": lease.get("seat") if lease else None,
            "task": lease.get("task") if lease else None,
            "acquired_utc": lease.get("acquired_utc") if lease else None,
            "head": head_proc.stdout.strip() if head_proc.returncode == 0 else None,
            "dirty": bool(dirty_proc.stdout.strip()) if dirty_proc.returncode == 0 else None,
        })
    return {
        "schema_version": SCHEMA_VERSION,
        "action": "status",
        "repo": str(repo),
        "same_depth": same_depth,
        "total": len(slots_out),
        "idle": sum(1 for s in slots_out if s["state"] == "idle"),
        "busy": sum(1 for s in slots_out if s["state"] == "busy"),
        "slots": slots_out,
        "timestamp_utc": utc_now(),
    }


def prune_pool(repo_arg: str | Path, force: bool = False, same_depth: bool = False) -> dict[str, Any]:
    t0 = time.monotonic()
    repo = _resolve_repo(repo_arg)
    removed: list[str] = []
    skipped_busy: list[str] = []

    for sid, wt in _discover_slots(repo, same_depth=same_depth):
        lease_file = _lease_path(repo, sid)
        if not force:
            lock_payload = {
                "schema_version": SCHEMA_VERSION,
                "slot_id": sid,
                "seat": "_pool_prune",
                "task": "prune_remove",
                "repo": str(repo),
                "path": str(wt),
                "acquired_utc": utc_now(),
                "pid": os.getpid(),
            }
            if not _try_lock_slot(lease_file, lock_payload):
                skipped_busy.append(sid)
                continue
        try:
            _git(repo, "worktree", "remove", "--force", str(wt))
            removed.append(sid)
        finally:
            if not force or sid in removed:
                lease_file.unlink(missing_ok=True)

    _git(repo, "worktree", "prune", check=False)
    return {
        "schema_version": SCHEMA_VERSION,
        "action": "prune",
        "repo": str(repo),
        "removed": removed,
        "skipped_busy": skipped_busy,
        "elapsed_ms": int((time.monotonic() - t0) * 1000),
        "timestamp_utc": utc_now(),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Harmonizer Pre-Warmed Git Worktree Sandbox Pool")
    sub = ap.add_subparsers(dest="action", required=True)

    def add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--repo", required=True, help="Target git repository path")
        p.add_argument("--same-depth", action="store_true", help="Place slots directly beside repo for ../ sibling path parity")
        p.add_argument("--json", action="store_true", help="Emit strict JSON output")

    p_warm = sub.add_parser("warm", help="Pre-warm N idle worktree slots")
    add_common(p_warm)
    p_warm.add_argument("--count", type=int, default=2, help="Target pool size")
    p_warm.add_argument("--ref", default="HEAD", help="Git ref to reset/checkout")

    p_acq = sub.add_parser("acquire", help="Atomically claim an idle warm slot (or create one up to --max-slots)")
    add_common(p_acq)
    p_acq.add_argument("--seat", required=True, help="Seat name claiming the slot")
    p_acq.add_argument("--ref", default="HEAD", help="Git ref to checkout")
    p_acq.add_argument("--task", default="", help="Short task label")
    p_acq.add_argument("--max-slots", type=int, default=8, help="Maximum total slots")

    p_rel = sub.add_parser("release", help="Clean and return a claimed slot to idle")
    add_common(p_rel)
    p_rel.add_argument("--slot", required=True, help="Slot ID (e.g. slot-01)")
    p_rel.add_argument("--seat", required=True, help="Seat releasing the slot")
    p_rel.add_argument("--keep-dirty", action="store_true", help="Skip git reset/clean on release")
    p_rel.add_argument("--force", action="store_true", help="Force release even if owned by another seat")

    p_st = sub.add_parser("status", help="Inspect pool slots")
    add_common(p_st)

    p_pr = sub.add_parser("prune", help="Remove idle worktree slots (or all with --force)")
    add_common(p_pr)
    p_pr.add_argument("--force", action="store_true", help="Also remove busy slots and clear their leases")

    args = ap.parse_args(argv)
    try:
        if args.action == "warm":
            res = warm_pool(args.repo, args.count, ref=args.ref, same_depth=args.same_depth)
        elif args.action == "acquire":
            res = acquire_slot(args.repo, args.seat, ref=args.ref, task=args.task, max_slots=args.max_slots, same_depth=args.same_depth)
        elif args.action == "release":
            res = release_slot(args.repo, args.slot, args.seat, keep_dirty=args.keep_dirty, force=args.force, same_depth=args.same_depth)
        elif args.action == "status":
            res = pool_status(args.repo, same_depth=args.same_depth)
        elif args.action == "prune":
            res = prune_pool(args.repo, force=args.force, same_depth=args.same_depth)
        else:
            raise ValueError(f"Unknown action {args.action}")
    except (OSError, ValueError, RuntimeError, PermissionError) as exc:
        if getattr(args, "json", False):
            print(json.dumps({"schema_version": SCHEMA_VERSION, "error": str(exc)}, indent=2))
        else:
            print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(res, indent=2))
    else:
        if args.action == "warm":
            print(f"[WARM] total={res['total_slots']} created={len(res['created'])} reset_idle={len(res['reset_idle'])} ({res['elapsed_ms']}ms)")
        elif args.action == "acquire":
            mode = "reused-warm" if res["reused"] else "created-cold"
            print(f"[ACQUIRED] {res['slot_id']} ({mode}, {res['elapsed_ms']}ms) -> {res['path']}")
        elif args.action == "release":
            print(f"[RELEASED] {res['slot_id']} cleaned={res['cleaned']} ({res['elapsed_ms']}ms)")
        elif args.action == "status":
            print(f"[POOL] {res['repo']} | total={res['total']} idle={res['idle']} busy={res['busy']}")
            for s in res["slots"]:
                who = f" seat={s['seat']} task={s['task']!r}" if s["state"] == "busy" else ""
                print(f"  - {s['slot_id']}: {s['state']} head={s['head']} dirty={s['dirty']}{who} -> {s['path']}")
        elif args.action == "prune":
            print(f"[PRUNED] removed={len(res['removed'])} skipped_busy={len(res['skipped_busy'])} ({res['elapsed_ms']}ms)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
