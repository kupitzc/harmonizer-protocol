"""Low-level read-only helpers. Assumes a stable local filesystem during inspection."""

from __future__ import annotations

import os
import stat
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

from .validator import ValidationResult, check_safe_path, parse_json_strict

JSON_LIMIT = 4 << 20
SKILL_LIMIT = 2 << 20
FILE_LIMIT = 64 << 20


class Unsafe(ValueError):
    """Raised with a constant (never an input path or parser message)."""


@dataclass
class CheckResult(ValidationResult):
    scope: str = "document"
    unknown: list[str] = field(default_factory=list)
    coverage: dict[str, str] = field(default_factory=dict)

    @property
    def status(self) -> str:
        return "FAIL" if self.errors else "UNKNOWN" if self.unknown else "PASS"

    @property
    def ok(self) -> bool:
        return self.status == "PASS"

    def absorb(self, other: ValidationResult, prefix: str = "") -> None:
        self.errors.extend(prefix + msg for msg in other.errors)
        self.warnings.extend(other.warnings)
        if isinstance(other, CheckResult):
            self.unknown.extend(other.unknown)
            self.coverage.update(other.coverage)

    def mark(self, key: str, before: tuple[int, int]) -> None:
        err, unknown = before
        self.coverage[key] = (
            "FAIL"
            if len(self.errors) > err
            else "UNKNOWN"
            if len(self.unknown) > unknown
            else "PASS"
        )

    def counts(self) -> tuple[int, int]:
        return len(self.errors), len(self.unknown)


def _alias(st: os.stat_result) -> bool:
    return stat.S_ISLNK(st.st_mode) or bool(
        getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def maybe_stat(path: Path) -> os.stat_result | None:
    try:
        st = path.lstat()
    except FileNotFoundError:
        return None
    if _alias(st):
        raise Unsafe("Symlink escape detected or unsupported reparse point")
    return st


def checked_path(path: Path, root: Path | None = None) -> Path:
    """No link components, including an existing prefix before a nonexistent leaf."""
    absolute = path.absolute()
    if root is not None:
        # Reject escaped references before probing their filesystem metadata.
        lexical = Path(os.path.abspath(absolute))
        if not lexical.is_relative_to(root):
            raise Unsafe("Path escapes workspace root")
        if any(p.casefold() in {".git", ".ssh"} for p in lexical.relative_to(root).parts):
            raise Unsafe("Protected path component")
    cur = Path(absolute.anchor)
    for part in absolute.parts[1:]:
        if part == "..":
            cur = cur.parent
            continue
        cur = cur / part
        maybe_stat(cur)
    if root is not None:
        if not cur.is_relative_to(root):
            raise Unsafe("Path escapes workspace root")
        # A short-name alias or OS-selected different spelling is not safe to classify.
        if cur.resolve(strict=False).parts != cur.parts:
            raise Unsafe("Filesystem alias detected")
    return cur


def read_regular(path: Path, limit: int = JSON_LIMIT) -> bytes:
    """Bound read; refuse non-regular files before opening even when O_NONBLOCK is absent."""
    path = checked_path(path)
    st = maybe_stat(path)
    if st is None:
        raise Unsafe("File missing")
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > limit:
        raise Unsafe("Expected a bounded, single-link regular file")
    flags = os.O_RDONLY
    for flag in ("O_NOFOLLOW", "O_NONBLOCK", "O_BINARY", "O_CLOEXEC"):
        flags |= getattr(os, flag, 0)
    fd = os.open(path, flags)
    try:
        current = os.fstat(fd)
        if not os.path.samestat(st, current) or not stat.S_ISREG(current.st_mode):
            raise Unsafe("File changed during inspection")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            data = stream.read(limit + 1)
        final = os.fstat(fd)
        if len(data) != st.st_size or st.st_mtime_ns != final.st_mtime_ns or final.st_nlink != 1:
            raise Unsafe("File changed during inspection")
        return data
    finally:
        os.close(fd)


def document(path: Path) -> dict:
    try:
        data = parse_json_strict(read_regular(path).decode("utf-8"))
    except Unsafe:
        raise
    except (ValueError, RecursionError) as exc:
        if str(exc) == "Duplicate JSON object key rejected":
            raise Unsafe("Duplicate JSON object key rejected") from None
        raise Unsafe("Invalid JSON document") from None
    if not isinstance(data, dict):
        raise Unsafe("Expected a JSON object")
    return data


def has_git(directory: Path) -> bool:
    return maybe_stat(directory / ".git") is not None or (
        maybe_stat(directory / "HEAD") is not None
        and maybe_stat(directory / "objects") is not None
        and maybe_stat(directory / "refs") is not None
    )


def git_ancestors(path: Path):
    st = maybe_stat(path)
    if st and stat.S_ISDIR(st.st_mode):
        yield from (p for p in (path, *path.parents) if has_git(p))
    else:
        yield from (p for p in path.parents if has_git(p))


@dataclass
class Budget:
    entries: int = 100_000
    file_bytes: int = 512 << 20

    def spend(self, n: int = 0) -> None:
        self.entries -= 1
        self.file_bytes -= n
        if self.entries < 0 or self.file_bytes < 0:
            raise Unsafe("Inspection budget exceeded")

    def inventory(self, root: Path, *, allow_git_root: bool = False):
        """Walk no links. Reject special files, unsupported names and normalized aliases."""
        device = root.stat().st_dev
        stack = [(root, 0)]
        while stack:
            path, depth = stack.pop()
            if depth > 64:
                raise Unsafe("Directory depth limit exceeded")
            if has_git(path) and not (allow_git_root and path == root):
                raise Unsafe("Unexpected .git or bare Git repository in tree")
            seen = set()
            with os.scandir(path) as it:
                for item in it:
                    self.spend()
                    folded = unicodedata.normalize("NFC", item.name).casefold()
                    if folded in seen:
                        raise Unsafe("Case or Unicode-normalization collision on disk")
                    seen.add(folded)
                    if allow_git_root and not depth and item.name == ".git":
                        continue
                    if check_safe_path(item.name, is_target=True):
                        raise Unsafe("Unsafe entry name in inspected tree")
                    child = path / item.name
                    st = maybe_stat(child)
                    if st is None:
                        raise Unsafe("Entry disappeared during inspection")
                    if st.st_dev != device:
                        raise Unsafe("Filesystem boundary in inspected tree")
                    if stat.S_ISDIR(st.st_mode):
                        stack.append((child, depth + 1))
                    elif stat.S_ISREG(st.st_mode) and st.st_nlink == 1:
                        yield child
                    else:
                        raise Unsafe("Special file or hard link in inspected tree")
