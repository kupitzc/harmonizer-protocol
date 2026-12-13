"""Owner-operated personal notes. Run only in a private terminal on a separate OS account.
No provider, network, auto-discovery, profile selector, or persistent grant.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
from datetime import date
from uuid import uuid4

LANES = ("knowledge", "reasoning", "writing", "data", "inference", "visuals", "academic")
ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,49}")
# Match canonical seat_flag.py labels without reading any workspace files.
PROJECT_ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
SEAT_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
RESERVED = re.compile(r"(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?")
CHANGES = ("confirm", "suspend", "forget")


def valid(value, limit=400):
    if type(value) is not str or not value.isprintable() or not value.strip() or len(value) > limit:
        raise ValueError
    return value.strip()


def label(value, pattern=ID):
    if type(value) is not str or not pattern.fullmatch(value):
        raise ValueError
    if pattern is not ID and RESERVED.fullmatch(value):
        raise ValueError
    return value


def boundary(path, uid, directory):
    info = path.lstat()
    right_type = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    if not right_type or info.st_uid != uid or info.st_mode & 0o077 or (not directory and info.st_nlink != 1):
        raise PermissionError


def local_home():
    if os.name != "posix" or os.getuid() != os.geteuid() or not os.getuid():
        raise PermissionError
    import pwd
    uid = os.getuid()
    # Never select a person's data through a worker name, current directory or HOME override.
    return Path(pwd.getpwuid(uid).pw_dir), uid


class Notes:
    def __init__(self, create=False):
        home, uid = local_home()
        if (not home.is_absolute() or home.resolve(strict=True) != home
                or home.stat().st_uid != uid or home.stat().st_mode & 0o022):
            raise PermissionError
        self.dir = home / ".human-ai-cockpit"
        for parent in (self.dir, *self.dir.parents):
            if os.path.lexists(parent / ".git"):
                raise PermissionError
        if create:
            self.dir.mkdir(mode=0o700)
        boundary(self.dir, uid, True)
        import fcntl
        self.fd = os.open(self.dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        self.path = self.dir / "notes.json"
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if create:
                self.records = {"version": 1, "owner": uid, "cards": {}}
                self.save()
            boundary(self.path, uid, False)
            self.records = json.loads(self.path.read_text(encoding="utf-8"))
            if self.records["owner"] != uid or self.records["version"] != 1:
                raise PermissionError
            self.cards = self.records["cards"]
            if type(self.cards) is not dict:
                raise ValueError
        except BaseException:
            self.close()
            raise

    def close(self):
        os.close(self.fd)

    def save(self):
        fd, temp = tempfile.mkstemp(dir=self.dir)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self.records, f, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp, self.path)
        finally:
            Path(temp).unlink(missing_ok=True)

    def propose(self, project, lane, text, basis, limit):
        if lane not in LANES:
            raise ValueError
        key = uuid4().hex[:16]
        self.cards[key] = dict(project=label(project, PROJECT_ID), lane=lane, text=valid(text),
                               basis=valid(basis), limit=valid(limit), status="pending")
        self.save()
        return key

    def change(self, key, action):
        card = self.cards[label(key)]
        if action == "confirm" and card["status"] == "pending":
            card.update(status="confirmed", date=date.today().isoformat())
        elif action == "suspend" and card["status"] == "confirmed":
            card["status"] = "pending"
            card.pop("date", None)
        elif action == "forget":
            del self.cards[key]
        else:
            raise ValueError
        self.save()

    def excerpt(self, key, project, seat, run):
        card = self.cards[label(key)]
        if card["status"] != "confirmed" or card["project"] != label(project, PROJECT_ID):
            raise PermissionError
        if card["lane"] not in LANES:
            raise ValueError
        return {"project": project, "seat": label(seat, SEAT_ID), "run": label(run),
                "use": "Guidance for this task only. No delegated authority.",
                "lane": card["lane"], "guidance": valid(card["text"]), "limit": valid(card["limit"])}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    cmd = parser.add_subparsers(dest="cmd", required=True)
    cmd.add_parser("init")
    for action in ("list", "propose", "show"):
        p = cmd.add_parser(action)
        p.add_argument("project")
        if action == "propose":
            p.add_argument("lane", choices=LANES)
        if action == "show":
            for field in ("key", "seat", "run"):
                p.add_argument(field)
    for action in CHANGES:
        cmd.add_parser(action).add_argument("key")
    args = parser.parse_args()
    if not all(f.isatty() for f in (sys.stdin, sys.stdout, sys.stderr)):
        raise PermissionError
    a = args.cmd
    if hasattr(args, "project"):
        label(args.project, PROJECT_ID)
    if hasattr(args, "key"):
        label(args.key)
    if a == "show":
        label(args.seat, SEAT_ID)
        label(args.run)
    if a == "init":
        print("Use a private account and home outside Git and sync. Skip for a shared login.")
        if input("Type PRIVATE to create an empty notebook for this OS account. ") != "PRIVATE":
            return
    notes = Notes(create=a == "init")
    try:
        if a == "init":
            print("Empty local notebook created. No seats have been given context.")
        elif a == "list":
            for k, v in notes.cards.items():
                if v["project"] == args.project:
                    print(k, v["lane"], v["status"])
        elif a == "propose":
            print("Use a short instruction, a private source label and a shareable limit. No raw samples.")
            key = notes.propose(args.project, args.lane, input("Proposed wording? "),
                                input("What supports it? "), input("Where does it stop applying? "))
            print("Pending", key)
        elif a in CHANGES:
            print(json.dumps(notes.cards[args.key], indent=2))
            if input(f"Type {a} for this exact entry. ") == a:
                notes.change(args.key, a)
                print("Saved locally.")
        elif a == "show":
            excerpt = notes.excerpt(args.key, args.project, args.seat, args.run)
            print("Private preview. Copy manually only into the intended session if appropriate.")
            print(json.dumps(excerpt, ensure_ascii=False, indent=2))
    finally:
        notes.close()


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError, EOFError, KeyboardInterrupt):
        sys.exit("Personal context unavailable. Check the private terminal, account, entry and scope. Continue without it.")
