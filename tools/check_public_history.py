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
    private = set()
    for tree in roots:
        paths = git(repo, "ls-tree", "-rz", "--name-only", tree.decode("ascii"))
        for path in paths.split(b"\0"):
            if PRIVATE_DIRECTORIES.intersection(path.lower().split(b"/")):
                private.add(path)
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
