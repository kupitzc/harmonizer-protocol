"""Inspect only bounded repository-local metadata with Dulwich. Never run Git."""

from __future__ import annotations

import io
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

from dulwich.config import ConfigFile

from ._disk_io import CheckResult, Unsafe, checked_path, maybe_stat, read_regular


def _metadata_dir(file: Path, root: Path, prefix: str = "") -> Path:
    ref = read_regular(file, 8192).decode().rstrip("\r\n")
    if not ref.startswith(prefix) or not ref[len(prefix) :] or "\n" in ref or "\r" in ref:
        raise Unsafe("Invalid Git metadata pointer")
    raw = Path(ref[len(prefix) :])
    # Do not probe arbitrary external paths named by gitfile or commondir.
    target = file.parent / raw
    if raw.drive.startswith("\\\\") or not Path(os.path.abspath(target)).is_relative_to(root):
        raise Unsafe("Git metadata outside workspace")
    # Validate even components which would be erased by resolving '..'.
    cur = root
    for part in target.relative_to(root).parts:
        if part == "..":
            if cur == root:
                raise Unsafe("Git metadata outside workspace")
            cur = cur.parent
        else:
            cur = cur / part
            if maybe_stat(cur) is None or not cur.is_dir():
                raise Unsafe("Missing Git metadata directory")
    return checked_path(cur)


def _check_url(url: str) -> None:
    if re.fullmatch(r"[a-zA-Z0-9._-]+@[A-Za-z0-9._-]+:[A-Za-z0-9._/-]+", url):
        return
    parsed = urlsplit(url)
    if parsed.password is not None or (parsed.username is not None and parsed.scheme != "ssh"):
        raise Unsafe("Git remote URL contains embedded credentials")
    if (
        parsed.scheme not in {"https", "ssh"}
        or not parsed.hostname
        or parsed.query
        or parsed.fragment
        or any(c.isspace() or c == "\\" for c in url)
        or "@" in (parsed.username or "")
        or "%" in parsed.netloc
    ):
        raise Unsafe("Unsupported Git URL")
    _ = parsed.port  # reject invalid authorities


def inspect_git(
    repo: Path,
    root: Path,
    label: str,
    res: CheckResult,
    expected: str | None = None,
    *,
    compare: bool = False,
) -> None:
    """Replicated scopes never inherit credentials or Git config from the invoking account."""
    try:
        entry = repo / ".git"
        if maybe_stat(entry) is None:
            raise Unsafe("Bare repositories unsupported for declared working trees")
        git = entry if entry.is_dir() else _metadata_dir(entry, root, "gitdir: ")
        common_ref = git / "commondir"
        common = _metadata_dir(common_ref, root) if maybe_stat(common_ref) else git
        for folder in (common, git):
            if any(maybe_stat(folder / name) for name in ("branches", "remotes")):
                for name in ("branches", "remotes"):
                    legacy = folder / name
                    if maybe_stat(legacy) and next(legacy.iterdir(), None) is not None:
                        res.unknown.append(f"{label} legacy remotes are unsupported")
        observed = []
        for cfg in (common / "config", git / "config.worktree"):
            if not maybe_stat(cfg):
                if cfg.name == "config":
                    res.unknown.append(f"{label} missing repository-local Git config")
                continue
            raw = read_regular(cfg, 512 << 10)
            if b"\x00" in raw or raw.rstrip(b"\r\n").endswith(b"\\"):
                raise Unsafe("Invalid Git configuration")
            config = ConfigFile.from_file(io.BytesIO(raw), expand_includes=False)
            for section in config.sections():
                group = section[0].lower()
                if group in {b"include", b"includeif", b"url"}:
                    res.unknown.append(f"{label} unsupported Git include or URL rewrite")
                for key, value in config.items(section):
                    key = key.lower()
                    if group == b"http" and key == b"extraheader":
                        raise Unsafe("Git extra HTTP headers unsupported")
                    if group == b"remote" and key in {b"url", b"pushurl"}:
                        url = value.decode("utf-8")
                        _check_url(url)
                        observed.append((section[1:], key, url))
                    if group == b"remote" and key in {b"vcs", b"proxy"}:
                        raise Unsafe("Git remote helper or proxy outside scope")
        if compare:
            if expected is not None and ((b"origin",), b"url", expected) not in observed:
                raise Unsafe("Git origin does not match declared remote")
            if any(url != expected for _, _, url in observed):
                raise Unsafe("Git URL or pushurl differs from declared remote")
    except Unsafe as exc:
        res.errors.append(f"{label} {exc}")
    except Exception:  # noqa: BLE001
        # Config parser diagnostics may contain credentials and malicious lines.
        res.errors.append(f"{label} unsafe or unreadable Git configuration")
