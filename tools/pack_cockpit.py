"""Export the portable Human AI Cockpit from a named public source archive."""

import argparse
import io
import json
import tarfile
import tomllib
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]


def read_kit(archive: Path) -> dict[str, bytes]:
    manifest = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    paths = manifest["tool"]["hatch"]["build"]["targets"]["sdist"]["include"]
    allowed = {path.removeprefix("/cockpit/") for path in paths if path.startswith("/cockpit/")}
    prefix = archive.name.removesuffix(".tar.gz") + "/cockpit/"
    files = {}
    with tarfile.open(archive, "r:gz") as source:
        for member in source:
            if member.isdir() or not member.name.startswith(prefix):
                continue
            name = member.name[len(prefix) :]
            if name not in allowed or not member.isfile() or name in files:
                raise ValueError(f"Unexpected cockpit member {name!r}")
            files[name] = source.extractfile(member).read()
    if set(files) != allowed:
        raise ValueError(f"Missing cockpit files: {sorted(allowed - files.keys())}")
    return files


def export(archive: Path, output: Path, json_files: bool = False) -> None:
    files = read_kit(archive)
    if json_files:
        items = [{"path": name, "content": files[name].decode("utf-8")} for name in sorted(files)]
        data = (json.dumps(items, ensure_ascii=False) + "\n").encode("utf-8")
    else:
        buffer = io.BytesIO()
        with ZipFile(buffer, "w") as kit:
            for name in sorted(files):
                info = ZipInfo("human-ai-cockpit/" + name)
                info.create_system = 3
                info.external_attr = 0o100644 << 16
                kit.writestr(info, files[name], compress_type=ZIP_DEFLATED)
        data = buffer.getvalue()
    with output.open("xb") as target:
        target.write(data)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source_archive", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument(
        "--json-files", action="store_true", help="Export paths and UTF-8 contents for skill hosts"
    )
    args = parser.parse_args()
    export(args.source_archive, args.output, args.json_files)
