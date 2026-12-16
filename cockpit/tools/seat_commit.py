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

A commit can't be changed after someone reviews it, so `log` also reads the campaign board: a review item its
reader closed counts for the commits the item listed at that moment. An audit counts only from a seat that didn't
build the commit and runs on a different model family. Before a push, check everything that would go out:

  python -B tools/seat_commit.py log --repo app --range origin/main..HEAD --unaudited --check
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import hzm_paths
import seat_flag

BUILT, COMMITTED, AUDITED = "Built-by", "Committed-by", "Audited-by"
NOT_RECORDED = "not recorded"
MIN_ID = 7  # shorter commit IDs on the board are too easy to match by accident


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


def _locked_by_others(root: Path, repo: Path, files: list[str], seats: list[str]) -> list[str]:
    """Named files that a seat other than these holds a matrix freeze on. Advice only, so it never blocks."""
    try:
        import campaign

        view = campaign.freeze_view(root)
        base = repo.resolve().relative_to(root.resolve()).as_posix()
        notes = []
        for name in files:
            scope = name if base == "." else f"{base}/{name}"
            for hit in campaign.freeze_conflicts(root, seats[0], [f"FILE:{scope}"], view=view):
                if hit["owner_seat"] not in seats:
                    notes.append(f"{name} is locked by {hit['owner_seat']} until {hit['expires_utc']}")
        return notes
    except (ImportError, OSError, ValueError, KeyError, TypeError) as exc:
        return [f"locks not checked: {exc}"]


def _notify_goldwave_refresh(
    workspace: Path,
    repo: Path,
    files: list[str],
    *,
    commit_sha: str | None = None,
) -> dict[str, Any]:
    """Best-effort versioned targeted refresh ping to local Goldwave Memory Daemon (:8788)."""
    if os.environ.get("HZM_DISABLE_GOLDWAVE_HOOK"):
        return {"ok": False, "status": "disabled"}
    try:
        base = repo.resolve().relative_to(workspace.resolve()).as_posix()
    except ValueError:
        return {"ok": False, "status": "outside_workspace"}
    ws_rels = [f if base == "." else f"{base}/{f}" for f in files]
    body_obj: dict[str, Any] = {
        "files": ws_rels,
        "version_ns": time.time_ns(),
    }
    if commit_sha:
        body_obj["commit_sha"] = commit_sha
    gw_url = os.environ.get("HZM_GOLDWAVE_URL", "http://127.0.0.1:8788").rstrip("/")
    payload = json.dumps(body_obj).encode("utf-8")
    req = urllib.request.Request(
        f"{gw_url}/api/refresh",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=0.5) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw) if raw.strip() else {}
            if not isinstance(data, dict):
                return {"ok": False, "status": "malformed_response"}
            changed = int(data.get("changed", 0) or 0)
            deleted = int(data.get("deleted", 0) or 0)
            applied_list = data.get("applied") if isinstance(data.get("applied"), list) else []
            skipped_list = data.get("skipped") if isinstance(data.get("skipped"), list) else []
            failed_list = data.get("failed") if isinstance(data.get("failed"), list) else []
            applied_n = len(applied_list) if applied_list else (changed + deleted)
            if failed_list:
                status = "partial" if applied_n > 0 else "failed"
            elif applied_n > 0:
                status = "applied"
            else:
                status = "noop"
            return {
                "ok": applied_n > 0 and not failed_list,
                "status": status,
                "applied": applied_n,
                "changed": changed,
                "deleted": deleted,
                "skipped": len(skipped_list),
                "failed": len(failed_list),
            }
    except (OSError, ValueError, urllib.error.URLError):
        return {"ok": False, "status": "unreachable"}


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
    locked = _locked_by_others(args.workspace, repo, files, [by, *built])

    trailers = [f"{BUILT}: {s}" for s in built] + [f"{COMMITTED}: {by}"]
    trailers += [f"{AUDITED}: {s}" for s in audited or ["none"]]
    _git(repo, "add", "--", *files)
    _git(
        repo, "commit", "--only", "-F", "-", *(a for t in trailers for a in ("--trailer", t)), "--", *files,
        stdin=message.strip() + "\n",
    )
    full_sha = _git(repo, "rev-parse", "HEAD").strip()
    short_sha = _git(repo, "rev-parse", "--short", "HEAD").strip()
    gw_info = _notify_goldwave_refresh(args.workspace, repo, files, commit_sha=full_sha)
    out: dict[str, Any] = {
        "commit": short_sha,
        "built": built, "committed": by, "audited": audited, "files": files, "left_alone": _changed(repo),
        "locked": locked,
    }
    if gw_info.get("ok"):
        out["goldwave_refreshed"] = True
    if gw_info.get("status") not in {"disabled", "unreachable", "outside_workspace"}:
        out["goldwave_refresh"] = gw_info
    return out


def _board(root: Path, repo_arg: str) -> tuple[list[dict], str | None]:
    """Campaign items that list commits, and why the board couldn't be read, if it couldn't."""
    try:
        import campaign

        items = campaign.load_items(campaign.open_campaign(root, repo_arg))
    except (ImportError, OSError, ValueError, KeyError, TypeError) as exc:
        return [], str(exc)
    return [i for i in items.values() if i.get("commits") or i.get("reviewed_commits")], None


