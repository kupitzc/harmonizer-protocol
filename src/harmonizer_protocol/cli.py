"""Command-line entrypoint for Harmonizer Protocol (`hzm check` — strictly read-only)."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from harmonizer_protocol import __version__
from harmonizer_protocol.disk_check import inspect_workspace_on_disk
from harmonizer_protocol.validator import (
    SCHEMA_VERSION_TO_FILE,
    ValidationResult,
    check_identity_profile_consistency,
    detect_schema_name,
    load_json_file,
    validate_document,
)


def _load_doc_safe(path: Path, label: str, res: ValidationResult) -> dict[str, Any] | None:
    if not path.is_file():
        res.errors.append(f"{label} file not found")
        return None
    try:
        doc = load_json_file(path)
    except (OSError, ValueError) as exc:
        res.errors.append(f"{label} parse error: {exc}")
        return None
    if not isinstance(doc, dict):
        res.errors.append(f"{label} root JSON value must be an object")
        return None
    return doc


def run_check(
    manifest_path: Path,
    *,
    schema_name: str | None = None,
    workspace_root: Path | None = None,
    skip_disk: bool = False,
    identity_path: Path | None = None,
    zone_lock_paths: list[Path] | None = None,
    profile_paths: list[Path] | None = None,
    now_utc: datetime | None = None,
) -> ValidationResult:
    """Execute read-only validation of a Harmonizer manifest and optional companion artifacts."""
    res = ValidationResult()
    primary = _load_doc_safe(manifest_path, "manifest", res)
    if primary is None:
        return res

    resolved_schema = schema_name or detect_schema_name(primary)
    ws_publishers = primary.get("trusted_publishers") if resolved_schema == "workspace-manifest.v1.schema.json" else None
    ws_issuers = primary.get("trusted_issuers") if resolved_schema == "workspace-manifest.v1.schema.json" else None

    primary_res = validate_document(
        primary,
        resolved_schema,
        trusted_publishers=ws_publishers if isinstance(ws_publishers, list) else None,
        trusted_issuers=ws_issuers if isinstance(ws_issuers, list) else None,
        now_utc=now_utc,
    )
    res.errors.extend(primary_res.errors)
    res.warnings.extend(primary_res.warnings)

    # Only run disk inspection on a schema-valid workspace manifest
    if resolved_schema == "workspace-manifest.v1.schema.json" and primary_res.ok and not skip_disk:
        root_dir = workspace_root if workspace_root is not None else manifest_path.resolve(strict=False).parent
        disk_res = inspect_workspace_on_disk(primary, root_dir, now_utc=now_utc)
        res.errors.extend(disk_res.errors)
        res.warnings.extend(disk_res.warnings)

    # Optional human identity boundary
    identity_doc: dict[str, Any] | None = None
    if identity_path is not None:
        identity_doc = _load_doc_safe(identity_path, "identity", res)
        if identity_doc is not None:
            id_res = validate_document(identity_doc, "human-identity-boundary.v1.schema.json", now_utc=now_utc)
            res.errors.extend(f"identity: {e}" for e in id_res.errors)
            res.warnings.extend(id_res.warnings)
            if not id_res.ok:
                identity_doc = None

    # Optional zone mission locks
    for idx, zl_path in enumerate(zone_lock_paths or []):
        zl_doc = _load_doc_safe(zl_path, f"zone_lock[{idx}]", res)
        if zl_doc is not None:
            zl_res = validate_document(zl_doc, "zone-mission-lock.v1.schema.json", now_utc=now_utc)
            res.errors.extend(f"zone_lock[{idx}]: {e}" for e in zl_res.errors)
            res.warnings.extend(zl_res.warnings)

    # Optional human profiles (with strictest-wins cross-check against identity boundary if supplied)
    for idx, prof_path in enumerate(profile_paths or []):
        prof_doc = _load_doc_safe(prof_path, f"profile[{idx}]", res)
        if prof_doc is not None:
            prof_schema = detect_schema_name(prof_doc)
            if prof_schema not in ("knowledge-graph.v2.schema.json", "cognition-profile.v1.schema.json"):
                res.errors.append(f"profile[{idx}]: expected knowledge-graph.v2 or cognition-profile.v1 schema_version")
                continue
            prof_res = validate_document(prof_doc, prof_schema, now_utc=now_utc)
            res.errors.extend(f"profile[{idx}]: {e}" for e in prof_res.errors)
            res.warnings.extend(prof_res.warnings)
            if prof_res.ok and identity_doc is not None:
                cons_res = check_identity_profile_consistency(identity_doc, prof_doc)
                res.errors.extend(f"profile[{idx}]: {e}" for e in cons_res.errors)
                res.warnings.extend(cons_res.warnings)

    return res


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hzm",
        description="Harmonizer Protocol reference CLI (Milestone 1: strictly read-only `hzm check`).",
    )
    parser.add_argument("--version", action="version", version=f"hzm {__version__}")
    sub = parser.add_subparsers(dest="command")

    chk = sub.add_parser(
        "check",
        help="Read-only conformance, privacy-firewall, and disk ground-truth check (never modifies files or runs commands).",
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
        help="Validate schema and semantics only without inspecting the local filesystem.",
    )
    chk.add_argument(
        "--identity",
        type=Path,
        default=None,
        help="Optional human-identity-boundary.v1 JSON file to validate alongside the manifest.",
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
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON output.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command != "check":
        parser.print_help()
        return 2

    try:
        result = run_check(
            Path(args.manifest),
            schema_name=args.schema,
            workspace_root=args.workspace_root,
            skip_disk=args.skip_disk,
            identity_path=args.identity,
            zone_lock_paths=args.zone_lock,
            profile_paths=args.profile,
        )
    except Exception:  # noqa: BLE001
        # Strict zero-echo top-level guard: never emit raw exception payloads or stack traces
        result = ValidationResult(errors=["Internal validation error (details redacted by zero-echo guard)"])

    payload = {
        "status": "PASS" if result.ok else "FAIL",
        "error_count": len(result.errors),
        "warning_count": len(result.warnings),
        "errors": result.errors,
        "warnings": result.warnings,
    }
    if args.as_json:
        print(json.dumps(payload, indent=2))
    else:
        print(f"hzm check: {payload['status']} ({payload['error_count']} error(s), {payload['warning_count']} warning(s))")
        for err in result.errors:
            print(f"  [ERROR] {err}")
        for warn in result.warnings:
            print(f"  [WARN]  {warn}")
    return 0 if result.ok else 1


if __name__ == "__main__":
    sys.exit(main())
