#!/usr/bin/env python3
"""Commit named files and record plainly which seat did what.

Any seat may commit for any other. Each commit carries three Git trailers:

    Built-by: neon          who wrote the change (repeatable)
    Committed-by: claude    who ran the commit
    Audited-by: mira        who reviewed it, or "none"

Only the files named with --files are committed. Other edits, including files
someone else already staged, stay as they were. These records are seats'
statements. They do not prove identity or grant release authority.

  python -B tools/seat_commit.py commit --repo app --by claude --built neon \\
      --files src/a.py tests/test_a.py -m "Fix the parser"
  python -B tools/seat_commit.py log --repo app --unaudited
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

import hzm_paths
import seat_flag

BUILT, COMMITTED, AUDITED = "Built-by", "Committed-by", "Audited-by"
NOT_RECORDED = "not recorded"


def _git(repo: Path, *args: str, stdin: str | None = None) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), "--literal-pathspecs", *args],
        input=stdin, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {(proc.stderr or proc.stdout).strip()}")
    return proc.stdout


def _seats(values: list[str]) -> list[str]:
    return list(dict.fromkeys(hzm_paths.clean_seat(v) for v in values))


def _changed(repo: Path, *paths: str) -> list[str]:
    """Return changed paths, listing both sides of a rename."""
    args = ["status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all"]
    out = _git(repo, *args, *(["--", *paths] if paths else []))
    return [entry[3:] for entry in out.split("\0") if entry]


def _named_files(repo: Path, values: list[str]) -> list[str]:
    files = []
    for value in values:
        path = Path(value)
        path = path if path.is_absolute() else repo / path
        if path.is_dir() and not path.is_symlink():
            raise ValueError(f"Name files, not folders: {value}")
        try:
            rel = (path.parent.resolve() / path.name).relative_to(repo.resolve()).as_posix()
        except ValueError:
            raise ValueError(f"File is outside the repository: {value}") from None
        if not _changed(repo, rel):
            raise ValueError(f"No change to commit in {value}")
        files.append(rel)
    return list(dict.fromkeys(files))


def cmd_commit(args: argparse.Namespace, repo: Path) -> dict:
    by = hzm_paths.clean_seat(args.by)
    built, audited = _seats(args.built), _seats(args.audited)
    if "none" in (by, *built, *audited):
        raise ValueError('"none" is not a seat. Leave out --audited if nobody has reviewed this.')
    if args.message_file:
        message = sys.stdin.read() if args.message_file == "-" else Path(args.message_file).read_text("utf-8-sig")
    else:
        message = "\n\n".join(args.message)
    if not message.strip():
        raise ValueError("Commit message is empty.")
    files = _named_files(repo, args.files)

    trailers = [f"{BUILT}: {s}" for s in built] + [f"{COMMITTED}: {by}"]
    trailers += [f"{AUDITED}: {s}" for s in audited or ["none"]]
    _git(repo, "add", "--", *files)
    _git(
        repo, "commit", "--only", "-F", "-", *(a for t in trailers for a in ("--trailer", t)), "--", *files,
        stdin=message.strip() + "\n",
    )
    return {
        "commit": _git(repo, "rev-parse", "--short", "HEAD").strip(),
        "built": built, "committed": by, "audited": audited, "files": files, "left_alone": _changed(repo),
    }


def cmd_log(args: argparse.Namespace, repo: Path) -> dict:
    keys = (BUILT, COMMITTED, AUDITED)
    fields = "%x1f".join(f"%(trailers:key={k},valueonly,separator=%x2C)" for k in keys)
    rows = []
    for line in _git(repo, "log", f"-{args.limit}", f"--format=%h%x1f%s%x1f{fields}").splitlines():
        sha, subject, built, committed, audited = line.split("\x1f")
        who = {k: [s.strip() for s in v.split(",") if s.strip()] for k, v in
               (("built", built), ("committed", committed), ("audited", audited))}
        reviewers = [s for s in who["audited"] if s != "none"]
        independent = [s for s in reviewers if s not in who["built"]] if who["built"] else []
        if args.unaudited and independent:
            continue
        rows.append({"commit": sha, "subject": subject, **who, "independent_audit": bool(independent)})
    return {"commits": rows}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="seat_commit.py", description=__doc__.split("\n", 1)[0])
    parser.add_argument("--root", default=None, help="Workspace root containing projects.json")
    sub = parser.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("commit", help="Commit named files with a record of who did what. Does not push.")
    c.add_argument("--repo", required=True, help="Project ID")
    c.add_argument("--by", required=True, help="Seat running this commit")
    c.add_argument("--built", required=True, action="append", help="Seat that wrote the change (repeatable)")
    c.add_argument("--audited", default=[], action="append", help="Seat that reviewed it (repeatable; omit if none)")
    c.add_argument("--files", required=True, nargs="+", help="Files to commit, relative to the repository")
    text = c.add_mutually_exclusive_group(required=True)
    text.add_argument("-m", "--message", action="append", help="Commit message (repeat for paragraphs)")
    text.add_argument("--message-file", help="Read the message from a UTF-8 file, or - for stdin")
    c.add_argument("--json", action="store_true")
    c.set_defaults(func=cmd_commit)
    g = sub.add_parser("log", help="Show who built, committed and audited recent commits")
    g.add_argument("--repo", required=True, help="Project ID")
    g.add_argument("--limit", type=int, default=20)
    g.add_argument("--unaudited", action="store_true", help="Only commits no seat besides the builder has audited")
    g.add_argument("--json", action="store_true")
    g.set_defaults(func=cmd_log)
    return parser


def main(argv: list[str] | None = None) -> int:
    hzm_paths.use_utf8_output()
    args = _parser().parse_args(argv)
    try:
        _, repo, _ = seat_flag.resolve_repo(hzm_paths.discover_root(args.root), args.repo)
        if Path(_git(repo, "rev-parse", "--show-toplevel").strip()).resolve() != repo.resolve():
            raise ValueError(f"{args.repo} is not the top of its own Git repository.")
        result = args.func(args, repo)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    elif args.cmd == "commit":
        audited = ", ".join(result["audited"]) or "none"
        print(f"{result['commit']}  built: {', '.join(result['built'])} | committed: {result['committed']} | audited: {audited}")
        if result["left_alone"]:
            print(f"Left alone ({len(result['left_alone'])} other changed): {', '.join(result['left_alone'][:8])}")
        print("Not pushed.")
    else:
        for row in result["commits"]:
            who = {k: ", ".join(row[k]) or NOT_RECORDED for k in ("built", "committed", "audited")}
            if row["audited"] not in ([], ["none"]) and not row["independent_audit"]:
                who["audited"] += " (builder only)" if row["built"] else " (builder not recorded)"
            print(f"{row['commit']}  built: {who['built']} | committed: {who['committed']} | audited: {who['audited']}  {row['subject']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
