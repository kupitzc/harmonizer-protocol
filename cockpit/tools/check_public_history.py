"""Check complete reachable Git trees for operator-only directories before publication."""
import argparse
import subprocess
from pathlib import Path

PRIVATE_DIRECTORIES = {b".hzm", b".human-ai-cockpit", b"local_private", b"audit_lane"}


def git(repo, *args):
    return subprocess.run(["git", "--no-replace-objects", "-C", str(repo), *args],
                          check=True, stdout=subprocess.PIPE,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout


def check(repo):
    if git(repo, "rev-parse", "--is-shallow-repository").strip() != b"false":
        raise ValueError("Use a complete clone to check history.")
    roots = set(git(repo, "log", "--format=%T", "--all", "HEAD").splitlines())
    if not roots:
        raise ValueError("No commits were available to check.")
    # Single-pass history path scan across every reachable commit (including root commits
    # and every parent diff of merge commits via -m). Unlike `rev-list --objects`, which
    # deduplicates by blob/tree OID and can miss a forbidden path sharing identical content
    # with a public path, `log -m --root --no-renames --name-only -z` emits every path
    # introduced in any reachable tree in one subprocess.
    raw_paths = git(
        repo,
        "log",
        "--all",
        "HEAD",
        "-m",
        "--root",
        "--no-renames",
        "--name-only",
        "-z",
        "--format=",
    )
    private = {
        path
        for path in raw_paths.split(b"\0")
        if path and PRIVATE_DIRECTORIES.intersection(path.lower().split(b"/"))
    }
    return len(roots), len(private)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repository", type=Path)
    try:
        trees, hits = check(parser.parse_args().repository)
    except (OSError, subprocess.CalledProcessError, ValueError) as exc:
        parser.exit(2, f"History check incomplete: {exc}\n")
    print(f"{trees} distinct commit trees checked. {hits} operator-only paths.")
    raise SystemExit(1 if hits else 0)