def _match(repo: Path, known: set[str], ids: list[str]) -> set[str]:
    """Which of these full commit IDs are named. A short ID that fits more than one object names none."""
    found = set()
    for short in {i.lower() for i in ids if len(i) >= MIN_ID}:
        hits = [k for k in known if k.startswith(short)]
        if hits and _git(repo, "rev-parse", f"--disambiguate={short}").split() == hits:
            found.add(hits[0])
    return found


def _board_links(repo: Path, items: list[dict], known: set[str]) -> tuple[dict, dict]:
    """Per full commit ID: the reviews closed on it, and the items where it still waits for a reader."""
    reviews: dict[str, list[dict]] = {}
    waiting: dict[str, list[str]] = {}
    for item in items:
        if item["status"] == "done" and item.get("reviewer"):
            for full in _match(repo, known, item.get("reviewed_commits", [])):
                reviews.setdefault(full, []).append({"item": item["id"], "reviewer": item["reviewer"]})
        elif item["status"] == "review-needed":
            for full in _match(repo, known, item.get("commits", [])):
                waiting.setdefault(full, []).append(item["id"])
    return reviews, waiting


def cmd_log(args: argparse.Namespace, repo: Path) -> dict:
    if args.check and not args.range:
        raise ValueError("--check needs --range, so a limit can't hide a commit. Try --range origin/main..HEAD.")
    if args.range and (args.range.startswith("-") or ".." not in args.range):
        raise ValueError("Give --range as OLD..NEW, such as origin/main..HEAD.")
    keys = (BUILT, COMMITTED, AUDITED)
    fields = "%x1f".join(f"%(trailers:key={k},valueonly,separator=%x2C)" for k in keys)
    rows = []
    span = [args.range] if args.range else [f"-{args.limit}"]
    log = [x.split("\x1f") for x in _git(repo, "log", *span, f"--format=%H%x1f%h%x1f%s%x1f{fields}", "--").splitlines()]
    items, board_error = _board(args.workspace, args.repo)
    reviews, waiting = _board_links(repo, items, {line[0] for line in log})

    def independent_of(builders: list[str], seat: str) -> bool:
        return bool(builders) and not any(seat_flag.independence_issue(args.workspace, b, seat) for b in builders)

    for full, sha, subject, built, committed, audited in log:
        who = {k: [s.strip() for s in v.split(",") if s.strip()] for k, v in
               (("built", built), ("committed", committed), ("audited", audited))}
        reviewers = [s for s in who["audited"] if s != "none"] + [r["reviewer"] for r in reviews.get(full, [])]
        independent = any(independent_of(who["built"], s) for s in reviewers)
        if args.unaudited and independent:
            continue
        rows.append({"commit": sha, "subject": subject, **who, "independent_audit": independent,
                     "board_reviews": reviews.get(full, []), "waiting_for_review": waiting.get(full, [])})
    result = {"commits": rows, "checked": len(log), "unaudited": sum(not r["independent_audit"] for r in rows)}
    return {**result, "board_error": board_error} if board_error else result


def _audit_text(row: dict) -> str:
    """Who reviewed it, and why that doesn't count when it doesn't."""
    named = [s for s in row["audited"] if s != "none"]
    text = ", ".join(row["audited"]) or NOT_RECORDED
    if named and not row["independent_audit"]:
        if not row["built"]:
            text += " (builder not recorded)"
        else:
            text += " (builder only)" if set(named) <= set(row["built"]) else " (same seat or model family)"
    for r in row["board_reviews"]:
        text += f" | board: {r['reviewer']} read it in {r['item']}"
        text += "" if row["independent_audit"] else " (not independent)"
    if row["waiting_for_review"] and not row["independent_audit"]:
        text += f" | waiting for a reader: {', '.join(row['waiting_for_review'])}"
    return text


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
    g.add_argument("--range", help="Every commit in OLD..NEW instead of the latest few, such as origin/main..HEAD")
    g.add_argument("--unaudited", action="store_true", help="Only commits without an independent audit")
    g.add_argument("--check", action="store_true", help="Exit 1 if any commit in --range has no independent audit")
    g.add_argument("--json", action="store_true")
    g.set_defaults(func=cmd_log)
    return parser


def main(argv: list[str] | None = None) -> int:
    hzm_paths.use_utf8_output()
    args = _parser().parse_args(argv)
    try:
        args.workspace = hzm_paths.discover_root(args.root)
        _, repo, _ = seat_flag.resolve_repo(args.workspace, args.repo)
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
        for note in result["locked"]:
            print(f"Check: {note}")
        print("Not pushed.")
    else:
        for row in result["commits"]:
            who = {k: ", ".join(row[k]) or NOT_RECORDED for k in ("built", "committed")}
            print(f"{row['commit']}  built: {who['built']} | committed: {who['committed']} | audited: {_audit_text(row)}  {row['subject']}")
        if result.get("board_error"):
            print(f"Campaign board not read, so its reviews aren't counted: {result['board_error']}")
        if args.range:
            print(f"{result['unaudited']} of {result['checked']} commits have no independent audit.")
    return 1 if args.cmd == "log" and args.check and result["unaudited"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
