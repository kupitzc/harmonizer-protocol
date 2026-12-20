#!/usr/bin/env python3
"""Project pickup and per-seat run checkpoints for a shared Harmonizer workspace.

Use pickup before a write. Start and stop update only this seat. Public,
local-only and unclassified projects keep flags in the private workspace Zone.
These records do not reserve files or grant release authority. Pickup also
summarizes the project's campaign plan (campaign.py) when it has one.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import uuid
from datetime import UTC, datetime
from pathlib import Path

from hzm_paths import InputRefusedError

FLAG_SCHEMA = "harmonizer.seat_flag.v1"
DELTA_SCHEMA = "harmonizer.project_delta.v1"
PACKET_SCHEMA = "harmonizer.boot_packet.v1"
PACKET_VOLATILE_KEYS = frozenset({"generated_utc", "packet_sha256"})

COMMIT_RE = re.compile(r"[a-fA-F0-9]{4,64}")
# Identifier patterns and forbidden-content patterns come from hzm_paths only (one source of truth).
import hzm_paths
from hzm_paths import SEAT_RE, SafeArgumentParser

# Operating modes and roles use the protocol's names (SPEC.md three modes,
# zone-mission-lock owner_role, cross_invoke roles). Aliases accept the team's words.
MODES = {"fast_solo": "GSD", "audit_prep": "Do It Right", "campaign_multi_agent": "Beast Mode"}
MODE_ALIASES = {
    "gsd": "fast_solo", "get-shit-done": "fast_solo", "fast": "fast_solo", "solo": "fast_solo",
    "right": "audit_prep", "do-it-right": "audit_prep", "audit-prep": "audit_prep",
    "beast": "campaign_multi_agent", "beast-mode": "campaign_multi_agent", "campaign": "campaign_multi_agent",
}
ROLES = ("builder", "auditor", "third_man", "orchestrator", "worker", "watchman", "advisor", "human_lead")
ROLE_ALIASES = {
    "third-man": "third_man", "background_watchman": "watchman", "background-watchman": "watchman",
    "lead": "orchestrator", "coordinator": "orchestrator", "human-lead": "human_lead",
}
# Roles whose touched coordinates count as authorship for the auditor check.
AUTHOR_ROLES = frozenset({"builder", "worker", "third_man", "orchestrator"})
# Fallback model families by seat name, matching cross_invoke's prefix routing.
FAMILY_PREFIXES = (
    ("claude", "anthropic"), ("neon", "google"), ("gemini", "google"), ("mira", "openai"),
    ("pinky", "openai"), ("codex", "openai"), ("pip", "local_oss"), ("local", "local_oss"),
    ("colin", "human"),
)
RUN_REF_RE = re.compile(r"^[A-Za-z0-9_.:-]{4,128}$")


def _mode(value: str | None) -> str | None:
    if value is None or not value.strip():
        return None
    key = value.strip().lower().replace(" ", "-")
    key = MODE_ALIASES.get(key, key.replace("-", "_"))
    if key not in MODES:
        raise InputRefusedError("Unknown mode. Use gsd, do-it-right or beast.")
    return key


def _role(value: str | None) -> str | None:
    if value is None or not value.strip():
        return None
    key = value.strip().lower().replace(" ", "-")
    key = ROLE_ALIASES.get(key, key.replace("-", "_"))
    if key not in ROLES:
        raise InputRefusedError("Unknown role (see --help for the allowed roles).")
    return key


def _depth(value: int | str | None) -> int | None:
    if value is None:
        return None
    if isinstance(value, int) and not isinstance(value, bool):
        if 0 <= value <= 4:
            return value
        raise InputRefusedError("Invalid depth. Expected integer 0..4 (or D0..D4).")
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        text = stripped.upper().removeprefix("D")
        if text.isdigit() and 0 <= int(text) <= 4:
            return int(text)
    raise InputRefusedError("Invalid depth. Expected integer 0..4 (or D0..D4).")


def base_seat(seat: str) -> str:
    """A parallel thread of one seat runs as seat-2, seat-3, ...; they are the same seat."""
    return re.sub(r"-\d{1,2}$", "", seat)


def seat_family(root: Path | None, seat: str) -> str:
    """Model family from the workspace adapter registry, else from the seat's name."""
    base = base_seat(seat)
    if root is not None:
        try:
            import hzm_paths

            reg = hzm_paths.adapters_registry_path(root)
            if reg.is_file():
                data = json.loads(reg.read_text(encoding="utf-8"))
                adapters = data.get("adapters") if isinstance(data, dict) else None
                if isinstance(adapters, dict):
                    for name in (seat, base):
                        entry = adapters.get(name)
                        fam = entry.get("model_family") if isinstance(entry, dict) else None
                        if isinstance(fam, str) and fam.strip() and fam.strip().lower() != "unknown":
                            return fam.strip().lower()
        except (ImportError, OSError, ValueError, TypeError, AttributeError):
            pass
    for prefix, fam in FAMILY_PREFIXES:
        if base.startswith(prefix):
            return fam
    return "unknown"


def independence_issue(root: Path | None, a: str, b: str) -> str | None:
    """Why seat b cannot independently check seat a's work, or None if it can."""
    if base_seat(a) == base_seat(b):
        return f"{b} and {a} are the same seat"
    fa, fb = seat_family(root, a), seat_family(root, b)
    if fa == fb and fa != "unknown":
        return f"{b} and {a} share model family {fa}"
    return None


def role_tag(flag: dict) -> str:
    """'Beast Mode/orchestrator/D3' style label, empty when none are recorded."""
    mode = flag.get("mode")
    raw_depth = flag.get("depth")
    depth_s = (
        f"D{raw_depth}"
        if isinstance(raw_depth, int) and not isinstance(raw_depth, bool) and 0 <= raw_depth <= 4
        else None
    )
    parts = [MODES.get(mode, mode) if mode else None, flag.get("role"), depth_s]
    return "/".join(p for p in parts if p)


def role_warnings(root: Path | None, flags: dict[str, dict], only: str | None = None) -> list[str]:
    """Active auditors checking coordinates their own seat or model family authored."""
    out = []
    for aud, a in flags.items():
        if only and aud != only:
            continue
        if a.get("role") != "auditor" or a.get("phase") not in ("active", None):
            continue
        mine = a.get("touched_coords") or []
        for author, b in flags.items():
            if author == aud or b.get("role") not in AUTHOR_ROLES:
                continue
            shared = [c for c in (b.get("touched_coords") or []) if _coord_overlaps(c, mine)]
            issue = independence_issue(root, author, aud) if shared else None
            if issue:
                out.append(
                    f"auditor {aud} checks {', '.join(shared)} authored by {author} ({b['role']}): {issue}"
                )
    return out


def utc_now_str() -> str:
    return datetime.now(UTC).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def discover_root(explicit: str | None = None) -> Path:
    if explicit:
        return Path(explicit).expanduser().resolve()
    env = os.environ.get("HZM_ROOT")
    if env:
        return Path(env).expanduser().resolve()
    here = Path(__file__).resolve()
    for cand in (here.parent.parent, Path.cwd().resolve(), *Path.cwd().resolve().parents):
        if (cand / "projects.json").is_file():
            return cand
    for cand in (here.parent.parent, Path.cwd().resolve(), *Path.cwd().resolve().parents):
        if (cand / "audit_lane").is_dir():
            return cand
    return here.parent.parent


def load_projects_index(root: Path) -> dict[str, dict]:
    """The canonical registry parser (bad rows dropped, never named) plus seat_flag's extra checks."""
    import hzm_paths

    registry = root / "projects.json"
    if not registry.is_file():
        return {}
    projects = hzm_paths.parse_projects_index(json.loads(registry.read_text(encoding="utf-8-sig")), root)
    for row in projects.values():
        if ".human-ai-cockpit" in Path(row["path"]).as_posix().lower().split("/"):
            raise InputRefusedError("Personal notebooks cannot be projects")
    # A private child inside a public or unclassified checkout cannot safely commit its own flags.
    public = [Path(r["path"]) for r in projects.values() if r["visibility"] not in ("private", "commercial")]
    for key, row in projects.items():
        if row["visibility"] in ("private", "commercial") and any(
            Path(row["path"]).is_relative_to(parent) for parent in public
        ):
            raise ValueError(f"{key}: private project nested inside a public or unclassified checkout")
    return projects


def resolve_repo(root: Path, repo_arg: str) -> tuple[str, Path, str]:
    """The canonical resolver (hzm_paths.resolve_repo_in) over the canonical index."""
    import hzm_paths

    candidate = (root / repo_arg).resolve()
    if ".human-ai-cockpit" in candidate.as_posix().lower().split("/"):
        raise InputRefusedError("Personal notebooks cannot be projects")
    return hzm_paths.resolve_repo_in(root, repo_arg, load_projects_index(root))


def hzm_state_dir(root: Path, repo_id: str, repo_path: Path, visibility: str) -> tuple[Path, str]:
    """Storage placement from the canonical hzm_paths.hzm_state_dir, plus a seat-directory redirect check."""
    import hzm_paths

    path, placement = hzm_paths.hzm_state_dir(root, repo_id, repo_path, visibility)
    seats = path / "seats"
    if seats.resolve() != seats:
        raise InputRefusedError("Refusing a redirected seat directory")
    return path, placement


def _utc(text: str) -> datetime:
    if not isinstance(text, str):
        raise TypeError("Expected a UTC timestamp")
    when = datetime.fromisoformat(text)
    if when.tzinfo is None or when.utcoffset() != UTC.utcoffset(None):
        raise InputRefusedError("A UTC timestamp is required")
    return when


def _seat(value: str) -> str:
    import hzm_paths

    return hzm_paths.clean_seat(value)  # checks the original value first; never echoes it


def _check_safe_text(fields: list[str]) -> None:
    import hzm_paths

    label = hzm_paths.forbidden_label("\n".join(f for f in fields if f))
    if label is not None:
        raise InputRefusedError(f"Refusing to write seat flag containing {label}.")


def _git_stdout(repo_path: Path | None, args: list[str]) -> str | None:
    if not repo_path or not (repo_path / ".git").exists():
        return None
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_path), *args],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode != 0:
            return None
        return proc.stdout.strip()
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return None


def git_head_info(repo_path: Path | None) -> tuple[str | None, str | None]:
    out = _git_stdout(repo_path, ["rev-parse", "--short", "HEAD", "--abbrev-ref", "HEAD"])
    if out:
        lines = [line.strip() for line in out.splitlines() if line.strip()]
        if len(lines) >= 2:
            return lines[0], lines[1]
    head = _git_stdout(repo_path, ["rev-parse", "--short", "HEAD"])
    branch = _git_stdout(repo_path, ["rev-parse", "--abbrev-ref", "HEAD"])
    return head, branch


