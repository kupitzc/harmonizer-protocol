"""Print a portable handoff or check it against one explicitly chosen file."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys


FIELDS = ("source", "revision", "checked", "next_check", "human_decision")
MAX_JSON = 32 * 1024
USAGE = "Use handoff.py make BRIEF_JSON SOURCE or handoff.py check RECORD_JSON SOURCE."


def read_only(path, flags):
    return os.open(path, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))


@contextmanager
def input_file(name):
    """Refuse links, redirected directories, special files and changes during a read."""
    path = Path(name)
    for part in (*reversed(path.parents), path):
        info = part.lstat()
        if (stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_size:
        raise ValueError
    with open(path, "rb", opener=read_only) as stream:
        if not os.path.samestat(info, os.fstat(stream.fileno())):
            raise ValueError
        yield stream
        after = os.fstat(stream.fileno())
        if (after.st_nlink != 1 or after.st_size != info.st_size
                or after.st_mtime_ns != info.st_mtime_ns or not os.path.samestat(info, path.lstat())):
            raise ValueError


def unique_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def read_facts(name, checking):
    with input_file(name) as stream:
        raw = stream.read(MAX_JSON + 1)
    if len(raw) > MAX_JSON:
        raise ValueError
    data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_keys)
    keys = FIELDS + ("sha256", "bytes") if checking else FIELDS
    if type(data) is not dict or data.keys() != set(keys):
        raise ValueError
    for field in FIELDS:
        value = data[field]
        if type(value) is not str or len(value) > 400 or not value.strip() or not value.isprintable():
            raise ValueError
    if checking:
        if type(data["bytes"]) is not int or data["bytes"] < 1:
            raise ValueError
        if type(data["sha256"]) is not str or not re.fullmatch("[a-f0-9]{64}", data["sha256"]):
            raise ValueError
    return {key: data[key] for key in keys}


def fingerprint(name):
    digest = hashlib.sha256()
    size = 0
    with input_file(name) as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
            size += len(chunk)
        if not size or size != os.fstat(stream.fileno()).st_size:
            raise ValueError
    return {"sha256": digest.hexdigest(), "bytes": size}


def human_view(record):
    return (
        f"Byte match only ({record['bytes']} bytes). No approval. Claims remain unverified.\n"
        f"Source               {record['source']}\n"
        f"Revision             {record['revision']}\n"
        f"Reported check       {record['checked']}\n"
        f"Next check           {record['next_check']}\n"
        f"Open human decision  {record['human_decision']}"
    )


def main(args):
    if len(args) != 3 or args[0] not in ("make", "check"):
        sys.exit(USAGE)
    action, facts_file, source_file = args
    checking = action == "check"
    try:
        facts = read_facts(facts_file, checking)
    except (OSError, ValueError, RecursionError):
        kind = "record" if checking else "brief"
        sys.exit(f"Invalid {kind}. Check the file, links, UTF-8 JSON, field names and values.")
    try:
        actual = fingerprint(source_file)
    except (OSError, ValueError):
        sys.exit("Choose a readable, nonempty source file without links. Keep it unchanged while reading.")
    if checking:
        if any(facts[key] != value for key, value in actual.items()):
            print("Source mismatch. Reopen checks before using this handoff.", file=sys.stderr)
            return 4
        output = human_view(facts)
    else:
        output = json.dumps(facts | actual, ensure_ascii=False, separators=(",", ":"))
    sys.stdout.buffer.write((output + "\n").encode("utf-8"))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
