"""Command-line entrypoint. The check path is read-only and never runs manifest commands."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from . import __version__
from ._disk_io import CheckResult, Unsafe, checked_path, document
from .disk_check import check_sensitive, inspect_workspace_on_disk
from .validator import (
    SCHEMA_VERSION_TO_FILE,
    VISIBILITY_RANK,
    check_identity_profile_consistency,
    detect_schema_name,
    norm_rel,
    path_overlaps,
    validate_document,
)

WORKSPACE = "workspace-manifest.v1.schema.json"
IDENTITY = "human-identity-boundary.v1.schema.json"
LOCK = "zone-mission-lock.v1.schema.json"
PROFILES = {
    "knowledge-graph.v2.schema.json": "knowledge_graph",
    "cognition-profile.v1.schema.json": "cognition_profile",
}


def _companions(
    res: CheckResult,
    primary: dict,
    schema: str,
    root: Path,
    skip_disk: bool,
    manifest: Path,
    identity_path: Path | None,
    seat_ids: list[str],
    profiles: list[Path],
    locks: list[Path],
    now: datetime | None,
) -> None:
    ws = primary if schema == WORKSPACE else {}
    if schema == IDENTITY:
        if identity_path is not None:
            raise Unsafe("Ambiguous identity documents")
        identity_path = manifest
    if schema in PROFILES:
        profiles = [manifest, *profiles]
    if schema == LOCK:
        locks = [manifest, *locks]
    if len(profiles) > 2 or len(locks) > 128:
        raise Unsafe("Too many companion files")
    ident = None
    if identity_path:
        before = res.counts()
        ident = primary if schema == IDENTITY else document(identity_path)
        vr = validate_document(ident, IDENTITY, now_utc=now)
        res.absorb(vr, "HZM.IDENTITY ")
        if not vr.ok:
            raise Unsafe("Invalid identity")
        if ws and ident["human_did"] != ws.get("owner_did"):
            res.errors.append("HZM.IDENTITY workspace owner mismatch")
        if not skip_disk and (ws or profiles):
            check_sensitive(identity_path, root, ws, "local-only")
        res.mark("HZM.IDENTITY", before)

    if seat_ids:
        before = res.counts()
        # Look up identifiers only in a validated declaration. Never infer seats
        # from mission roles, host names or previously generated handoff records.
        if ident is None:
            res.unknown.append("HZM.SEATS missing identity declaration")
        elif res.coverage["HZM.IDENTITY"] != "PASS":
            res.errors.append("HZM.SEATS identity evidence did not pass")
        elif not set(seat_ids).issubset({s["id"] for s in ident["seats"]}):
            res.errors.append("HZM.SEATS unregistered seat")
        res.mark("HZM.SEATS", before)

    supplied = set()
    for i, path in enumerate(profiles):
        before = res.counts()
        profile = primary if schema in PROFILES and not i else document(path)
        kind = detect_schema_name(profile)
        if kind not in PROFILES or kind in supplied:
            raise Unsafe("Expected a unique profile of each kind")
        supplied.add(kind)
        vr = validate_document(profile, kind, now_utc=now)
        res.absorb(vr, "HZM.PROFILE ")
        if not vr.ok:
            raise Unsafe("Invalid profile")
        visibility = profile["visibility"]
        if ident:
            res.absorb(check_identity_profile_consistency(ident, profile), "HZM.PROFILE ")
            boundary = ident["profile_boundaries"][PROFILES[kind]]
            if VISIBILITY_RANK[boundary["visibility"]] < VISIBILITY_RANK[visibility]:
                visibility = boundary["visibility"]
            expected = boundary["path"]
            if not expected:
                res.errors.append("HZM.PROFILE missing identity path binding")
            elif not skip_disk and checked_path(root / expected, root) != checked_path(path, root):
                res.errors.append("HZM.PROFILE supplied path differs from identity boundary")
        elif ws or schema not in PROFILES:
            res.unknown.append("HZM.PROFILE missing companion identity")
        if not skip_disk and (ws or ident):
            check_sensitive(path, root, ws, visibility)
        res.mark("HZM.PROFILE." + PROFILES[kind], before)

    owned: list[str] = []
    missions: set[str] = set()
    for i, path in enumerate(locks):
        before = res.counts()
        lock = primary if schema == LOCK and not i else document(path)
        vr = validate_document(lock, LOCK, now_utc=now)
        res.absorb(vr, "HZM.LOCK ")
        if not vr.ok:
            raise Unsafe("Invalid mission lock")
        mission = lock["mission_id"].casefold()
        claims = [norm_rel(p) for p in [*lock["owned_files"], *lock.get("shared_singletons", [])]]
        has_intra_overlap = any(
            path_overlaps(a, b) for idx, a in enumerate(claims) for b in claims[idx + 1 :]
        )
        has_cross_overlap = any(path_overlaps(prev, cur) for prev in owned for cur in claims)
        if mission in missions or has_intra_overlap or has_cross_overlap:
            res.errors.append("HZM.LOCK conflicting mission ID or path ownership")
        missions.add(mission)
        owned.extend(claims)
        res.mark(f"HZM.LOCK[{i}]", before)


def run_check(
    manifest_path: Path,
    *,
    schema_name: str | None = None,
    workspace_root: Path | None = None,
    skip_disk: bool = False,
    identity_path: Path | None = None,
    seat_ids: list[str] | None = None,
    zone_lock_paths: list[Path] | None = None,
    profile_paths: list[Path] | None = None,
    now_utc: datetime | None = None,
    trust_path: Path | None = None,
    home_root: Path | None = None,
) -> CheckResult:
    """Check only the requested evidence. UNKNOWN never satisfies .ok."""
    res = CheckResult(scope="static" if skip_disk else "document")
    res.coverage = {
        key: "NOT_CHECKED"
        for key in (
            "HZM.DOCUMENT",
            "HZM.DISK",
            "HZM.TRUST",
            "HZM.IDENTITY",
            "HZM.SEATS",
            "HZM.PROFILE.knowledge_graph",
            "HZM.PROFILE.cognition_profile",
            "HZM.LOCKS",
            "HZM.REMOTE",
            "HZM.CLEARANCE",
        )
    }
    try:
        primary = document(manifest_path)
        schema = schema_name or detect_schema_name(primary)
        if schema not in SCHEMA_VERSION_TO_FILE.values():
            raise Unsafe("Unrecognized document schema")
        if schema == WORKSPACE and not skip_disk:
            res.scope = "workspace"
        initial = validate_document(primary, schema, now_utc=now_utc)
        res.absorb(initial, "HZM.DOCUMENT ")
        res.coverage["HZM.DOCUMENT"] = "PASS" if initial.ok else "FAIL"
        if not initial.ok:
            return res
        root = workspace_root if workspace_root is not None else manifest_path.parent
        if not skip_disk:
            root = checked_path(root)
        if home_root is not None and (skip_disk or schema != WORKSPACE):
            raise Unsafe("HOME authorization requires disk-checked workspace")
        trust = None
        if trust_path:
            if skip_disk or schema != WORKSPACE or checked_path(trust_path).is_relative_to(root):
                raise Unsafe("Detached policy must be outside a disk-checked workspace")
            trust = document(trust_path)
        if schema == WORKSPACE and not skip_disk:
            res.absorb(
                inspect_workspace_on_disk(
                    primary, root, now_utc=now_utc, trust=trust, home_root=home_root
                )
            )
        _companions(
            res,
            primary,
            schema,
            root,
            skip_disk,
            manifest_path,
            identity_path,
            seat_ids or [],
            profile_paths or [],
            zone_lock_paths or [],
            now_utc,
        )
        if zone_lock_paths or schema == LOCK:
            res.coverage["HZM.LOCKS"] = (
                "FAIL"
                if "FAIL" in [v for k, v in res.coverage.items() if k.startswith("HZM.LOCK[")]
                else "PASS"
            )
    except Unsafe as exc:
        res.errors.append(f"HZM.INPUT {exc}")
    except Exception:  # noqa: BLE001
        # Includes parser, OS, and decoding errors. Raw exceptions often include secrets.
        res.errors.append("HZM.INPUT invalid, inaccessible or unsupported evidence")
    return res


# Cockpit verb dispatch table: verb -> (tool_script, prefix_args_or_None, help_text).
# When prefix_args is None, the full raw argv (including verb) is passed through (cross_invoke.py).
# Otherwise, prefix_args + raw[1:] is forwarded to cockpit/tools/<tool_script> in an isolated subprocess.
COCKPIT_VERBS: dict[str, tuple[str, tuple[str, ...] | None, str]] = {
    "boot": ("seat_flag.py", ("pickup", "--packet"), "Single-call coarsest-exact seat boot packet."),
    "flag": ("seat_flag.py", (), "Plant, start, stop, pickup, or inspect seat checkpoints."),
    "bus": ("seat_bus.py", (), "Send, read, or acknowledge seat-to-seat bus messages."),
    "commit": ("seat_commit.py", (), "Commit named files with Built-by / Audited-by trailers."),
    "campaign": ("campaign.py", (), "Inspect or update campaign work items and reviews."),
    "freeze": ("matrix_freeze.py", (), "Acquire, inspect, or thaw local file/coordinate freezes."),
    "alloc": ("alloc_watch.py", (), "Check or calibrate vendor allocation and LIVE_ALLOC.md."),
    "hud": ("cockpit_hud.py", (), "Launch or query the local loopback RGB cockpit HUD."),
    "swarm": ("free_swarm.py", (), "Probe or fan out work across armed free-tier models."),
    "publish": ("publish_gate.py", (), "Probe auth vault, stage, or human-approve publications."),
    "where": ("where.py", (), "List projects or search the sharded workspace file index."),
    "inbox": ("campaign_inbox.py", (), "Inspect or dispatch the human campaign drop-box."),
    "sync": ("sync_tools.py", (), "Check or sync cockpit tools with a workspace tools/ folder."),
    "bundle": ("handoff_bundle.py", (), "Pack or verify SHA-256 audit bundles for cloud seats."),
    "lean-verify": ("lean_verify.py", (), "Fail-closed Lean 4 proof and axiom verification."),
    "init": ("cockpit_init.py", (), "Bootstrap a boundary-safe local cockpit workspace."),
    "bind-workspace": (
        "cross_invoke.py",
        None,
        "Remember a trusted cockpit for calls from any directory.",
    ),
    "call": ("cross_invoke.py", None, "Call a peer in the selected project and return its reply."),
    "runs": ("cross_invoke.py", None, "List recent peer calls with live state, elapsed time and timeout."),
    "guide": ("project_guide.py", (), "Sync or read a project's selected description and usage files."),
}


class SafeParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        self.exit(2, "hzm: invalid arguments. Use hzm --help or hzm check --help.\n")


def build_parser() -> argparse.ArgumentParser:
    parser = SafeParser(
        prog="hzm",
        description="Harmonizer Protocol CLI: read-only conformance check and unified cockpit verbs.",
    )
    parser.add_argument("--version", action="version", version=f"hzm {__version__}")
    sub = parser.add_subparsers(dest="command")
    for verb, (_script, _prefix, help_text) in COCKPIT_VERBS.items():
        sub.add_parser(verb, help=help_text)

    chk = sub.add_parser(
        "check",
        help="Check declarations and selected disk evidence without running manifest commands.",
    )
    chk.add_argument(
        "manifest",
        nargs="?",
        default="harmonizer.workspace.json",
        help="Path to Harmonizer JSON document (default: harmonizer.workspace.json).",
    )
    chk.add_argument(
        "--schema",
        choices=sorted(SCHEMA_VERSION_TO_FILE.values()),
        default=None,
        help="Explicit schema filename (auto-detected from schema_version by default).",
    )
    chk.add_argument(
        "--workspace-root",
        type=Path,
        default=None,
        help="Workspace root directory for disk ground-truth checks (default: manifest parent directory).",
    )
    chk.add_argument(
        "--skip-disk",
        action="store_true",
        help="Read supplied documents only. Skip workspace traversal, trust and on-disk evidence.",
    )
    chk.add_argument(
        "--identity",
        type=Path,
        default=None,
        help="Optional human-identity-boundary.v1 JSON file to validate alongside the manifest.",
    )
    chk.add_argument(
        "--seat",
        action="append",
        metavar="ID",
        help="Check registration in the supplied identity (repeatable). Grants no access.",
    )
    chk.add_argument(
        "--zone-lock",
        type=Path,
        action="append",
        default=[],
        help="Optional zone-mission-lock.v1 JSON file to validate (repeatable).",
    )
    chk.add_argument(
        "--profile",
        type=Path,
        action="append",
        default=[],
        help="Optional knowledge-graph.v2 or cognition-profile.v1 JSON file to validate (repeatable).",
    )
    chk.add_argument(
        "--trust",
        type=Path,
        help="Independent local signer and exact package pins outside workspace.",
    )
    chk.add_argument(
        "--home-root", type=Path, help="Explicit absolute root for allow-listed HOME targets only."
    )
    chk.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON output.",
    )
    return parser


def _resolve_cockpit_engine(script: str) -> Path | None:
    """Resolve an installed or editable cockpit tool without trusting the caller's cwd."""
    package = Path(__file__).resolve().parent
    engine = package / "cockpit" / "tools" / script
    if not engine.is_file() and package.parent.name == "src":
        engine = package.parent.parent / "cockpit" / "tools" / script
    return engine if engine.is_file() else None


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw and raw[0] in COCKPIT_VERBS:
        # Use the installed tools; never load Python from the caller's working directory.
        script, prefix, _help = COCKPIT_VERBS[raw[0]]
        engine = _resolve_cockpit_engine(script)
        if engine is None:
            print(
                f"The installed HZM package is missing the cockpit engine ({script}).",
                file=sys.stderr,
            )
            return 1
        args = raw if prefix is None else [*prefix, *raw[1:]]
        return subprocess.call([sys.executable, "-E", "-s", "-B", str(engine), *args])
    parser = build_parser()
    args = parser.parse_args(raw)
    if args.command != "check":
        parser.print_help()
        return 2
    result = run_check(
        Path(args.manifest),
        schema_name=args.schema,
        workspace_root=args.workspace_root,
        skip_disk=args.skip_disk,
        identity_path=args.identity,
        seat_ids=args.seat,
        trust_path=args.trust,
        home_root=args.home_root,
        zone_lock_paths=args.zone_lock,
        profile_paths=args.profile,
    )
    payload: dict[str, Any] = {
        "status": result.status,
        "scope": result.scope,
        "release_authorized": False,
        "coverage": result.coverage,
        "error_count": len(result.errors),
        "warning_count": len(result.warnings),
        "unknown_count": len(result.unknown),
        "errors": result.errors,
        "warnings": result.warnings,
        "unknown": result.unknown,
    }
    if args.as_json:
        print(json.dumps(payload, indent=2))
    else:
        print(f"hzm check [{result.scope}] {result.status} (no release authority)")
        for key in ("errors", "unknown", "warnings"):
            for message in payload[key]:
                print(f"  [{key.upper()}] {message}")
    return {"PASS": 0, "FAIL": 1, "UNKNOWN": 3}[result.status]


if __name__ == "__main__":
    sys.exit(main())
