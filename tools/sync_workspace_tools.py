#!/usr/bin/env python3
"""Mirror the canonical cockpit tools into a workspace tools directory.

Workers often run the cockpit tools from a workspace copy instead of this
checkout. Hand copies drift. This script compares every Python file in
`cockpit/tools/` with the same name in the target directory and, unless
`--check` is given, overwrites the ones that differ. Files that exist only in
the target are listed and left alone; nothing is ever deleted.

  python tools/sync_workspace_tools.py TARGET_DIR --check   # report drift, exit 1 if any
  python tools/sync_workspace_tools.py TARGET_DIR           # copy clean committed drift
  python tools/sync_workspace_tools.py TARGET_DIR --allow-dirty

Line endings are ignored when comparing, so a checkout with CRLF files does
not register as drift. When canonical lives inside a Git checkout, uncommitted
canonical edits are refused unless ``--allow-dirty`` is passed.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

CANONICAL = Path(__file__).resolve().parents[1] / "cockpit" / "tools"


def _norm(data: bytes) -> bytes:
    return data.replace(b"\r\n", b"\n")


def _dirty_source_files(source: Path, names: list[str]) -> list[str]:
    """Return canonical tool filenames that have uncommitted Git edits in ``source``."""
    if not names:
        return []
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        inside = subprocess.run(
            ["git", "-C", str(source), "rev-parse", "--is-inside-work-tree"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            creationflags=flags,
        )
        if inside.returncode != 0 or inside.stdout.strip().lower() != "true":
            return []
        st = subprocess.run(
            ["git", "-C", str(source), "status", "--porcelain", "--", *names],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            creationflags=flags,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if st.returncode != 0:
        return []
    wanted = set(names)
    dirty: set[str] = set()
    for line in st.stdout.splitlines():
        if len(line) < 4:
            continue
        raw_path = line[3:].strip()
        if " -> " in raw_path:
            raw_path = raw_path.split(" -> ", 1)[1].strip()
        fname = Path(raw_path.strip('"')).name
        if fname in wanted:
            dirty.add(fname)
    return sorted(dirty)


def compare(source: Path, target: Path) -> dict[str, list[str]]:
    report: dict[str, list[str]] = {"changed": [], "missing": [], "same": [], "target_only": []}
    names = sorted(p.name for p in source.glob("*.py"))
    for name in names:
        dest = target / name
        if not dest.is_file():
            report["missing"].append(name)
        elif _norm(dest.read_bytes()) != _norm((source / name).read_bytes()):
            report["changed"].append(name)
        else:
            report["same"].append(name)
    report["target_only"] = sorted(p.name for p in target.glob("*.py") if p.name not in names)
    return report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("target", type=Path, help="workspace tools directory to update")
    ap.add_argument("--check", action="store_true", help="report drift without copying")
    ap.add_argument(
        "--allow-dirty",
        action="store_true",
        help="allow copying canonical files that have uncommitted Git edits",
    )
    ap.add_argument("--source", type=Path, default=CANONICAL, help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    source, target = args.source.resolve(), args.target.resolve()
    if not source.is_dir():
        print(f"error: no canonical tools at {source}", file=sys.stderr)
        return 2
    if not target.is_dir():
        print(f"error: target {target} is not a directory", file=sys.stderr)
        return 2
    if target == source:
        print("error: target is the canonical directory", file=sys.stderr)
        return 2
    report = compare(source, target)
    drift = report["changed"] + report["missing"]
    for label in ("changed", "missing", "target_only"):
        if report[label]:
            print(f"{label}: {', '.join(report[label])}")
    print(f"{len(report['same'])} file(s) already match.")
    if args.check:
        return 1 if drift else 0
    if drift and not args.allow_dirty:
        dirty = _dirty_source_files(source, drift)
        if dirty:
            print(
                f"error: refusing to sync uncommitted canonical tool(s): {', '.join(dirty)}. "
                "Commit first or pass --allow-dirty.",
                file=sys.stderr,
            )
            return 2
    for name in drift:
        shutil.copy2(source / name, target / name)
    if drift:
        print(f"Copied {len(drift)} file(s) into {target}. Files only in the target were left alone.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