def history(
    repo: Path,
    previous: str | None,
    live: str | None,
    limit: int = 20,
    *,
    live_verified: bool = False,
) -> tuple[str, list[str]]:
    """Resolve old short/full IDs and distinguish missing history from a clean pickup."""
    if not previous:
        return "no_checkpoint", []
    if not live or not isinstance(previous, str) or not COMMIT_RE.fullmatch(previous):
        return "unavailable", []
    if live_verified and previous == live:
        return "current", []
    both = _git_stdout(repo, ["rev-parse", "--verify", previous + "^{commit}", live + "^{commit}"])
    if both:
        parts = [line.strip() for line in both.splitlines() if line.strip()]
        if len(parts) == 2:
            old, current = parts[0], parts[1]
        else:
            old = _git_stdout(repo, ["rev-parse", "--verify", previous + "^{commit}"])
            current = _git_stdout(repo, ["rev-parse", "--verify", live + "^{commit}"])
    else:
        old = _git_stdout(repo, ["rev-parse", "--verify", previous + "^{commit}"])
        current = _git_stdout(repo, ["rev-parse", "--verify", live + "^{commit}"])
    if not old or not current:
        return "unavailable", []
    if old == current:
        return "current", []
    common = _git_stdout(repo, ["merge-base", old, current])
    if not common:
        return "unavailable", []
    if common != old:
        return "diverged", []
    # A stop receipt points at its parent. Ignore commits which only update seat flags.
    records = _git_stdout(
        repo,
        [
            "log",
            "--oneline",
            f"-n{limit + 1}",
            f"{old}..{current}",
            "--",
            ".",
            ":(exclude).hzm/seats/**",
        ],
    )
    if records is None:
        return "unavailable", []
    lines = records.splitlines()
    if not lines:
        return "flags_only", []
    return ("truncated" if len(lines) > limit else "behind"), lines[:limit]


def _read_flag(path: Path, repo_id: str) -> dict:
    if path.is_symlink():
        raise InputRefusedError("Refusing a redirected seat flag file.")
    data = json.loads(path.read_text(encoding="utf-8"))
    if (
        not isinstance(data, dict)
        or data.get("schema_version") != FLAG_SCHEMA
        or data.get("repo_id") != repo_id
        or data.get("seat") != path.stem
        or not SEAT_RE.fullmatch(path.stem)
    ):
        raise InputRefusedError("Wrong schema or identity in a seat flag file.")
    if any(
        data.get(k) is not None and not isinstance(data[k], str)
        for k in (
            "repo_head",
            "updated_utc",
            "last_action",
            "knows_up_to",
            "run_id",
            "task",
            "delta_sha256",
            "mode",
            "role",
            "parent_run",
        )
    ):
        raise InputRefusedError("Invalid field in a seat flag file.")
    for key in ("open_threads", "left_untouched", "verified_checks", "touched_coords"):
        items = data.get(key, [])
        if not isinstance(items, list) or any(not isinstance(i, str) for i in items):
            raise InputRefusedError("Invalid field in a seat flag file.")
    nxt = data.get("next")
    if nxt is not None and (
        not isinstance(nxt, dict)
        or set(nxt) - {"step", "depth", "breadth"}
        or not isinstance(nxt.get("step"), str)
        or not nxt["step"].strip()
        or any(
            not isinstance(nxt.get(k, []), list) or any(not isinstance(i, str) for i in nxt.get(k, []))
            for k in ("depth", "breadth")
        )
    ):
        raise InputRefusedError("Invalid next in a seat flag file.")
    if data.get("depth") is not None:
        dval = data["depth"]
        if not isinstance(dval, int) or isinstance(dval, bool) or not (0 <= dval <= 4):
            raise InputRefusedError("Invalid depth in a seat flag file.")
    if data.get("phase") == "active" and not (data.get("run_id") and data.get("started_utc")):
        raise InputRefusedError("Incomplete active run in a seat flag file.")
    if data.get("phase") not in (None, "active", "stopped", "blocked"):
        raise InputRefusedError("Unknown phase in a seat flag file.")
    return data


def load_seat_flags(state_dir: Path, repo_id: str) -> dict[str, dict]:
    return {
        path.stem: _read_flag(path, repo_id) for path in sorted((state_dir / "seats").glob("*.json"))
    }


def _store(flag_path: Path, record: dict, previous: dict) -> None:
    """Serialize local transitions per seat. Remote writers must also check the Git head."""
    lock = flag_path.with_suffix(".lock")
    try:
        lock.mkdir()
    except FileExistsError:
        raise ValueError(f"Seat update in progress. Inspect {lock} if interrupted.") from None
    try:
        current = _read_flag(flag_path, record["repo_id"]) if flag_path.exists() else {}
        if current != previous or flag_path.is_symlink():
            raise InputRefusedError("Seat changed during update. Run pickup again.")
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=flag_path.parent, prefix=".seat-", delete=False
        ) as f:
            tmp = Path(f.name)
            try:
                json.dump(record, f, ensure_ascii=False, indent=2)
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())
            except (OSError, UnicodeError, ValueError, TypeError):
                f.close()
                tmp.unlink(missing_ok=True)
                raise
        try:
            os.replace(tmp, flag_path)
        finally:
            tmp.unlink(missing_ok=True)
    finally:
        lock.rmdir()


def cmd_plant(args: argparse.Namespace, root: Path) -> int:
    seat = _seat(args.seat)
    repo_id, repo_path, vis = resolve_repo(root, args.repo)
    if not repo_path.is_dir():
        raise ValueError(f"{repo_id} is missing. Check the workspace mapping.")
    state_dir, placement = hzm_state_dir(root, repo_id, repo_path, vis)
    target = state_dir / "seats" / f"{seat}.json"
    previous = _read_flag(target, repo_id) if target.exists() else {}
    active = previous.get("phase") == "active"
    first_seat, base_previous = seat, previous
    if args.cmd == "stop":
        if not active or previous.get("run_id") != args.run_id:
            # A parallel thread of the same seat runs under a versioned name; find it by run ID.
            seat, target, previous = _find_run(state_dir, repo_id, seat, args.run_id)
            active = True
    elif active:
        if getattr(args, "exclusive", False):
            raise InputRefusedError("Seat already active. Resume that run or use a distinct seat ID.")
        seat, target, previous = _free_version(state_dir, repo_id, seat)
        active = previous.get("phase") == "active"
    head, branch = git_head_info(repo_path)
    head = args.head or head
    branch = args.branch or branch
    if head and not COMMIT_RE.fullmatch(head):
        raise InputRefusedError("Expected a hexadecimal Git commit ID")
    stamp = args.as_of or utc_now_str()
    now = _utc(stamp)
    if previous.get("updated_utc") and _utc(previous["updated_utc"]) > now:
        raise InputRefusedError("Checkpoint time precedes the previous flag")
    if args.cmd == "stop" and args.blocked and not args.open:
        raise InputRefusedError("Record a blocker and next step with --open")
    if not args.knows.strip():
        raise InputRefusedError("Supply a task or checkpoint summary")
    delta_file = state_dir / "PROJECT_DELTA.md"
    delta_sha = _delta_sha256(delta_file) if delta_file.is_file() and not delta_file.is_symlink() else None
    record = {
        "schema_version": FLAG_SCHEMA,
        "seat": seat,
        "repo_id": repo_id,
        "visibility": vis,
        "placement": placement,
        "updated_utc": stamp,
        "repo_head": head,
        "branch": branch,
        "delta_sha256": delta_sha,
        "knows_up_to": args.knows.strip(),
        "last_action": (args.last_action or "").strip(),
        "touched_coords": args.coords or [],
        "open_threads": args.open or [],
        "left_untouched": args.untouched or [],
        "verified_checks": args.checks or [],
    }
    if args.cmd == "start":
        record.update(
            phase="active",
            run_id=uuid.uuid4().hex,
            started_utc=stamp,
            task=args.knows.strip(),
            last_action="Started " + args.knows.strip(),
            knows_up_to=previous.get("knows_up_to", "") or base_previous.get("knows_up_to", ""),
            previous_head=previous.get("repo_head") or base_previous.get("repo_head"),
            open_threads=args.open if args.open is not None else previous.get("open_threads", []),
        )
    elif args.cmd == "stop":
        record.update(
            phase="blocked" if args.blocked else "stopped",
            run_id=args.run_id,
            started_utc=previous.get("started_utc"),
            task=previous.get("task", ""),
            start_head=previous.get("repo_head"),
            last_action=record["last_action"] or record["knows_up_to"],
        )
        for attr, field in (
            ("coords", "touched_coords"),
            ("open", "open_threads"),
            ("untouched", "left_untouched"),
        ):
            if getattr(args, attr) is None:
                record[field] = previous.get(field, [])
    # Mode, role, depth and parent run: a stop keeps the run's own; start and plant take the
    # options, else the environment a caller (cross_invoke, swarm_ctl) passes down.
    for field, value, env, norm in (
        ("mode", getattr(args, "mode", None), "HZM_MODE", _mode),
        ("role", getattr(args, "role", None), "HZM_ROLE", _role),
        ("depth", getattr(args, "depth", None), "HZM_DEPTH", _depth),
        ("parent_run", getattr(args, "parent_run", None), "HZM_PARENT_RUN_ID", None),
    ):
        if value is None and args.cmd == "stop":
            value = previous.get(field)
        elif value is None:
            value = os.environ.get(env) or None
        if value is not None and norm is not None:
            value = norm(value)
        if field == "parent_run" and value is not None and not RUN_REF_RE.fullmatch(value):
            raise InputRefusedError("Invalid parent run reference (pattern).")
        if value is not None:
            record[field] = value
    nxt = _next_node(args, previous)
    if nxt:
        record["next"] = nxt
    # Final gate on the whole serialized record (every field, including ones added later) and the filename.
    _check_safe_text([json.dumps(record, ensure_ascii=False), target.name])
    target.parent.mkdir(parents=True, exist_ok=True)
    _store(target, record, previous)
    payload = {"status": "PASS", "action": "planted", "path": str(target), "flag": record}
    if not getattr(args, "no_alloc_track", False):
        alloc_update = _sync_flag_alloc(root, args, first_seat, record)
        if alloc_update:
            payload["alloc"] = alloc_update
            if alloc_update.get("warning"):
                payload.setdefault("alloc_warnings", []).append(alloc_update["warning"])
    if record.get("role") == "auditor" and record.get("phase", "active") == "active":
        peers = {k: v for k, v in load_seat_flags(state_dir, repo_id).items() if k != seat}
        warnings = role_warnings(root, {**peers, seat: record}, only=seat)
        if warnings:
            payload["warnings"] = warnings
    if seat != first_seat:
        payload["versioned_from"] = first_seat
        payload["note"] = (
            f"{first_seat} has another active run; this run is recorded as {seat}. "
            "Stop it with its run ID (either seat name works)."
        )
    return _emit(payload, args.json, 0)


MAX_SEAT_VERSIONS = 99


def _versions(seat: str):
    """The seat itself, then seat-2, seat-3, ... within the seat-name pattern."""
    yield seat
    for n in range(2, MAX_SEAT_VERSIONS + 1):
        name = f"{seat}-{n}"
        if SEAT_RE.fullmatch(name):
            yield name


def _free_version(state_dir: Path, repo_id: str, seat: str) -> tuple[str, Path, dict]:
    """First version of a seat with no active run, for a parallel thread of the same seat."""
    for name in _versions(seat):
        path = state_dir / "seats" / f"{name}.json"
        flag = _read_flag(path, repo_id) if path.exists() else {}
        if flag.get("phase") != "active":
            return name, path, flag
    raise ValueError(f"All {MAX_SEAT_VERSIONS} versions of {seat} are active. Stop one first.")


def _find_run(state_dir: Path, repo_id: str, seat: str, run_id: str) -> tuple[str, Path, dict]:
    """The active run with this ID under the seat or one of its versions."""
    for name in _versions(seat):
        path = state_dir / "seats" / f"{name}.json"
        if not path.exists():
            continue
        flag = _read_flag(path, repo_id)
        if flag.get("phase") == "active" and flag.get("run_id") == run_id:
            return name, path, flag
    raise InputRefusedError("No matching active run. Check pickup before closing a seat.")


