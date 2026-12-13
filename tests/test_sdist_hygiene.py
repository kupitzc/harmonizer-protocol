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


def test_both_archives_select_named_public_files_and_all_engines() -> None:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    engines = {f"/cockpit/tools/{name}.py" for name in ("alloc_watch", "cross_invoke", "swarm_ctl")}
    for target in ("sdist", "wheel"):
        paths = data["tool"]["hatch"]["build"]["targets"][target]["include"]
        assert engines <= set(paths)
        for path in paths:
            assert path.startswith("/") and all(char not in path for char in "*?[]!")
            assert ".hzm" not in Path(path).parts
            assert (ROOT / path[1:]).is_file(), path
