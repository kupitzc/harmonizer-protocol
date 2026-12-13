"""Check that a portable kit reproduces the source files and ignores operator data outside the kit."""

import io
import json
import runpy
import tarfile
import tomllib
from pathlib import Path
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
export = runpy.run_path(str(ROOT / "tools/pack_cockpit.py"))["export"]


def test_portable_exports(tmp_path):
    paths = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    included = paths["tool"]["hatch"]["build"]["targets"]["sdist"]["include"]
    members = {
        name.removeprefix("/cockpit/"): (ROOT / name[1:]).read_bytes()
        for name in included
        if name.startswith("/cockpit/")
    }
    archive = tmp_path / "kit.tar.gz"
    with tarfile.open(archive, "w:gz") as src:
        for name, data in members.items():
            info = tarfile.TarInfo("kit/cockpit/" + name)
            info.size = len(data)
            src.addfile(info, io.BytesIO(data))
    bundle = tmp_path / "cockpit.zip"
    export(archive, bundle)
    with ZipFile(bundle) as kit:
        assert {n.removeprefix("human-ai-cockpit/"): kit.read(n) for n in kit.namelist()} == members
    listing = tmp_path / "files.json"
    export(archive, listing, True)
    assert {x["path"]: x["content"].encode() for x in json.loads(listing.read_bytes())} == members