def _next_node(args: argparse.Namespace, previous: dict) -> dict | None:
    """Forward node: one step, its ordered depth and the breadth it touches.

    `--next` sets the step. `--next ""` clears the node. Omitting all three
    options carries the previous node forward, as with open threads.
    """
    step = getattr(args, "next", None)
    depth = getattr(args, "next_depth", None)
    breadth = getattr(args, "next_breadth", None)
    if step is None and depth is None and breadth is None:
        old = previous.get("next")
        return dict(old) if isinstance(old, dict) else None
    if step is not None and not step.strip():
        if depth or breadth:
            raise InputRefusedError("Give --next a step before adding depth or breadth")
        return None
    old = previous.get("next") if isinstance(previous.get("next"), dict) else {}
    step = (step or old.get("step") or "").strip()
    if not step:
        raise InputRefusedError("Give --next a step before adding depth or breadth")
    node = {"step": step}
    depth = [d.strip() for d in (depth if depth is not None else old.get("depth", [])) if d.strip()]
    breadth = [b.strip() for b in (breadth if breadth is not None else old.get("breadth", [])) if b.strip()]
    if depth:
        node["depth"] = depth
    if breadth:
        node["breadth"] = breadth
    return node


_TOKEN_RE = re.compile(r"[A-Za-z0-9_./·:-]+")
_STOP = frozenset(
    ["this", "that", "with", "from", "into", "then", "than", "they", "them", "have", "been", "were", "will", "what", "when", "which", "while", "your", "their", "there", "here", "about", "after", "before", "check", "review", "update", "open", "next", "step", "work"]
)


def _tokens(text: str) -> set[str]:
    out = set()
    for raw in _TOKEN_RE.findall(text.lower()):
        tok = raw.strip(".:-/")
        # Matrix coordinates (r39, r34·t3) are short but specific.
        if (len(tok) >= 4 and tok not in _STOP) or re.fullmatch(r"r\d+(?:[·.]t\d+)?", tok):
            out.add(tok)
            # Paths also match by file name: tools/seat_flag.py ~ seat_flag.py.
            if "/" in tok:
                out.add(tok.rsplit("/", 1)[-1])
    return out


def _next_relevance(flag: dict, task: str, coords: list[str]) -> list[str]:
    """Return the terms tying a peer's forward node to the current task (empty if unrelated)."""
    nxt = flag.get("next")
    if not isinstance(nxt, dict):
        return []
    hits: list[str] = []
    scopes = list(nxt.get("breadth", [])) + list(flag.get("touched_coords") or [])
    if coords:
        hits += [sc for sc in scopes if re.match(r"^(R\d|NEW:|SINGLETON:)", sc, re.IGNORECASE)
                 and _coord_overlaps(sc, coords) and not sc.upper().startswith("SINGLETON:")]
    if task:
        mine = _tokens(task)
        theirs = _tokens(" ".join([nxt.get("step", ""), *nxt.get("breadth", [])]))
        hits += sorted(mine & theirs)
    return list(dict.fromkeys(hits))


def _layer_next(flag: dict, level: str) -> dict | None:
    nxt = flag.get("next")
    if not isinstance(nxt, dict):
        return None
    if level == "step":
        return {"step": nxt["step"], "more": bool(nxt.get("depth") or nxt.get("breadth"))}
    return dict(nxt)


def _delta_sha256(delta_path: Path) -> str | None:
    if not delta_path.is_file() or delta_path.is_symlink():
        return None
    return hashlib.sha256(delta_path.read_bytes()).hexdigest()[:12]


def _delta_digest(text: str, max_chars: int = 800) -> str:
    """Compact bounded digest of PROJECT_DELTA.md for new or behind seats in --brief mode.

    Keeps the header/status lines, the Carry forward section, up to 2 recent bullets from
    What changed, and up to 2 bullets from Rejected (dead-end hypotheses + evidence so a
    cold seat doesn't retry them), strictly capped at max_chars.
    """
    lines = [ln.rstrip() for ln in text.replace("\r\n", "\n").splitlines()]
    out: list[str] = []
    section = "head"
    changed_bullets = 0
    rejected_bullets = 0
    for ln in lines:
        s = ln.strip()
        if s.startswith("## "):
            hdr = s[3:].strip().lower()
            if "carry forward" in hdr:
                section = "carry"
                out.append(ln)
            elif "what changed" in hdr:
                section = "changed"
                out.append(ln)
            elif "rejected" in hdr:
                section = "rejected"
                out.append(ln)
            else:
                section = "other"
            continue
        if not s:
            continue
        if section == "head":
            if len(out) < 3:
                out.append(ln)
        elif section == "carry":
            out.append(ln)
        elif section == "changed" and s.startswith("- ") and changed_bullets < 2:
            out.append(ln if len(ln) <= 220 else hzm_paths.redact_clip(ln, 217, keep="head").rstrip() + "...")
            changed_bullets += 1
        elif section == "rejected" and s.startswith("- ") and rejected_bullets < 2:
            out.append(ln if len(ln) <= 180 else hzm_paths.redact_clip(ln, 177, keep="head").rstrip() + "...")
            rejected_bullets += 1
    digest = "\n".join(out).strip()
    if not digest:
        digest = text.strip()
    if len(digest) > max_chars:
        digest = hzm_paths.redact_clip(digest, max_chars - 3, keep="head").rstrip() + "..."
    return digest


def _norm_coord(coord: str) -> str:
    return coord.strip().replace(".", "·").upper()


def _coord_overlaps(scope: str, filters: list[str]) -> bool:
    s = _norm_coord(scope)
    if s.startswith("SINGLETON:"):
        return True
    for raw in filters:
        f = _norm_coord(raw)
        if not f:
            continue
        if s == f or s.startswith(f + "·") or f.startswith(s + "·"):
            return True
    return False


def _filter_campaign(camp: dict | None, filters: list[str]) -> tuple[dict | None, int]:
    if not camp or camp.get("error") or not filters:
        return camp, 0
    filtered = dict(camp)
    omitted = 0
    for key in ("review_wanted", "up_for_grabs", "blocked", "stale"):
        rows = camp.get(key)
        if not isinstance(rows, list):
            continue
        kept = []
        for row in rows:
            scopes = row.get("scopes") if isinstance(row, dict) else None
            line = row.get("line", "") if isinstance(row, dict) else str(row)
            if isinstance(scopes, list) and scopes:
                match = any(_coord_overlaps(sc, filters) for sc in scopes)
            else:
                match = any(_norm_coord(f) in _norm_coord(line) for f in filters)
            if match:
                kept.append(row)
            else:
                omitted += 1
        filtered[key] = kept
    return filtered, omitted


def _entry_points(repo: Path) -> list[str]:
    """Return existing repo-local starting documents, in expected reading order."""
    names = ["AGENTS.md", "COLD_START.md", "README.md"]
    return [n for n in names if (repo / n).is_file() and not (repo / n).is_symlink()]


def _campaign_summary(
    root: Path, repo_id: str, repo: Path, vis: str, state: Path, placement: str, seat: str, brief: bool
) -> dict | None:
    """Campaign plan next to the delta. An unreadable plan never blocks a pickup."""
    if not (state / "campaign").is_dir():
        return None
    try:
        import campaign
    except ImportError:
        return None
    try:
        ctx = campaign.context_for(root, repo_id, repo, vis, state, placement)
        return campaign.pickup_summary(root, ctx, seat, brief=brief)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        return {"error": hzm_paths.cli_error_text(exc)}


def _inbox_summary(
    root: Path,
    repo_id: str,
    repo: Path,
    vis: str,
    seat: str,
    brief: bool,
    *,
    include_global: bool = False,
) -> dict | None:
    try:
        import seat_bus
    except ImportError as exc:
        return {"error": hzm_paths.cli_error_text(exc)} if include_global else None
    try:
        if include_global:
            return seat_bus.pickup_unread_summary(
                root, repo_id, repo, vis, seat, brief=brief, include_global=True
            )
        return seat_bus.pickup_unread_summary(root, repo_id, repo, vis, seat, brief=brief)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        return {"error": hzm_paths.cli_error_text(exc)}


def _send_command(repo_id: str, seat: str) -> str | None:
    """Return the seat_bus command that leaves another seat a message."""
    if not Path(__file__).with_name("seat_bus.py").is_file():
        return None
    return (
        f"python -B tools/seat_bus.py send --repo {repo_id} --from {seat} --to TARGET "
        '--kind handoff --subject "TITLE" --body "TEXT"'
    )


def _alloc_routing_hint(alloc_summary: dict | None) -> dict | None:
    """Compute compact PRO_CONSERVE routing hint using alloc_watch's shared threshold."""
    if not isinstance(alloc_summary, dict):
        return None
    try:
        import alloc_watch

        return alloc_watch.build_pro_conserve_hint(alloc_summary.get("platforms"))
    except ImportError:
        pass
    low_seats: list[str] = []
    platforms = alloc_summary.get("platforms")
    if isinstance(platforms, dict):
        for name, info in sorted(platforms.items()):
            if name == "local_oss" or not isinstance(info, dict):
                continue
            rem = info.get("est_remaining_pct")
            if rem is None:
                rem = info.get("remaining_pct")
            if isinstance(rem, (int, float)) and not isinstance(rem, bool) and float(rem) < 25.0:
                low_seats.append(f"{name}:{round(float(rem), 1)}%")
    if not low_seats:
        return None
    return {
        "mode": "PRO_CONSERVE",
        "threshold_pct": 25.0,
        "low_seats": low_seats,
        "tip": "Prefer free_swarm --recall with verify_cmd for leaf work",
    }


def _packet_typed_alloc_platforms(root: Path, now: datetime) -> dict[str, dict] | None:
    """Read-only typed evaluation of all configured platforms for shared PRO_CONSERVE routing."""
    try:
        import alloc_watch
    except ImportError:
        return None
    try:
        path = alloc_watch.alloc_state_path(root)
        if not path.is_file():
            return None
        state = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(state, dict):
            return None
        thresholds = state.get("thresholds") if isinstance(state.get("thresholds"), dict) else {}
        raw_plats = state.get("platforms") if isinstance(state.get("platforms"), dict) else {}
        evaluated: dict[str, dict] = {}
        for pname, pentry in raw_plats.items():
            if not isinstance(pentry, dict):
                continue
            entry = dict(pentry)
            if not entry.get("unlimited"):
                reset_dt = alloc_watch._parse_utc(entry.get("reset_utc"))
                if reset_dt is not None and now >= reset_dt:
                    entry["anchor_pct"] = 100.0
                    entry["anchor_source"] = "auto_reset"
                    entry["reset_utc"] = None
                    entry["runs_since_anchor"] = 0
                    entry["throttled"] = False
            evaluated[str(pname)] = alloc_watch.evaluate_platform(entry, thresholds, now)
        return evaluated
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
        return None


