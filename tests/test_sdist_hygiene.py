"""Verify public sdist/wheel packaging allowlist excludes local .hzm runtime artifacts."""
from __future__ import annotations

import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_pyproject_sdist_explicitly_excludes_hzm_runtime() -> None:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    sdist = data["tool"]["hatch"]["build"]["targets"]["sdist"]
    only_include = set(sdist["only-include"])
    exclude = set(sdist["exclude"])
    assert ".hzm" not in only_include
    assert "src" in only_include and "schemas" in only_include and "cockpit" in only_include
    assert ".hzm/**" in exclude and "**/.hzm/**" in exclude

    gitignore = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert ".hzm/" in gitignore
