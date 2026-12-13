"""Verify public sdist/wheel packaging allowlist excludes local .hzm runtime artifacts."""
from __future__ import annotations

import sys
import tarfile
import tomllib
import zipfile
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]


def test_pyproject_sdist_explicitly_excludes_hzm_runtime() -> None:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    sdist = data["tool"]["hatch"]["build"]["targets"]["sdist"]
    exclude = set(sdist["exclude"])
    # A directory in only-include takes precedence over our named file list.
    assert "only-include" not in sdist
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


def check_distribution(archive: Path) -> None:
    """Check the built member inventory, including backend-generated metadata."""
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    targets = config["tool"]["hatch"]["build"]["targets"]
    if archive.suffix == ".whl":
        with zipfile.ZipFile(archive) as wheel:
            names = [name for name in wheel.namelist() if not name.endswith("/")]
        expected = set()
        for source in targets["wheel"]["include"]:
            top, tail = source[1:].split("/", 1)
            prefix = targets["wheel"]["sources"][top]
            expected.add(f"{prefix}/{tail}" if prefix else tail)
        package, version = archive.name.split("-")[:2]
        dist_info = f"{package}-{version}.dist-info/"
        expected.update(dist_info + name for name in (
            "METADATA", "WHEEL", "RECORD", "entry_points.txt", "licenses/LICENSE",
        ))
    elif archive.name.endswith(".tar.gz"):
        prefix = archive.name.removesuffix(".tar.gz") + "/"
        with tarfile.open(archive) as src:
            members = [member for member in src if not member.isdir()]
            if any(not m.isfile() or not m.name.startswith(prefix) for m in members):
                raise ValueError(f"Unexpected member type or root in {archive.name}")
            names = [m.name[len(prefix):] for m in members]
        expected = {source[1:] for source in targets["sdist"]["include"]}
        expected.update({"PKG-INFO", ".gitignore"})
    else:
        raise ValueError(f"Expected a wheel or source archive, got {archive.name}")
    actual = set(names)
    if actual != expected or len(names) != len(actual):
        raise ValueError(f"{archive.name}: unexpected {sorted(actual - expected)}, "
                         f"missing {sorted(expected - actual)} or duplicate members")
    for name in names:
        if PurePosixPath(name).is_absolute() or ".." in PurePosixPath(name).parts:
            raise ValueError(f"Invalid distribution path {name!r}")
    print(f"{archive.name}: {len(names)} expected files")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit("Provide the wheel and source archive paths.")
    candidates = [Path(arg) for arg in sys.argv[1:]]
    if sorted(path.suffix for path in candidates) != [".gz", ".whl"]:
        raise SystemExit("Provide one wheel and one source archive.")
    for candidate in candidates:
        check_distribution(candidate)