def _pickup_recall_pointers(
    query: str,
    *,
    vault_only: bool,
    top_k: int = 3,
) -> tuple[list[dict] | None, str | None]:
    """Optional ~15 ms local Goldwave :8788 lookup returning validated exact file:line pointers."""
    q = query.strip()
    if not q:
        return None, None
    import urllib.error
    import urllib.parse
    import urllib.request

    gw_url = os.environ.get("HZM_GOLDWAVE_URL", "http://127.0.0.1:8788").rstrip("/")
    qs = urllib.parse.urlencode(
        {"q": hzm_paths.redact_clip(q, 220, keep="head"), "top": max(1, min(6, int(top_k))), "vault_only": "1" if vault_only else "0"}
    )
    try:
        with urllib.request.urlopen(f"{gw_url}/api/recall?{qs}", timeout=0.35) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (OSError, ValueError, urllib.error.URLError):
        return None, None
    if not isinstance(data, dict):
        return None, "malformed recall response (expected JSON object)"
    raw_results = data.get("results")
    if raw_results is None:
        return None, None
    if not isinstance(raw_results, list):
        return None, "malformed recall response (expected results list)"
    hits: list[dict] = []
    for item in raw_results[:top_k]:
        if not isinstance(item, dict):
            continue
        if vault_only and (
            item.get("sensitivity") != "vault_ok" or item.get("content_verified") is not True
        ):
            continue
        rel_path = item.get("rel_path")
        if not isinstance(rel_path, str) or not rel_path.strip():
            continue
        s_line = item.get("start_line", 1)
        e_line = item.get("end_line", s_line)
        hits.append(
            {
                "path": rel_path,
                "lines": f"{s_line}-{e_line}",
                "score": item.get("score"),
            }
        )
    return (hits or None), None


def _alloc_summary(root: Path, brief: bool) -> dict | None:
    try:
        import alloc_watch
    except ImportError:
        return None
    try:
        try:
            return alloc_watch.pickup_alloc_summary(root, brief=brief, read_only=True)
        except TypeError:
            return alloc_watch.pickup_alloc_summary(root, brief=brief)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        return {"error": hzm_paths.cli_error_text(exc)}


BIG_ALLOC_MODES = frozenset({"audit_prep", "campaign_multi_agent"})


def _sync_flag_alloc(root: Path, args: argparse.Namespace, seat_name: str, record: dict) -> dict | None:
    """Update alloc_watch & audit_lane/LIVE_ALLOC.md only on big runs or explicit calibration.

    Silent by default on routine fast_solo (gsd) turns so tracking never burns tokens
    or double-counts multi-repo syncs. Engages automatically on do-it-right / beast runs,
    explicit --alloc-track, or explicit --alloc-pct.
    """
    alloc_pct = getattr(args, "alloc_pct", None)
    force_track = bool(getattr(args, "alloc_track", False))
    big_mode = str(record.get("mode") or "") in BIG_ALLOC_MODES
    if alloc_pct is None and not force_track and not big_mode:
        return None
    reset_h = getattr(args, "alloc_reset_hours", None)
    note = getattr(args, "alloc_note", None) or ""
    if alloc_pct is None and not (root / "audit_lane").is_dir():
        return None
    try:
        import alloc_watch
    except ImportError:
        return None
    try:
        run_id = str(record.get("run_id") or "")
        info: dict | None = None
        warning = ""
        if args.cmd == "start":
            if alloc_pct is not None:
                set_res = alloc_watch.set_anchor(
                    root,
                    platform=seat_name,
                    remaining_pct=float(alloc_pct),
                    reset_in_hours=float(reset_h) if reset_h is not None else None,
                    note=note,
                    source="seat_flag:start",
                )
                info = set_res.get("platform")
            if run_id:
                res = alloc_watch.reserve_run(root, platform=seat_name, run_id=run_id, ignore_floor=True)
                info = res.get("info") or info
                if res.get("decision") == "WARN":
                    fb = ", ".join(res.get("fallback_platforms") or [])
                    warning = res.get("reason", "") + (f" (fallbacks: {fb})" if fb else "")
        elif args.cmd == "stop":
            if run_id:
                settle = alloc_watch.settle_run(root, platform=seat_name, run_id=run_id)
                info = settle.get("platform")
            if alloc_pct is not None:
                set_res = alloc_watch.set_anchor(
                    root,
                    platform=seat_name,
                    remaining_pct=float(alloc_pct),
                    reset_in_hours=float(reset_h) if reset_h is not None else None,
                    note=note,
                    source="seat_flag:stop",
                )
                info = set_res.get("platform")
        elif alloc_pct is not None:
            set_res = alloc_watch.set_anchor(
                root,
                platform=seat_name,
                remaining_pct=float(alloc_pct),
                reset_in_hours=float(reset_h) if reset_h is not None else None,
                note=note,
                source="seat_flag:plant",
            )
            info = set_res.get("platform")
        if info is None:
            return None
        return {
            "platform": info.get("platform"),
            "status": info.get("status"),
            "est_remaining_pct": info.get("est_remaining_pct"),
            "runs_last_5h": info.get("runs_last_5h"),
            "live_alloc_path": str(alloc_watch.live_alloc_doc_path(root)),
            **({"warning": warning} if warning else {}),
        }
    except (OSError, ValueError, TypeError, KeyError):
        return None


