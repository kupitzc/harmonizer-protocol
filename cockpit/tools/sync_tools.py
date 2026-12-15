#!/usr/bin/env python3
"""sync_tools.py - Keep cockpit tool directories synced from one canonical source.

Canonical source of truth: harmonizer-protocol/cockpit/tools/.
Default mode (--check) reports drift and missing files without modifying disk.
--apply atomically copies drifted/missing files and never deletes extra target files.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

CHUNK_SIZE = 65536


def sha256_file(path: Path) -> str:
    """Return the hex SHA-256 digest of the file at path."""
    h = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(CHUNK_SIZE), b""):
            h.update(chunk)
    return h.hexdigest()


def _is_candidate(path: Path, *, include_tests: bool, exclude: set[str] | None) -> bool:
    if path.suffix != ".py":
        return False
    name = path.name
    if exclude and name in exclude:
        return True
    if name.startswith("_"):
        return False
    return include_tests or not name.startswith("test_")


def collect_source_files(
    source: Path,
    *,
    include_tests: bool = False,
    exclude: set[str] | None = None,
) -> list[Path]:
    """Return sorted top-level candidate *.py files under source, refusing symlinks."""
    if source.is_symlink():
        raise ValueError(f"Refusing symlink source directory: {source}")
    if not source.is_dir():
        raise ValueError(f"Source directory does not exist: {source}")
    files: list[Path] = []
    for p in sorted(source.glob("*.py"), key=lambda item: item.name.lower()):
        if p.is_symlink():
            raise ValueError(f"Symlink found in source: {p}")
        if p.is_file() and _is_candidate(p, include_tests=include_tests, exclude=exclude):
            files.append(p)
    return files


def _collect_target_names(
    target: Path,
    *,
    include_tests: bool = False,
    exclude: set[str] | None = None,
) -> set[str]:
    if target.is_symlink():
        raise ValueError(f"Refusing symlink target directory: {target}")
    if not target.is_dir():
        return set()
    names: set[str] = set()
    for p in target.glob("*.py"):
        if p.is_symlink():
            raise ValueError(f"Symlink found in target: {p}")
        if p.is_file() and _is_candidate(p, include_tests=include_tests, exclude=exclude):
            names.add(p.name)
    return names


def compare_target(
    source: Path,
    target: Path,
    *,
    include_tests: bool = False,
    exclude: set[str] | None = None,
) -> dict[str, Any]:
    """Compare source against target and return a structured drift report."""
    exc = exclude or set()
    src_files = collect_source_files(source, include_tests=include_tests, exclude=exc)
    src_map = {p.name: p for p in src_files}
    tgt_names = _collect_target_names(target, include_tests=include_tests, exclude=exc)

    report: dict[str, Any] = {
        "source": str(source),
        "target": str(target),
        "sync": [],
        "drifted": [],
        "missing_in_target": [],
        "excluded": [],
        "extra_in_target": [],
    }

    for name, src_path in src_map.items():
        if name in exc:
            report["excluded"].append(name)
            continue
        tgt_path = target / name
        if tgt_path.is_symlink():
            raise ValueError(f"Symlink found in target: {tgt_path}")
        if not tgt_path.exists():
            report["missing_in_target"].append(name)
        elif sha256_file(src_path) == sha256_file(tgt_path):
            report["sync"].append(name)
        else:
            report["drifted"].append(name)

    report["extra_in_target"] = sorted(tgt_names - set(src_map.keys()))
    return report


def _atomic_copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(mode="wb", delete=False, dir=str(dst.parent)) as tmp:
            tmp_name = tmp.name
            with src.open("rb") as fsrc:
                for chunk in iter(lambda: fsrc.read(CHUNK_SIZE), b""):
                    tmp.write(chunk)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_name, dst)
        tmp_name = None
    finally:
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def sync_target(
    source: Path,
    target: Path,
    *,
    include_tests: bool = False,
    exclude: set[str] | None = None,
) -> dict[str, Any]:
    """Atomically sync drifted and missing files from source into target (never deletes extras)."""
    report = compare_target(source, target, include_tests=include_tests, exclude=exclude)
    synced: list[str] = []
    for name in [*report["drifted"], *report["missing_in_target"]]:
        src_path = source / name
        dst_path = target / name
        if src_path.is_symlink():
            raise ValueError(f"Symlink found in source: {src_path}")
        if dst_path.is_symlink():
            raise ValueError(f"Symlink found in target: {dst_path}")
        _atomic_copy(src_path, dst_path)
        synced.append(name)
    report["synced"] = synced
    return report


def _print_human(report: dict[str, Any]) -> None:
    print(f"Target: {report['target']} (sync={len(report['sync'])}, drifted={len(report['drifted'])}, missing={len(report['missing_in_target'])})")
    for key in ("drifted", "missing_in_target", "synced", "excluded", "extra_in_target"):
        items = report.get(key) or []
        if items:
            print(f"  {key}: {', '.join(items)}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check or atomically sync cockpit tools from one canonical source."
    )
    parser.add_argument("--source", type=Path, required=True, help="Canonical source directory")
    parser.add_argument(
        "--target",
        type=Path,
        action="append",
        required=True,
        help="Destination directory (repeatable)",
    )
    parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        help="Filename to exclude from sync (e.g. audit-gated file; repeatable)",
    )
    parser.add_argument(
        "--include-tests",
        action="store_true",
        default=False,
        help="Also include test_*.py files",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="Compare only without writing (default)")
    mode.add_argument("--apply", action="store_true", help="Atomically sync drifted/missing files")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON report")

    args = parser.parse_args(argv)
    do_apply = bool(args.apply)
    exclude_set = set(args.exclude)
    reports: list[dict[str, Any]] = []
    exit_code = 0

    try:
        for tgt in args.target:
            if do_apply:
                rep = sync_target(
                    args.source, tgt, include_tests=args.include_tests, exclude=exclude_set
                )
            else:
                rep = compare_target(
                    args.source, tgt, include_tests=args.include_tests, exclude=exclude_set
                )
                if rep["drifted"] or rep["missing_in_target"]:
                    exit_code = 1
            reports.append(rep)
    except (OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if args.json:
        json.dump(
            {"mode": "apply" if do_apply else "check", "ok": exit_code == 0, "targets": reports},
            sys.stdout,
            indent=2,
        )
        sys.stdout.write("\n")
    else:
        for rep in reports:
            _print_human(rep)

    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