def canonical_packet_sha256(payload: dict) -> str:
    """Deterministic SHA-256 hex digest of canonical packet JSON excluding volatile fields."""
    core = {k: v for k, v in payload.items() if k not in PACKET_VOLATILE_KEYS}
    encoded = json.dumps(
        core, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _resolve_seat_platform(root: Path, seat: str, alloc_watch_mod) -> str:
    """Resolve a seat name (including versioned threads) to its alloc_watch platform."""
    aliases = getattr(alloc_watch_mod, "PLATFORM_ALIASES", {})
    low = seat.strip().lower()
    base = base_seat(low)
    if low in aliases:
        return aliases[low]
    if base in aliases:
        return aliases[base]
    fam = seat_family(root, low)
    if fam != "unknown":
        return alloc_watch_mod.normalize_platform(fam)
    return alloc_watch_mod.normalize_platform(base)


def _packet_alloc_summary(root: Path, seat: str, *, now: datetime) -> tuple[str | None, str | None]:
    """Read-only 1-line calibrated alloc status for this seat's platform (zero disk mutation)."""
    try:
        import alloc_watch
        import hzm_paths
    except ImportError:
        return None, None
    try:
        plat = _resolve_seat_platform(root, seat, alloc_watch)
        state_path = hzm_paths.alloc_state_path(root)
        if state_path.is_symlink():
            raise ValueError(f"Refusing symlink alloc state: {state_path.name}")
        if state_path.is_file():
            data = json.loads(state_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("schema_version") != alloc_watch.ALLOC_SCHEMA:
                raise ValueError(f"Malformed alloc_watch state: {state_path.name}")
            raw_thresh = data.get("thresholds")
            thresholds = raw_thresh if isinstance(raw_thresh, dict) else {}
            raw_platforms = data.get("platforms")
            raw_entry = raw_platforms.get(plat) if isinstance(raw_platforms, dict) else None
            entry = (
                alloc_watch._normalize_entry(plat, dict(raw_entry))
                if isinstance(raw_entry, dict)
                else alloc_watch._default_platform_entry(plat)
            )
        else:
            thresholds = {}
            entry = alloc_watch._default_platform_entry(plat)

        # Evaluate expired reset windows and expired notes in memory only via canonical alloc_watch logic.
        alloc_watch._apply_auto_resets({"platforms": {plat: entry}}, now)

        info = alloc_watch.evaluate_platform(entry, thresholds, now)
        status = info["status"]
        note = " ".join(str(info.get("note") or "").split())
        note = hzm_paths.redact_secrets(note)  # redact first, clip after
        if len(note) > 80:
            note = note[:77].rstrip() + "..."
        note_tag = f" [{note}]" if note else ""

        if status == "UNLIMITED":
            return f"{plat}=UNLIMITED{note_tag}", None

        est = info.get("est_remaining_pct")
        if est is not None:
            details = [f"~{est:.1f}%"]
            reset_dt = alloc_watch._parse_utc(info.get("reset_utc"))
            if reset_dt is not None:
                details.append(f"rst={reset_dt.strftime('%H:%MZ')}")
            if info.get("pending_count"):
                details.append(f"active={info['pending_count']}")
            return f"{plat}={status}({','.join(details)}){note_tag}", None

        return f"{plat}={status}{note_tag}", None
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
        return None, hzm_paths.cli_error_text(exc)


def _project_unread_item(item: dict) -> dict[str, object]:
    entry: dict[str, object] = {
        "id": str(item.get("id") or ""),
        "from": str(item.get("from_seat") or ""),
        "channel": str(item.get("channel") or ""),
        "kind": str(item.get("kind") or ""),
        "priority": str(item.get("priority") or ""),
        "subject": str(item.get("subject") or ""),
    }
    if item.get("anchors"):
        entry["anchors"] = item["anchors"]
    if item.get("requires_human_clearance"):
        entry["requires_human_clearance"] = True
    return entry


def _packet_unread_messages(
    root: Path,
    repo_id: str,
    repo: Path,
    vis: str,
    seat: str,
    *,
    brief: bool,
) -> tuple[dict, str | None]:
    """Return compact repo + _global unread seat_bus headers for this seat without message bodies."""
    summary = _inbox_summary(root, repo_id, repo, vis, seat, brief, include_global=True) or {}
    fields = {}
    for prefix, key in (("", "unread_messages"), ("global_", "global_unread")):
        fields[key] = [_project_unread_item(m) for m in summary.get(prefix + "items", [])]
        if omitted := summary.get(prefix + "omitted"):
            fields[prefix + "unread_omitted"] = omitted
            if overflow := summary.get(prefix + "overflow"):
                fields[prefix + "unread_overflow"] = overflow
    return fields, summary.get("error")


def _fallback_scope_conflict(a_raw: str, b_raw: str) -> bool:
    """True freeze-conflict overlap matching matrix_freeze.scopes_overlap (no SINGLETON wildcard)."""
    try:
        import matrix_freeze as mf

        return mf.scopes_overlap(mf.parse_scope(a_raw), mf.parse_scope(b_raw))
    except (ImportError, ValueError, TypeError):
        pass
    a, b = _norm_coord(a_raw), _norm_coord(b_raw)
    if not a or not b:
        return False
    if a == b:
        return True
    if any(x.startswith(("SINGLETON:", "NEW:", "FILE:")) for x in (a, b)):
        return False
    m_a = re.fullmatch(r"(?:R(\d+))?(?:·?T(\d+))?", a)
    m_b = re.fullmatch(r"(?:R(\d+))?(?:·?T(\d+))?", b)
    if not (m_a and m_b):
        return False
    ra, ta = m_a.group(1), m_a.group(2)
    rb, tb = m_b.group(1), m_b.group(2)
    if ra and rb and ra != rb:
        return False
    if ta and tb and ta != tb:
        return False
    return bool((ra or ta) and (rb or tb))


def _packet_campaign_slice(
    root: Path,
    repo_id: str,
    repo: Path,
    vis: str,
    state: Path,
    placement: str,
    seat: str,
    *,
    now: datetime,
    all_freezes: list[dict],
    filter_coords: list[str],
    limit: int,
) -> tuple[list[dict], int, list[dict], int, str | None]:
    """Return (my_items, my_items_omitted, eligible_reviews, reviews_omitted, error)."""
    if not (state / "campaign").is_dir():
        return [], 0, [], 0, None
    try:
        import campaign
    except ImportError:
        return [], 0, [], 0, None
    try:
        ctx = campaign.context_for(root, repo_id, repo, vis, state, placement)
        items = campaign.load_items(ctx)
        seat_low = seat.lower()
        my_items: list[dict] = []
        eligible: list[dict] = []
        try:
            freezes = campaign.freeze_view(ctx.root, now) if hasattr(campaign, "freeze_view") else None
        except (OSError, ValueError, TypeError, KeyError):
            freezes = None  # freeze_conflicts below hits the same error and falls back
        for item in sorted(items.values(), key=campaign._sort_key):
            status = item["status"]
            if status in ("done", "dropped"):
                continue

            # Actionable items owned by, reserved for, or claimed for review by this seat.
            # Excludes review-needed items this seat authored and handed off (not actionable).
            is_my_work = status in ("planned", "claimed", "in-progress", "blocked") and (
                item.get("owner") == seat
                or (not item.get("owner") and item.get("for_seat") == seat)
            )
            is_my_review = status == "review-needed" and item.get("reviewer") == seat
            if is_my_work or is_my_review:
                my_entry: dict[str, object] = {
                    "id": item["id"],
                    "status": status,
                    "scopes": list(item["scopes"]),
                    "title": item["title"],
                }
                for opt_key in ("owner", "reviewer", "for_seat", "blocked_on", "next_step"):
                    if item.get(opt_key):
                        my_entry[opt_key] = item[opt_key]
                # Reserved but not ready is a different decision from ready to start.
                if waiting := campaign._waiting_on(item, items):
                    my_entry["waiting_on"] = waiting
                my_items.append(my_entry)
                continue

            # --coord narrows the reviews on offer, never the work this seat already holds.
            if filter_coords and not any(
                _coord_overlaps(sc, filter_coords) for sc in item["scopes"]
            ):
                continue

            if status != "review-needed" or item.get("reviewer"):
                continue
            if campaign._excluded(item, seat, root):
                continue
            owner = item.get("owner") or ""
            if owner and independence_issue(root, owner, seat):
                continue
            try:
                frozen = bool(
                    campaign.freeze_conflicts(ctx.root, seat, item["scopes"], now, freezes)
                    if freezes is not None
                    else campaign.freeze_conflicts(ctx.root, seat, item["scopes"], now)
                )
            except (OSError, ValueError, TypeError, KeyError):
                frozen = any(
                    str(fr.get("seat") or "").lower() != seat_low
                    and any(
                        _fallback_scope_conflict(sc, item_sc)
                        for sc in (fr.get("scopes") or [])
                        for item_sc in item["scopes"]
                    )
                    for fr in all_freezes
                )
            if frozen:
                continue
            entry: dict[str, object] = {
                "id": item["id"],
                "scopes": list(item["scopes"]),
                "owner": item.get("owner"),
                "title": item["title"],
            }
            if item.get("next_step"):
                entry["next_step"] = item["next_step"]
            eligible.append(entry)

        capped_mine = my_items[:limit] if limit > 0 else []
        omitted_mine = max(0, len(my_items) - len(capped_mine))
        capped_rev = eligible[:limit] if limit > 0 else []
        omitted_rev = max(0, len(eligible) - len(capped_rev))
        return capped_mine, omitted_mine, capped_rev, omitted_rev, None
    except (OSError, ValueError, TypeError, KeyError) as exc:
        return [], 0, [], 0, hzm_paths.cli_error_text(exc)


_PACKET_MAX_OPEN_THREADS = 3
_PACKET_OPEN_THREAD_MAX_CHARS = 120
_PACKET_TASK_MAX_CHARS = 220


def _cap_open_threads(
    items: list[object] | None,
    *,
    max_items: int = _PACKET_MAX_OPEN_THREADS,
    max_chars: int = _PACKET_OPEN_THREAD_MAX_CHARS,
) -> tuple[list[str], int]:
    """Bound open_threads in pickup packets so one verbose peer flag cannot blow up every boot."""
    cleaned = [" ".join(str(x).split()) for x in (items or []) if str(x).strip()]
    if not cleaned:
        return [], 0
    kept = [hzm_paths.redact_clip(x, max_chars, keep="head") for x in cleaned[:max_items]]
    return kept, max(0, len(cleaned) - len(kept))


def _format_open_threads_bracket(items: list[str] | None, omitted: int = 0) -> str:
    if not items and not omitted:
        return ""
    body = "; ".join(str(x) for x in (items or []))
    suffix = f" (+{omitted} more; full pickup)" if omitted else ""
    return f" [open: {body}{suffix}]"


def _build_pickup_packet(
    *,
    root: Path,
    seat: str,
    repo_id: str,
    repo: Path,
    vis: str,
    state: Path,
    placement: str,
    live: str | None,
    branch: str | None,
    relation: str,
    commits: list[str],
    commit_limit: int,
    delta_sha: str | None,
    delta_state: str,
    delta_text: str | None,
    mine: dict | None,
    flags: dict[str, dict],
    warnings: list[str],
    all_freezes: list[dict],
    freezes: list[dict],
    filter_coords: list[str],
    relevance: dict[str, list[str]],
    brief: bool,
    now: datetime,
    with_recall: bool = False,
    recall_task: str = "",
) -> dict:
    """Assemble one deterministic, coarsest-exact single-call boot packet for (seat, repo)."""
    my_run: dict[str, object] | None = None
    if mine and mine.get("phase") in {"active", "blocked"}:
        my_opens, my_opens_omitted = _cap_open_threads(mine.get("open_threads") or [])
        my_task_raw = str(mine.get("task") or mine.get("last_action") or mine.get("knows_up_to") or "")
        my_run = {
            "run_id": mine.get("run_id"),
            "phase": mine.get("phase"),
            "task": hzm_paths.redact_clip(" ".join(my_task_raw.split()), _PACKET_TASK_MAX_CHARS, keep="head") if my_task_raw else "",
            "started_utc": mine.get("started_utc"),
            "repo_head": mine.get("repo_head"),
            "touched_coords": list(mine.get("touched_coords") or []),
            "open_threads": my_opens,
        }
        if my_opens_omitted:
            my_run["open_threads_omitted"] = my_opens_omitted
        if mine.get("mode"):
            my_run["mode"] = mine["mode"]
        if mine.get("role"):
            my_run["role"] = mine["role"]
        if mine.get("depth") is not None:
            my_run["depth"] = mine["depth"]

    active_peers: list[dict] = []
    for peer_seat in sorted(flags):
        flag = flags[peer_seat]
        if flag.get("phase") not in {"active", "blocked"}:
            continue
        if filter_coords and not (
            any(_coord_overlaps(sc, filter_coords) for sc in (flag.get("touched_coords") or []))
            or relevance.get(peer_seat)
        ):
            continue
        peer_opens, peer_opens_omitted = _cap_open_threads(flag.get("open_threads") or [])
        peer_task_raw = str(flag.get("task") or flag.get("last_action") or flag.get("knows_up_to") or "")
        peer_entry: dict[str, object] = {
            "seat": peer_seat,
            "phase": flag.get("phase"),
            "task": hzm_paths.redact_clip(" ".join(peer_task_raw.split()), _PACKET_TASK_MAX_CHARS, keep="head") if peer_task_raw else "",
            "repo_head": flag.get("repo_head"),
            "updated_utc": flag.get("updated_utc"),
            "touched_coords": list(flag.get("touched_coords") or []),
            "open_threads": peer_opens,
        }
        if peer_opens_omitted:
            peer_entry["open_threads_omitted"] = peer_opens_omitted
        if flag.get("mode"):
            peer_entry["mode"] = flag["mode"]
        if flag.get("role"):
            peer_entry["role"] = flag["role"]
        if flag.get("depth") is not None:
            peer_entry["depth"] = flag["depth"]
        active_peers.append(peer_entry)

    overlapping_freezes = sorted(
        freezes,
        key=lambda fr: (
            str(fr.get("seat") or ""),
            tuple(fr.get("scopes") or ()),
            str(fr.get("expires_utc") or ""),
            str(fr.get("note") or ""),
        ),
    )

    errors: dict[str, str] = {}
    inbox, inbox_err = _packet_unread_messages(root, repo_id, repo, vis, seat, brief=brief)
    if inbox_err:
        errors["inbox"] = inbox_err

    item_limit = 5 if brief else 10
    my_items, my_items_omitted, eligible_reviews, reviews_omitted, review_err = (
        _packet_campaign_slice(
            root,
            repo_id,
            repo,
            vis,
            state,
            placement,
            seat,
            now=now,
            all_freezes=all_freezes,
            filter_coords=filter_coords,
            limit=item_limit,
        )
    )
    if review_err:
        errors["campaign"] = review_err

    alloc_summary, alloc_err = _packet_alloc_summary(root, seat, now=now)
    if alloc_err:
        errors["alloc"] = alloc_err

    packet_delta_digest = (
        _delta_digest(delta_text)
        if delta_text is not None and delta_state in {"unseen", "updated"}
        else None
    )

    core: dict[str, object] = {
        "schema_version": PACKET_SCHEMA,
        "status": "PASS",
        "action": "pickup_packet",
        "seat": seat,
        "repo_id": repo_id,
        "visibility": vis,
        "placement": placement,
        "repo_head": live,
        "branch": branch,
        "history": relation,
        "commits_since_last_flag": commits,
        "commit_limit": commit_limit,
        "delta_sha256": delta_sha,
        "delta_state": delta_state,
        "delta_digest": packet_delta_digest,
        "filter_coords": filter_coords,
        "my_run": my_run,
        "active_peers": active_peers,
        "role_warnings": warnings,
        "overlapping_freezes": overlapping_freezes,
        **inbox,
        "my_items": my_items,
        "eligible_reviews": eligible_reviews,
        "alloc_summary": alloc_summary,
    }
    if mine and mine.get("next"):
        core["saved_next"] = _layer_next(mine, "step")
    # Keep the originating seat's actual line, even after that seat stopped.
    # A task or coordinate match is a retrieval cue, never a new assignment.
    related = [
        {
            "seat": peer,
            "step": flags[peer]["next"]["step"],
            "repo_head": flags[peer].get("repo_head"),
            "updated_utc": flags[peer].get("updated_utc"),
            "matches": matches,
        }
        for peer, matches in sorted(relevance.items()) if matches
    ]
    if related:
        core["related_handoffs"] = related
    if my_items_omitted:
        core["my_items_omitted"] = my_items_omitted
    if reviews_omitted:
        core["eligible_reviews_omitted"] = reviews_omitted
    concurrent_active = sorted(
        {
            *([seat] if (my_run and my_run.get("phase") == "active") else []),
            *(str(p["seat"]) for p in active_peers if p.get("phase") == "active"),
        }
    )
    if len(concurrent_active) >= 2:
        core["concurrent_active_seats"] = concurrent_active
    typed_plats = _packet_typed_alloc_platforms(root, now)
    routing_hint = _alloc_routing_hint({"platforms": typed_plats} if typed_plats else None)
    if routing_hint:
        core["routing_hint"] = routing_hint

    if with_recall:
        q_parts = [recall_task] if recall_task else []
        for m in (core.get("unread_messages") or [])[:2]:
            if isinstance(m, dict) and m.get("subject"):
                q_parts.append(str(m["subject"]))
        recall_q = " ".join(q_parts).strip() or repo_id
        ptrs, recall_err = _pickup_recall_pointers(recall_q, vault_only=(vis == "public"), top_k=3)
        if recall_err:
            errors["recall"] = recall_err
        if ptrs:
            core["recall_pointers"] = ptrs

    if errors:
        core["errors"] = errors

    return {
        **core,
        "generated_utc": utc_now_str(),
        "packet_sha256": canonical_packet_sha256(core),
    }


def _can_reuse_packet(packet: dict, prior: str | None) -> bool:
    """Compare only after a fresh read. Never silence errors or uncovered overflow."""
    if prior != packet["packet_sha256"] or packet.get("errors"):
        return False
    if packet.get("my_items_omitted") or packet.get("eligible_reviews_omitted"):
        return False
    return all(
        not packet.get(p + "unread_omitted") or packet.get(p + "unread_overflow")
        for p in ("", "global_")
    )


def cmd_pickup(args: argparse.Namespace, root: Path) -> int:
    seat = _seat(args.seat)
    repo_id, repo, vis = resolve_repo(root, args.repo)
    state, placement = hzm_state_dir(root, repo_id, repo, vis)
    delta = state / "PROJECT_DELTA.md"
    if delta.is_symlink():
        raise InputRefusedError("Redirected project delta")
    flags = load_seat_flags(state, repo_id)
    live, branch = git_head_info(repo)
    mine = flags.pop(seat, None)
    previous = (mine or {}).get("repo_head")
    packet_mode = bool(getattr(args, "packet", False))
    prior = getattr(args, "if_changed", None)
    if prior is not None and (not packet_mode or not re.fullmatch(r"[0-9a-f]{64}", prior)):
        raise InputRefusedError("--if-changed needs --packet and its previous lowercase SHA-256")
    commit_limit = getattr(args, "commit_limit", None)
    if commit_limit is None:
        commit_limit = 5 if (args.brief or packet_mode) else 20
    commit_limit = max(0, int(commit_limit))
    relation, commits = history(repo, previous, live, limit=commit_limit) if commit_limit else (history(repo, previous, live, limit=1)[0], [])

    filter_coords = list(getattr(args, "coord", None) or [])
    full_delta = bool(getattr(args, "full_delta", False))
    delta_text = delta.read_text(encoding="utf-8") if delta.is_file() else None
    delta_sha = _delta_sha256(delta) if delta_text is not None else None
    if delta_text is None:
        delta_state = "missing"
    elif mine is None:
        delta_state = "unseen"
    elif mine.get("delta_sha256") and mine.get("delta_sha256") == delta_sha:
        delta_state = "unchanged"
    else:
        delta_state = "updated"

    # Mirror the lease tool's location override and half-open time interval.
    freeze_dir = root / (os.environ.get("HZM_FREEZE_DIR") or "audit_lane/matrix_freezes")
    all_freezes = []
    now = datetime.now(UTC)
    for lease in sorted((freeze_dir / "leases").glob("*.json")):
        info = json.loads(lease.read_text(encoding="utf-8"))
        if not isinstance(info, dict) or info.get("schema_version") != "harmonizer.matrix_freeze.v1":
            raise ValueError(f"Malformed lease {lease.name}. Check freeze status.")
        if (
            not isinstance(info.get("scopes"), list)
            or not info["scopes"]
            or not all(isinstance(scope, str) for scope in info["scopes"])
            or _utc(info["expires_utc"]) <= _utc(info["created_utc"])
        ):
            raise ValueError(f"Invalid lease {lease.name}. Check freeze status.")
        if _utc(info["created_utc"]) <= now < _utc(info["expires_utc"]):
            all_freezes.append({k: info.get(k) for k in ("seat", "scopes", "expires_utc", "note")})
    if filter_coords:
        freezes = [
            fr for fr in all_freezes if any(_coord_overlaps(sc, filter_coords) for sc in fr["scopes"])
        ]
    else:
        freezes = all_freezes
    omitted_freezes = len(all_freezes) - len(freezes)

    task = (getattr(args, "task", None) or "").strip()
    relevance = {k: _next_relevance(v, task, filter_coords) for k, v in flags.items()}
    every_flag = {**flags, **({seat: mine} if mine else {})}
    warnings = role_warnings(root, every_flag)
    if packet_mode:
        packet = _build_pickup_packet(
            root=root,
            seat=seat,
            repo_id=repo_id,
            repo=repo,
            vis=vis,
            state=state,
            placement=placement,
            live=live,
            branch=branch,
            relation=relation,
            commits=commits,
            commit_limit=commit_limit,
            delta_sha=delta_sha,
            delta_state=delta_state,
            delta_text=delta_text,
            mine=mine,
            flags=flags,
            warnings=warnings,
            all_freezes=all_freezes,
            freezes=freezes,
            filter_coords=filter_coords,
            relevance=relevance,
            brief=bool(args.brief),
            now=now,
            with_recall=bool(getattr(args, "with_recall", False)) or os.environ.get("HZM_PICKUP_RECALL") == "1",
            recall_task=task,
        )
        if _can_reuse_packet(packet, prior):
            receipt = {k: packet[k] for k in ("status", "seat", "repo_id", "packet_sha256")}
            return _emit({**receipt, "action": "packet_unchanged"}, args.json, 0)
        return _emit(packet, args.json, 0)
    others = flags
    if filter_coords:
        others = {
            k: v
            for k, v in others.items()
            if any(_coord_overlaps(sc, filter_coords) for sc in (v.get("touched_coords") or []))
            or (not args.brief and v.get("phase") in {"active", "blocked"})
            or relevance.get(k)
        }
    if args.brief:
        others = {
            k: {
                key: v.get(key)
                for key in (
                    "phase", "last_action", "updated_utc", "open_threads", "touched_coords",
                    "mode", "role", "depth", "parent_run", "run_id",
                )
                if v.get(key) is not None or key in ("phase", "last_action", "updated_utc")
            }
            | {"next": v.get("next")}
            for k, v in others.items()
            if v.get("phase") in {"active", "blocked"}
            or (filter_coords and any(_coord_overlaps(sc, filter_coords) for sc in (v.get("touched_coords") or [])))
            or relevance.get(k)
        }
    # Hierarchical expansion of each peer's forward node: brief pickup shows the
    # step alone unless the node matches this task; full pickup without a task
    # shows every node. A matched node carries the terms that tied it to the task.
    for k in list(others):
        v = others[k] = dict(others[k])
        if not v.get("next"):
            v.pop("next", None)
            continue
        expand = bool(relevance.get(k)) or (not args.brief and not task)
        v["next"] = _layer_next(v, "full" if expand else "step")
        if relevance.get(k):
            v["next_matches"] = relevance[k]

    # Relational delta sizing:
    # - Returning seat whose flag already matches delta_sha256 skips re-inlining the full delta
    #   unless --full-delta is explicitly passed.
    # - In --brief mode, brand-new ("unseen") or behind ("updated") seats receive a bounded
    #   springboard digest inline so they orient in one turn instead of opening a multi-KB delta.
    if delta_text is not None and not args.brief and (full_delta or delta_state != "unchanged"):
        delta_excerpt = delta_text
    else:
        delta_excerpt = None
    delta_digest = (
        _delta_digest(delta_text)
        if delta_text is not None and args.brief and delta_state in {"unseen", "updated"}
        else None
    )

    my_run = (mine or {}).get("run_id")
    under_you = sorted(k for k, v in flags.items() if my_run and v.get("parent_run") == my_run)
    camp_raw = _campaign_summary(root, repo_id, repo, vis, state, placement, seat, args.brief)
    camp, omitted_campaign = _filter_campaign(camp_raw, filter_coords)
    inbox_summary = _inbox_summary(root, repo_id, repo, vis, seat, args.brief)
    alloc_summary = _alloc_summary(root, args.brief)

    payload = {
        "schema_version": FLAG_SCHEMA,
        "status": "PASS",
        "action": "pickup",
        "seat": seat,
        "repo_id": repo_id,
        "visibility": vis,
        "placement": placement,
        "live_head": live,
        "live_branch": branch,
        "history": relation,
        "checkout_present": repo.is_dir(),
        "entry_points": _entry_points(repo),
        "project_delta_path": str(delta) if delta_text is not None else None,
        "delta_sha256": delta_sha,
        "delta_state": delta_state,
        "project_delta_excerpt": delta_excerpt,
        "delta_digest": delta_digest,
        "your_last_flag": mine,
        "commits_since_your_flag": commits,
        "commit_limit": commit_limit,
        "other_seat_flags": others,
        "omitted_seats": len(flags) - len(others),
        "role_warnings": warnings,
        "runs_under_you": under_you,
        "active_matrix_freezes": freezes,
        "omitted_freezes": omitted_freezes,
        "filter_coords": filter_coords,
        "task": task or None,
        "campaign": camp,
        "omitted_campaign": omitted_campaign,
        "inbox": inbox_summary,
        "send_command": _send_command(repo_id, seat),
        "alloc": alloc_summary,
    }
    payload["approx_tokens"] = len(json.dumps(payload, ensure_ascii=False)) // 4
    return _emit(payload, args.json, 0)


def _inspect_repo_status(
    pid: str,
    vis: str,
    repo: Path,
    placement: str,
    flags: dict[str, dict],
    has_delta: bool,
    *,
    no_git: bool = False,
) -> dict:
    live: str | None = None
    if not no_git:
        live, _ = git_head_info(repo)
    seats, cache = {}, {}
    for seat, flag in flags.items():
        head = flag.get("repo_head")
        if no_git:
            relation = "skipped"
        else:
            if head not in cache:
                cache[head] = history(repo, head, live, 1, live_verified=bool(live))[0]
            relation = cache[head]
        seats[seat] = {
            "repo_head": head,
            "updated_utc": flag.get("updated_utc"),
            "phase": flag.get("phase", "checkpoint"),
            "history": relation,
            "behind": relation in {"behind", "truncated"},
            "knows_up_to": flag.get("knows_up_to", ""),
            "mode": flag.get("mode"),
            "role": flag.get("role"),
            "depth": flag.get("depth"),
        }
    return {
        "repo_id": pid,
        "visibility": vis,
        "placement": placement,
        "live_head": live,
        "has_project_delta": has_delta,
        "seats": seats,
    }


def cmd_status(args: argparse.Namespace, root: Path) -> int:
    projects = load_projects_index(root)
    if not (root / "projects.json").is_file():
        raise InputRefusedError("Missing workspace projects.json. Set --root to the workspace directory.")
    repo_filter = getattr(args, "repo", None)
    active_only = bool(getattr(args, "active_only", False))
    no_git = bool(getattr(args, "no_git", False))
    candidates: list[tuple[str, str, Path, str, dict[str, dict], bool]] = []
    for pid, entry in sorted(projects.items()):
        if repo_filter and pid != repo_filter:
            continue
        vis = entry["visibility"]
        repo = Path(entry["path"])
        # Workspace roots can also be listed as local-only project containers.
        # Never try to write a flag inside such a root or hide unrelated seats.
        if vis not in ("private", "commercial") and root.is_relative_to(repo):
            continue
        state, placement = hzm_state_dir(root, pid, repo, vis)
        flags = load_seat_flags(state, pid)
        if active_only:
            flags = {s: f for s, f in flags.items() if f.get("phase") in {"active", "blocked"}}
        has_delta = (state / "PROJECT_DELTA.md").is_file()
        if not flags and (active_only or not has_delta):
            continue
        candidates.append((pid, vis, repo, placement, flags, has_delta))

    if no_git or len(candidates) <= 1:
        summary = [
            _inspect_repo_status(pid, vis, repo, placement, flags, has_delta, no_git=no_git)
            for pid, vis, repo, placement, flags, has_delta in candidates
        ]
    else:
        from concurrent.futures import ThreadPoolExecutor

        workers = min(8, len(candidates))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [
                pool.submit(
                    _inspect_repo_status, pid, vis, repo, placement, flags, has_delta, no_git=False
                )
                for pid, vis, repo, placement, flags, has_delta in candidates
            ]
            summary = [f.result() for f in futs]
    return _emit({"status": "PASS", "action": "status", "repos": summary}, args.json, 0)


def _run_tree(others: dict[str, dict]) -> list[tuple[int, str, dict]]:
    """Peers in display order, each run directly after the run that started it."""
    by_run = {v.get("run_id"): k for k, v in others.items() if v.get("run_id")}
    children: dict[str, list[str]] = {}
    roots = []
    for k, v in others.items():
        parent = by_run.get(v.get("parent_run"))
        if parent and parent != k:
            children.setdefault(parent, []).append(k)
        else:
            roots.append(k)
    out: list[tuple[int, str, dict]] = []
    seen: set[str] = set()

    def walk(k: str, depth: int) -> None:
        if k in seen:
            return
        seen.add(k)
        out.append((depth, k, others[k]))
        for c in children.get(k, []):
            walk(c, depth + 1)

    for k in roots:
        walk(k, 0)
    for k in others:  # cycles or anything unreached
        walk(k, 0)
    return out


def _print_next(nxt: dict | None, label: str, matches: list[str] | None = None) -> None:
    if not isinstance(nxt, dict) or not nxt.get("step"):
        return
    tag = f"  [matches task: {', '.join(matches)}]" if matches else ""
    more = "  (+ depth/breadth: add --task to expand)" if nxt.get("more") else ""
    print(f"{label}: {nxt['step']}{tag}{more}")
    pad = " " * (len(label) - len(label.lstrip()) + 2)
    if nxt.get("depth"):
        print(f"{pad}depth: " + " -> ".join(nxt["depth"]))
    if nxt.get("breadth"):
        print(f"{pad}breadth: " + ", ".join(nxt["breadth"]))


def _emit(payload: dict, as_json: bool, code: int) -> int:
    if as_json:
        print(hzm_paths.dumps_redacted(payload))
        return code
    if payload.get("status") == "FAIL":
        print(f"[FAIL] {payload.get('error')}", file=sys.stderr)
        return code
    action = payload.get("action")
    if action == "planted":
        f = payload["flag"]
        tag = f" · {role_tag(f)}" if role_tag(f) else ""
        print(
            f"[PLANTED] {f['seat']} @ {f['repo_id']} ({f.get('repo_head') or 'no-git'}) "
            f"-> {payload['path']} " + (f"{f['phase']} {f['run_id']}{tag}" if "run_id" in f else tag.lstrip(" ·"))
        )
        for w in payload.get("warnings") or []:
            print(f"[ROLE CHECK] {w}")
        for aw in payload.get("alloc_warnings") or []:
            print(f"[ALLOC WARN] {aw}")
        return code
    if action == "packet_unchanged":
        print(f"Boot packet unchanged for {payload['seat']} @ {payload['repo_id']} "
              f"({payload['packet_sha256']})")
        return code
    if action == "pickup_packet":
        head = payload.get("repo_head") or "-"
        branch = payload.get("branch") or "-"
        print(
            f"=== BOOT PACKET: seat={payload['seat']} | repo={payload['repo_id']} "
            f"| {branch}@{head} ({payload['placement']}) ==="
        )
        dstate = payload.get("delta_state") or "missing"
        dsha = f" @ {payload['delta_sha256']}" if payload.get("delta_sha256") else ""
        alloc_s = payload.get("alloc_summary") or "unavailable"
        scope_s = (
            f" | Scope: {','.join(payload['filter_coords'])}"
            if payload.get("filter_coords")
            else ""
        )
        print(
            f"History: {payload['history']} | Delta: {dstate}{dsha} | Alloc: {alloc_s}{scope_s}"
        )
        commits = payload.get("commits_since_last_flag") or []
        peers = payload.get("active_peers") or []
        freezes = payload.get("overlapping_freezes") or []
        unread = payload.get("unread_messages") or []
        global_unread = payload.get("global_unread") or []
        my_items = payload.get("my_items") or []
        reviews = payload.get("eligible_reviews") or []
        extra_counts = ""
        if global_unread:
            extra_counts += f" global_unread={len(global_unread)}"
        if my_items:
            extra_counts += f" my_items={len(my_items)}"
        print(
            f"Counts: commits={len(commits)} peers={len(peers)} freezes={len(freezes)} "
            f"unread={len(unread)} reviews={len(reviews)}{extra_counts}"
        )
        if saved := payload.get("saved_next"):
            more = " (full pickup for details)" if saved.get("more") else ""
            print(f"Saved next step: {saved['step']}{more}")
        for note in payload.get("related_handoffs", []):
            ref = note.get("repo_head") or note["updated_utc"] or "unknown revision"
            print(f"Related handoff from {note['seat']} @ {ref} "
                  f"[{', '.join(note['matches'])}]: {note['step']}")
        my_run = payload.get("my_run")
        if my_run:
            tag = f" · {role_tag(my_run)}" if role_tag(my_run) else ""
            opens = _format_open_threads_bracket(
                my_run.get("open_threads"), int(my_run.get("open_threads_omitted") or 0)
            )
            print(
                f"Your open run {my_run.get('run_id') or '-'} [{my_run.get('phase')}{tag}]: "
                f"{my_run.get('task') or '-'}{opens}"
            )
        if commits:
            trunc = (
                " (truncated; pass --commit-limit N for more)"
                if payload["history"] == "truncated"
                else ""
            )
            print(f"Commits since last flag ({len(commits)}){trunc}:")
            for c in commits:
                print(f"  + {c}")
        if peers:
            print(f"Active peers ({len(peers)}):")
            for peer in peers:
                tag = f" · {role_tag(peer)}" if role_tag(peer) else ""
                coords = (
                    f" [coords: {', '.join(peer['touched_coords'])}]"
                    if peer.get("touched_coords")
                    else ""
                )
                opens = _format_open_threads_bracket(
                    peer.get("open_threads"), int(peer.get("open_threads_omitted") or 0)
                )
                print(
                    f"  - {peer['seat']} [{peer.get('phase')}{tag}]"
                    f" ({peer.get('repo_head') or '-'}): {peer.get('task') or '-'}{coords}{opens}"
                )
        if payload.get("concurrent_active_seats"):
            conc = ", ".join(str(s) for s in payload["concurrent_active_seats"])
            print(f"[CONCURRENT ACTIVE] Multiple seats active on {payload['repo_id']}: {conc} (check freezes/scopes before editing)")
        for w in payload.get("role_warnings") or []:
            print(f"[ROLE CHECK] {w}")
        if freezes:
            print(f"Overlapping freezes ({len(freezes)}):")
            for fr in freezes:
                print(f"  * {fr['seat']}: {', '.join(fr['scopes'])} (until {fr['expires_utc']})")
        for prefix, label in (("", "Project"), ("global_", "Global")):
            tags = payload.get(prefix + "unread_overflow", {}).get("tags", {})
            for tag, info in tags.items():
                print(f"  * {label} outside window: {tag} x{info['count']} "
                      f"(latest {info['latest_id']})")
        if unread:
            more = f" (+{payload['unread_omitted']} more)" if payload.get("unread_omitted") else ""
            print(f"Unread messages ({len(unread)}){more}:")
            for msg in unread:
                kind_prio = (
                    f"{msg['kind']}/{msg['priority']}" if msg.get("kind") else msg["priority"]
                )
                print(
                    f"  * {msg['id']} [{msg['channel']} · {kind_prio}] "
                    f"{'[HUMAN CLEARANCE] ' if msg.get('requires_human_clearance') else ''}"
                    f"{msg['from']}: {msg['subject']}"
                )
        if global_unread:
            more = (
                f" (+{payload['global_unread_omitted']} more)"
                if payload.get("global_unread_omitted")
                else ""
            )
            print(f"Global unread ({len(global_unread)}){more}:")
            for msg in global_unread:
                kind_prio = (
                    f"{msg['kind']}/{msg['priority']}" if msg.get("kind") else msg["priority"]
                )
                print(
                    f"  * {msg['id']} [{msg['channel']} · {kind_prio}] "
                    f"{'[HUMAN CLEARANCE] ' if msg.get('requires_human_clearance') else ''}"
                    f"{msg['from']}: {msg['subject']}"
                )
        if my_items:
            more = (
                f" (+{payload['my_items_omitted']} more)" if payload.get("my_items_omitted") else ""
            )
            print(f"Your campaign items ({len(my_items)}){more}:")
            for item in my_items:
                tail = (
                    f" — blocked: {item['blocked_on']}"
                    if item.get("blocked_on")
                    else f" — {item['next_step']}"
                    if item.get("next_step")
                    else ""
                )
                print(
                    f"  * {item['id']} [{item['status']} · {' '.join(item['scopes'])}]: "
                    f"{item['title']}{tail}"
                    + (f" (after {', '.join(item['waiting_on'])})" if item.get("waiting_on") else "")
                )
        if reviews:
            more = (
                f" (+{payload['eligible_reviews_omitted']} more)"
                if payload.get("eligible_reviews_omitted")
                else ""
            )
            print(f"Eligible reviews ({len(reviews)}){more}:")
            for rev in reviews:
                owner = f" (owner: {rev['owner']})" if rev.get("owner") else ""
                nxt = f" — {rev['next_step']}" if rev.get("next_step") else ""
                print(f"  * {rev['id']} [{' '.join(rev['scopes'])}]{owner}: {rev['title']}{nxt}")
        if payload.get("routing_hint"):
            rh = payload["routing_hint"]
            low = ", ".join(rh.get("low_seats") or [])
            print(f"[ROUTING] {rh.get('mode', 'PRO_CONSERVE')} ({low}): {rh.get('tip', '')}")
        if payload.get("recall_pointers"):
            print(f"Recall pointers ({len(payload['recall_pointers'])}):")
            for ptr in payload["recall_pointers"]:
                sc = f" (score={ptr['score']})" if ptr.get("score") is not None else ""
                print(f"  * {ptr['path']}:{ptr['lines']}{sc}")
        if payload.get("delta_digest"):
            print("--- PROJECT_DELTA digest ---")
            print(payload["delta_digest"])
        for src, err in sorted((payload.get("errors") or {}).items()):
            print(f"[SUBTOOL WARN] {src}: {err}")
        print(f"Packet SHA-256: {payload['packet_sha256']}")
        return code
    if action == "pickup":
        print(
            f"=== PICKUP: seat={payload['seat']} | repo={payload['repo_id']} "
            f"| live={payload.get('live_branch') or '-'}@{payload.get('live_head') or '-'} "
            f"({payload['placement']}) ==="
        )
        print(
            f"History: {payload['history']}. Entry points: {', '.join(payload['entry_points']) or 'none'}"
        )
        if not payload["checkout_present"]:
            print("Missing local checkout. Check projects.json and the workspace root.")
        mine = payload.get("your_last_flag")
        if mine:
            if mine.get("run_id"):
                tag = f" · {role_tag(mine)}" if role_tag(mine) else ""
                print(
                    f"Run {mine['run_id']} [{mine.get('phase')}{tag}]: {mine.get('task') or mine.get('last_action')}"
                )
            if mine.get("open_threads"):
                print("Open: " + ", ".join(mine["open_threads"]))
            _print_next(mine.get("next"), "Next")
            print(
                f"Your last flag ({mine.get('updated_utc')} @ {mine.get('repo_head')}): {mine.get('knows_up_to')}"
            )
        else:
            print("Your last flag: (none yet)")
        commits = payload.get("commits_since_your_flag") or []
        if commits:
            trunc = " (truncated; pass --commit-limit N for more)" if payload["history"] == "truncated" else ""
            print(f"Commits since your last flag ({len(commits)}){trunc}:")
            for c in commits:
                print(f"  + {c}")
        elif payload["history"] == "current":
            print("Commits since your last flag: 0 (you are at HEAD)")
        others = payload.get("other_seat_flags") or {}
        if others:
            print("Other seats:")
            for depth, s, f in _run_tree(others):
                pad = "  " + "    " * depth + ("↳ " if depth else "- ")
                more = "    " * depth
                tag = f" · {role_tag(f)}" if role_tag(f) else ""
                parent = f.get("parent_run")
                via = f" (called by run {parent})" if parent and depth == 0 else ""
                print(
                    f"{pad}{s} [{f.get('phase', 'checkpoint')}{tag}] ({f.get('updated_utc')} @ {f.get('repo_head')}){via}: {f.get('last_action') or f.get('knows_up_to')}"
                )
                if f.get("open_threads"):
                    print(f"{more}      open: {'; '.join(f['open_threads'])}")
                _print_next(f.get("next"), f"{more}      next", f.get("next_matches"))
                if f.get("left_untouched"):
                    print(f"{more}      untouched: {', '.join(f['left_untouched'])}")
        if payload.get("runs_under_you"):
            print(f"Runs you started: {', '.join(payload['runs_under_you'])}")
        for w in payload.get("role_warnings") or []:
            print(f"[ROLE CHECK] {w}")
        omissions = []
        if payload.get("omitted_seats"):
            omissions.append(f"{payload['omitted_seats']} seat(s)")
        if payload.get("omitted_freezes"):
            omissions.append(f"{payload['omitted_freezes']} non-overlapping freeze(s)")
        if payload.get("omitted_campaign"):
            omissions.append(f"{payload['omitted_campaign']} non-overlapping campaign item(s)")
        if omissions:
            scope_note = f" for {','.join(payload['filter_coords'])}" if payload.get("filter_coords") else ""
            print(f"Omitted{scope_note}: {', '.join(omissions)}. Use full pickup to read all.")
        freezes = payload.get("active_matrix_freezes") or []
        if freezes:
            print(f"Active matrix freezes ({len(freezes)}):")
            for fr in freezes:
                print(f"  * {fr['seat']}: {', '.join(fr['scopes'])} (until {fr['expires_utc']})")
        camp = payload.get("campaign")
        if camp and camp.get("error"):
            print(f"Campaign plan unreadable: {camp['error']}")
        elif camp:
            print(f"Campaign: {camp['headline']}")
            for label, key in (
                ("yours", "yours"),
                ("review wanted (you may read)", "review_wanted"),
                ("up for grabs", "up_for_grabs"),
                ("blocked", "blocked"),
                ("stale claims", "stale"),
            ):
                if camp.get(key):
                    print(f"  {label}:")
                    for row in camp[key]:
                        print(f"    {row['line']}")
                    if key == "up_for_grabs" and camp.get("up_for_grabs_more"):
                        print(f"    … {camp['up_for_grabs_more']} more")
            print(f"  Grid and claims: {camp['command']}" + (f" · board {camp['board']}" if camp.get("board") else ""))
        inbox = payload.get("inbox")
        if inbox and inbox.get("error"):
            print(f"Seat inbox unreadable: {inbox['error']}")
        elif inbox and inbox.get("unread_total"):
            print(f"Unread seat messages ({inbox['unread_total']}):")
            for item in inbox.get("items") or []:
                print(
                    f"  * {item['id']} [{item['channel']} · {item['kind']}/{item['priority']}] "
                    f"{item['from_seat']}: {item['subject']}"
                )
            if inbox.get("omitted"):
                print(f"  … {inbox['omitted']} more")
            if inbox.get("command"):
                print(f"  Read inbox: {inbox['command']}")
        if payload.get("send_command"):
            print(f"Send a seat message: {payload['send_command']}")
        alloc = payload.get("alloc")
        if alloc and alloc.get("error"):
            print(f"Alloc monitor unreadable: {alloc['error']}")
        elif alloc and alloc.get("summary_line"):
            tag = " [ALERT]" if alloc.get("alerts") else ""
            print(f"Alloc{tag}: {alloc['summary_line']}")
            if alloc.get("live_alloc_path") and (alloc.get("alerts") or not payload.get("brief")):
                print(f"  Live alloc file: {alloc['live_alloc_path']}")
        if payload.get("project_delta_path"):
            dstate = payload.get("delta_state") or "unknown"
            dsha = payload.get("delta_sha256") or "-"
            print(f"Shared springboard: {payload['project_delta_path']} ({dstate} @ {dsha})")
            if payload.get("delta_digest"):
                print("--- PROJECT_DELTA digest ---")
                print(payload["delta_digest"])
                return code
            if payload["project_delta_excerpt"] is None:
                return code
            print("--- PROJECT_DELTA.md ---")
            print((payload.get("project_delta_excerpt") or "").strip())
        else:
            print("Shared springboard: (none yet — create PROJECT_DELTA.md)")
        return code
    if action == "status":
        repos = payload.get("repos", [])
        print(f"Planted seat flags across {len(repos)} repo(s):")
        for r in repos:
            delta_tag = "PROJECT_DELTA" if r["has_project_delta"] else "no-delta"
            print(
                f"- {r['repo_id']} ({r['visibility']}/{r['placement']}, HEAD={r.get('live_head') or '-'}, {delta_tag})"
            )
            for s, info in r["seats"].items():
                tag = role_tag(info)
                drift = f" [{info['phase']}{' · ' + tag if tag else ''} / {info['history']}]"
                print(
                    f"    {s:8s} @ {info.get('repo_head') or '-':8s}{drift} | {info.get('knows_up_to')}"
                )
        return code
    return code


def build_parser() -> argparse.ArgumentParser:
    p = SafeArgumentParser(description="Harmonizer seat checkpoints and project pickup.")
    p.add_argument("--root", help="Workspace root containing projects.json")
    p.add_argument("--json", action="store_true")
    common = SafeArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    common.add_argument("--root", default=argparse.SUPPRESS)
    target = SafeArgumentParser(add_help=False, parents=[common])
    target.add_argument(
        "--seat", default=os.environ.get("HZM_SEAT"), required=not os.environ.get("HZM_SEAT")
    )
    target.add_argument("--repo", required=True, help="Project ID from projects.json or repository path")
    sub = p.add_subparsers(dest="cmd", required=True)
    for cmd, help_text in (
        ("plant", "Write a standalone checkpoint"),
        ("start", "Announce work and return a run ID"),
        ("stop", "Close the matching active run"),
    ):
        pp = sub.add_parser(cmd, parents=[target], help=help_text)
        if cmd == "start":
            pp.add_argument("--task", dest="knows", required=True)
        else:
            pp.add_argument("--knows", required=True, help="One-line result or checkpoint")
            pp.add_argument("--last-action", help="Last action taken")
            pp.add_argument("--checks", nargs="*", help="Verified checks on this revision")
        if cmd == "stop":
            pp.add_argument("--run-id", required=True)
            pp.add_argument("--blocked", action="store_true")
        else:
            pp.add_argument(
                "--exclusive",
                action="store_true",
                help="Refuse when the seat already has an active run, instead of using seat-2, seat-3, ...",
            )
        pp.set_defaults(last_action=None, checks=None)
        pp.add_argument("--coords", nargs="*", help="Affected Matrix coordinates")
        pp.add_argument("--open", nargs="*", help="Remaining work. Pass without values to clear.")
        pp.add_argument("--untouched", nargs="*", help="Out-of-scope paths")
        pp.add_argument("--next", help='One fact and the next step it changes. Pass "" to clear.')
        pp.add_argument("--next-depth", nargs="*", help="Ordered drill-down for that step: open, run, done-when")
        pp.add_argument("--next-breadth", nargs="*", help="What the step touches: coords, paths, seats, repos")
        pp.add_argument(
            "--mode",
            help="Operating mode: gsd (fast_solo), do-it-right (audit_prep) or beast (campaign_multi_agent). "
            "Default HZM_MODE; stop keeps the run's",
        )
        pp.add_argument(
            "--role",
            help=f"Role in this run: {', '.join(ROLES)}. Default HZM_ROLE; stop keeps the run's",
        )
        pp.add_argument(
            "--depth",
            help="Declared incursion depth 0..4 (or D0..D4). Default HZM_DEPTH; stop keeps the run's",
        )
        pp.add_argument(
            "--parent-run",
            help="Run that started this one (an orchestrator's run ID). Default HZM_PARENT_RUN_ID",
        )
        pp.add_argument("--head", help="Explicit commit hash")
        pp.add_argument("--branch", help="Explicit branch name")
        pp.add_argument("--as-of", help="Explicit UTC timestamp")
        pp.add_argument(
            "--alloc-pct",
            type=float,
            help="Self-report observed remaining allocation %% (0-100) into alloc_watch + LIVE_ALLOC.md",
        )
        pp.add_argument("--alloc-reset-hours", type=float, help="Optional reset countdown in hours with --alloc-pct")
        pp.add_argument("--alloc-note", default="", help="Optional burn/budget note stored with --alloc-pct")
        pp.add_argument(
            "--alloc-track",
            action="store_true",
            help="Explicitly engage alloc_watch reserve/settle tracking on a non-beast/non-do-it-right run",
        )
        pp.add_argument(
            "--no-alloc-track",
            action="store_true",
            help="Skip automatic alloc_watch reserve/settle update for this flag write",
        )
    pk = sub.add_parser("pickup", parents=[target], help="Inspect handoff without writing")
    pk.add_argument(
        "--brief",
        action="store_true",
        help="Compact pickup: bounded delta digest if unseen/updated, 5-commit cap, active/blocked peers only",
    )
    pk.add_argument(
        "--coord",
        nargs="+",
        help="Scope pickup to matching Matrix coordinates (always keeps SINGLETON:* freezes)",
    )
    pk.add_argument(
        "--task",
        help="Current task. Expands peers' forward nodes that share its terms, paths or coordinates",
    )
    pk.add_argument(
        "--commit-limit",
        type=int,
        help="Max commits to show since last flag (default: 5 with --brief, 20 otherwise)",
    )
    pk.add_argument(
        "--packet",
        action="store_true",
        help=(
            "Coarsest-exact single-call boot packet: repo head/branch, capped commits, "
            "active/blocked peers, active freezes, compact unread messages, eligible cross-family "
            "reviews, read-only alloc status, and deterministic packet_sha256"
        ),
    )
    pk.add_argument(
        "--with-recall",
        action="store_true",
        help="With --packet, attach top-3 file:line pointers from local Goldwave daemon (:8788)",
    )
    pk.add_argument(
        "--if-changed",
        metavar="SHA256",
        help="With --packet, return a short receipt if the previously retained packet still matches",
    )
    pk.add_argument(
        "--full-delta",
        action="store_true",
        help="Reprint full PROJECT_DELTA.md even when unchanged since your last flag",
    )
    st = sub.add_parser("status", parents=[common], help="List checkpoints and Git history status")
    st.add_argument("--repo", help="Filter status to one registered project ID")
    st.add_argument(
        "--active-only",
        action="store_true",
        help="Show only repos and seats with active or blocked runs",
    )
    st.add_argument(
        "--no-git",
        action="store_true",
        help="Skip Git subprocesses for instant (<30 ms) flag-only status radar",
    )
    return p


def _use_utf8_output() -> None:
    """Print UTF-8 so a delta or flag containing a symbol such as "≠" cannot
    crash pickup on a console or pipe with a narrower default (Windows cp1252)."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError):
            pass


def main(argv: list[str] | None = None) -> int:
    _use_utf8_output()
    with hzm_paths.redacting_output():  # every stdout/stderr write of the CLI is redacted (one choke point)
        return _main(argv)


def _main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    handlers = {"pickup": cmd_pickup, "status": cmd_status}
    try:
        return handlers.get(args.cmd, cmd_plant)(args, discover_root(args.root))
    except (OSError, ValueError, TypeError, KeyError) as exc:
        return _emit({"status": "FAIL", "error": hzm_paths.cli_error_text(exc)}, args.json, 1)


if __name__ == "__main__":
    raise SystemExit(main())
