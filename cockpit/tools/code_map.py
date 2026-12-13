#!/usr/bin/env python3
"""Read-only structural map of a Python repository: find with the map, verify in the source.

The map records functions, classes, imports and call sites with paths and line
numbers. It is stamped with the Git revision and a SHA-256 hash per file, so a
query can flag any result whose file changed after indexing. Answers are map
lookups built from names, not proof: open the listed lines before relying on them.

Usage:
  python tools/code_map.py index [PATH ...]
  python tools/code_map.py callers <name>
  python tools/code_map.py callees <name>
  python tools/code_map.py impact <file>

Global options go before the subcommand: --repo DIR (default: Git top level of
the current directory) and --map FILE (default: <repo>/.hzm/code_map.json).
Add --json after a query subcommand for machine-readable output.

Standard library only. The tool reads source files and writes only the map file.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCHEMA = "hzm.code_map.v1"
DEFAULT_MAP_RELPATH = Path(".hzm") / "code_map.json"
MODULE_SCOPE = "<module>"

SKIP_DIR_NAMES = frozenset({
    ".git",
    ".hg",
    ".svn",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".tox",
    ".venv",
    "venv",
    "env",
    "node_modules",
    "build",
    "dist",
    "site-packages",
    "local_private",
})

EXIT_OK = 0
EXIT_NO_RESULTS = 1
EXIT_ERROR = 2


# --------------------------------------------------------------------------- helpers


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _git(repo: Path, *args: str) -> str | None:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip()


def git_revision(repo: Path) -> dict[str, Any]:
    rev = _git(repo, "rev-parse", "HEAD")
    if rev is None:
        return {"rev": None, "dirty": None}
    status = _git(repo, "status", "--porcelain", "--untracked-files=no")
    return {"rev": rev, "dirty": bool(status) if status is not None else None}


def default_repo(cwd: Path | None = None) -> Path:
    cwd = cwd or Path.cwd()
    top = _git(cwd, "rev-parse", "--show-toplevel")
    return Path(top).resolve() if top else cwd.resolve()


def module_name(relpath: str) -> str:
    """'tools/where.py' -> 'tools.where'; 'pkg/__init__.py' -> 'pkg'."""
    parts = list(Path(relpath).with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _rel(path: Path, repo: Path) -> str:
    return path.resolve().relative_to(repo).as_posix()


def iter_python_files(repo: Path, paths: list[Path]) -> list[Path]:
    found: set[Path] = set()
    for start in paths:
        start = start if start.is_absolute() else repo / start
        start = start.resolve()
        if start.is_file():
            if start.suffix == ".py":
                found.add(start)
            continue
        for dirpath, dirnames, filenames in os.walk(start):
            dirnames[:] = sorted(
                d for d in dirnames if d not in SKIP_DIR_NAMES and not d.endswith(".egg-info")
            )
            for name in filenames:
                if name.endswith(".py"):
                    found.add(Path(dirpath, name).resolve())
    return sorted(p for p in found if _within(p, repo))


def _within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


# --------------------------------------------------------------------------- indexing


def _dotted(node: ast.AST) -> str | None:
    """Render a call target such as foo, self.bar or a.b.c; None for computed targets."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return f"{base}.{node.attr}" if base else f"?.{node.attr}"
    return None


class _Collector(ast.NodeVisitor):
    def __init__(self, relpath: str) -> None:
        self.relpath = relpath
        self.scope: list[str] = []
        self.defs: list[dict[str, Any]] = []
        self.imports: list[dict[str, Any]] = []
        self.calls: list[dict[str, Any]] = []

    def _current(self) -> str:
        return ".".join(self.scope) if self.scope else MODULE_SCOPE

    def _visit_def(self, node: ast.AST, kind: str) -> None:
        name = node.name  # type: ignore[attr-defined]
        # Decorators and defaults run in the enclosing scope.
        for deco in node.decorator_list:  # type: ignore[attr-defined]
            self.visit(deco)
        if kind != "class":
            args = node.args  # type: ignore[attr-defined]
            for default in [*args.defaults, *args.kw_defaults]:
                if default is not None:
                    self.visit(default)
        else:
            for base in [*node.bases, *node.keywords]:  # type: ignore[attr-defined]
                self.visit(base)
        qualname = ".".join([*self.scope, name])
        self.defs.append({
            "name": name,
            "qualname": qualname,
            "kind": kind,
            "file": self.relpath,
            "line": node.lineno,  # type: ignore[attr-defined]
            "end_line": getattr(node, "end_lineno", node.lineno),  # type: ignore[attr-defined]
        })
        self.scope.append(name)
        for stmt in node.body:  # type: ignore[attr-defined]
            self.visit(stmt)
        self.scope.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_def(node, "method" if self._in_class() else "function")

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_def(node, "method" if self._in_class() else "function")

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._visit_def(node, "class")

    def _in_class(self) -> bool:
        if not self.scope:
            return False
        qual = ".".join(self.scope)
        return any(d["qualname"] == qual and d["kind"] == "class" for d in self.defs)

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self.imports.append({
                "file": self.relpath,
                "line": node.lineno,
                "module": alias.name,
                "name": None,
                "asname": alias.asname,
                "level": 0,
            })

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        for alias in node.names:
            self.imports.append({
                "file": self.relpath,
                "line": node.lineno,
                "module": node.module or "",
                "name": alias.name,
                "asname": alias.asname,
                "level": node.level,
            })

    def visit_Call(self, node: ast.Call) -> None:
        target = _dotted(node.func)
        if target is not None:
            self.calls.append({
                "file": self.relpath,
                "line": node.lineno,
                "caller": self._current(),
                "callee": target,
                "name": target.rsplit(".", 1)[-1],
            })
        self.generic_visit(node)


def index_repo(repo: Path, paths: list[Path] | None = None) -> dict[str, Any]:
    repo = repo.resolve()
    files: dict[str, dict[str, Any]] = {}
    defs: list[dict[str, Any]] = []
    imports: list[dict[str, Any]] = []
    calls: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    for path in iter_python_files(repo, paths or [repo]):
        relpath = _rel(path, repo)
        raw = path.read_bytes()
        files[relpath] = {
            "sha256": hashlib.sha256(raw).hexdigest(),
            "module": module_name(relpath),
        }
        try:
            tree = ast.parse(raw, filename=relpath)
        except (SyntaxError, ValueError) as exc:
            errors.append({
                "file": relpath,
                "line": getattr(exc, "lineno", None),
                "error": f"{type(exc).__name__}: {getattr(exc, 'msg', exc)}",
            })
            continue
        collector = _Collector(relpath)
        collector.visit(tree)
        defs.extend(collector.defs)
        imports.extend(collector.imports)
        calls.extend(collector.calls)

    git = git_revision(repo)
    return {
        "schema": SCHEMA,
        "indexed_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "git_rev": git["rev"],
        "git_dirty": git["dirty"],
        "paths": sorted({_rel(p if p.is_absolute() else repo / p, repo) or "." for p in (paths or [repo])}),
        "files": files,
        "defs": defs,
        "imports": imports,
        "calls": calls,
        "errors": errors,
    }


def write_map(data: dict[str, Any], map_path: Path) -> None:
    map_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = map_path.with_suffix(map_path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, map_path)


def load_map(map_path: Path) -> dict[str, Any]:
    data = json.loads(map_path.read_text(encoding="utf-8"))
    if data.get("schema") != SCHEMA:
        raise ValueError(f"{map_path} has schema {data.get('schema')!r}, expected {SCHEMA!r}")
    return data


# --------------------------------------------------------------------------- staleness


class Freshness:
    """Rehashes files lazily at query time and caches the verdict per file."""

    def __init__(self, repo: Path, data: dict[str, Any]) -> None:
        self.repo = repo
        self.files = data["files"]
        self._cache: dict[str, str | None] = {}

    def stale_reason(self, relpath: str) -> str | None:
        if relpath not in self._cache:
            self._cache[relpath] = self._check(relpath)
        return self._cache[relpath]

    def _check(self, relpath: str) -> str | None:
        path = self.repo / relpath
        if not path.is_file():
            return "file missing"
        expected = self.files.get(relpath, {}).get("sha256")
        if expected is None:
            return "not in map"
        return None if _sha256(path) == expected else "changed since indexing"


# --------------------------------------------------------------------------- queries


def _match_name(entry_name: str, entry_dotted: str, query: str) -> bool:
    if "." in query:
        return entry_dotted == query or entry_dotted.endswith("." + query)
    return entry_name == query


def find_callers(data: dict[str, Any], name: str) -> list[dict[str, Any]]:
    hits = [c for c in data["calls"] if _match_name(c["name"], c["callee"], name)]
    return sorted(hits, key=lambda c: (c["file"], c["line"]))


def find_defs(data: dict[str, Any], name: str) -> list[dict[str, Any]]:
    if "." in name:
        hits = [d for d in data["defs"] if d["qualname"] == name or d["qualname"].endswith("." + name)]
    else:
        hits = [d for d in data["defs"] if d["name"] == name]
    return sorted(hits, key=lambda d: (d["file"], d["line"]))


def find_callees(data: dict[str, Any], name: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    defs = find_defs(data, name)
    calls: list[dict[str, Any]] = []
    for d in defs:
        if d["kind"] == "class":
            continue
        calls.extend(
            c for c in data["calls"] if c["file"] == d["file"] and c["caller"] == d["qualname"]
        )
    calls.sort(key=lambda c: (c["file"], c["line"]))
    return defs, calls


def _import_targets(imp: dict[str, Any], importer_module: str, is_package: bool = False) -> list[str]:
    """Absolute dotted modules an import statement could refer to."""
    if imp["level"]:
        base = importer_module.split(".") if importer_module else []
        # One dot means the importer's own package: a module's parent, or the
        # package itself for __init__.py. Each extra dot climbs one level.
        keep = len(base) - imp["level"] + (1 if is_package else 0)
        base = base[: max(keep, 0)]
        prefix = ".".join([*base, imp["module"]] if imp["module"] else base)
    else:
        prefix = imp["module"]
    targets = [prefix] if prefix else []
    if imp["name"] and imp["name"] != "*":
        targets.append(f"{prefix}.{imp['name']}" if prefix else imp["name"])
    return targets


def _module_matches(target: str, module: str) -> bool:
    """True if `target` names `module` exactly or by a trailing dotted suffix.

    Suffix matching covers scripts imported from their own directory
    (tools/where.py imported as `where`), at the cost of possible false positives.
    """
    return target == module or module.endswith("." + target)


def find_impact(data: dict[str, Any], relpath: str) -> dict[str, Any]:
    info = data["files"].get(relpath)
    if info is None:
        raise KeyError(relpath)
    module = info["module"]
    own_defs = [d for d in data["defs"] if d["file"] == relpath]
    top_level = {d["name"] for d in own_defs if "." not in d["qualname"]}

    importers: list[dict[str, Any]] = []
    for imp in data["imports"]:
        if imp["file"] == relpath:
            continue
        importer_module = data["files"].get(imp["file"], {}).get("module", "")
        is_pkg = imp["file"].endswith("__init__.py")
        if any(_module_matches(t, module) for t in _import_targets(imp, importer_module, is_pkg)):
            importers.append(imp)
    importers.sort(key=lambda i: (i["file"], i["line"]))

    # Names each import binds in the importing file: a module prefix (where.X)
    # or an imported symbol (load, Store.method).
    module_prefixes: dict[str, set[str]] = {}
    symbols: dict[str, set[str]] = {}
    for imp in importers:
        if imp["name"] is None:
            module_prefixes.setdefault(imp["file"], set()).add(imp["asname"] or imp["module"])
        elif imp["name"] == "*":
            symbols.setdefault(imp["file"], set()).update(top_level)
        elif imp["name"] in top_level:
            symbols.setdefault(imp["file"], set()).add(imp["asname"] or imp["name"])
        else:  # `from pkg import module`
            module_prefixes.setdefault(imp["file"], set()).add(imp["asname"] or imp["name"])

    def _calls_into(call: dict[str, Any]) -> bool:
        callee = call["callee"]
        for prefix in module_prefixes.get(call["file"], ()):
            if callee.startswith(prefix + ".") and callee[len(prefix) + 1:].split(".")[0] in top_level:
                return True
        return any(
            callee == sym or callee.startswith(sym + ".") for sym in symbols.get(call["file"], ())
        )

    call_sites = [c for c in data["calls"] if _calls_into(c)]
    call_sites.sort(key=lambda c: (c["file"], c["line"]))
    return {"module": module, "defs": own_defs, "importers": importers, "call_sites": call_sites}


# --------------------------------------------------------------------------- output


def _header(data: dict[str, Any], map_path: Path, repo: Path) -> list[str]:
    rev = data.get("git_rev")
    rev_text = rev[:12] if rev else "no git revision"
    if data.get("git_dirty"):
        rev_text += " + uncommitted edits"
    lines = [
        f"Map lookup from {map_path} (indexed {data.get('indexed_at')} at {rev_text}).",
        "Names are matched textually, not resolved: open the listed lines to verify against source.",
    ]
    current = git_revision(repo)["rev"]
    if rev and current and current != rev:
        lines.append(
            f"WARNING: HEAD is now {current[:12]}; files added since indexing are absent. "
            "Re-run `index` for a fresh map."
        )
    return lines


def _tag(fresh: Freshness, relpath: str) -> str:
    reason = fresh.stale_reason(relpath)
    return f"  [STALE: {reason}]" if reason else ""


def _with_stale(fresh: Freshness, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for row in rows:
        row = dict(row)
        row["stale"] = fresh.stale_reason(row["file"])
        out.append(row)
    return out


def _footer(fresh: Freshness, files: set[str]) -> list[str]:
    stale = sorted(f for f in files if fresh.stale_reason(f))
    if not stale:
        return []
    return [
        f"{len(stale)} file(s) changed since indexing: {', '.join(stale)}. "
        "Their line numbers may be wrong; read the source or re-run `index`."
    ]


def _emit(lines: list[str]) -> None:
    sys.stdout.write("\n".join(lines) + "\n")


def _json_payload(data: dict[str, Any], map_path: Path, query: dict[str, Any], **results: Any) -> dict[str, Any]:
    return {
        "source": "code_map",
        "note": "Map lookup by name; verify each file:line in the source before relying on it.",
        "map": str(map_path),
        "git_rev": data.get("git_rev"),
        "indexed_at": data.get("indexed_at"),
        "query": query,
        **results,
    }


def cmd_index(args: argparse.Namespace) -> int:
    repo: Path = args.repo
    paths = [Path(p) for p in args.paths] if args.paths else None
    if paths:
        for p in paths:
            full = (p if p.is_absolute() else repo / p).resolve()
            if not full.exists():
                print(f"error: {p} does not exist under {repo}", file=sys.stderr)
                return EXIT_ERROR
            if not _within(full, repo):
                print(f"error: {p} is outside {repo}", file=sys.stderr)
                return EXIT_ERROR
    data = index_repo(repo, paths)
    write_map(data, args.map)
    rev = (data["git_rev"] or "no git revision")[:12]
    print(
        f"Indexed {len(data['files'])} files at {rev}: {len(data['defs'])} definitions, "
        f"{len(data['imports'])} imports, {len(data['calls'])} call sites -> {args.map}"
    )
    for err in data["errors"]:
        print(f"  skipped {err['file']}:{err['line']} ({err['error']})")
    return EXIT_OK


def _load(args: argparse.Namespace) -> tuple[dict[str, Any], Freshness] | None:
    if not args.map.is_file():
        print(f"error: no map at {args.map}. Run `code_map.py index` first.", file=sys.stderr)
        return None
    try:
        data = load_map(args.map)
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return None
    return data, Freshness(args.repo, data)


def cmd_callers(args: argparse.Namespace) -> int:
    loaded = _load(args)
    if loaded is None:
        return EXIT_ERROR
    data, fresh = loaded
    hits = find_callers(data, args.name)
    if args.json:
        _emit([json.dumps(_json_payload(
            data, args.map, {"callers": args.name}, call_sites=_with_stale(fresh, hits)
        ), indent=1)])
        return EXIT_OK if hits else EXIT_NO_RESULTS
    lines = _header(data, args.map, args.repo)
    if not hits:
        lines.append(f"No call sites of `{args.name}` in the map. Absence here is not proof: "
                     "dynamic calls, getattr and aliases are invisible.")
        _emit(lines)
        return EXIT_NO_RESULTS
    lines.append(f"{len(hits)} call site(s) of `{args.name}`. Open these lines:")
    for c in hits:
        lines.append(f"  {c['file']}:{c['line']}  {c['callee']}()  in {c['caller']}{_tag(fresh, c['file'])}")
    lines.extend(_footer(fresh, {c["file"] for c in hits}))
    _emit(lines)
    return EXIT_OK


def cmd_callees(args: argparse.Namespace) -> int:
    loaded = _load(args)
    if loaded is None:
        return EXIT_ERROR
    data, fresh = loaded
    defs, calls = find_callees(data, args.name)
    if args.json:
        _emit([json.dumps(_json_payload(
            data, args.map, {"callees": args.name},
            definitions=_with_stale(fresh, defs), call_sites=_with_stale(fresh, calls),
        ), indent=1)])
        return EXIT_OK if defs else EXIT_NO_RESULTS
    lines = _header(data, args.map, args.repo)
    if not defs:
        lines.append(f"No definition named `{args.name}` in the map.")
        _emit(lines)
        return EXIT_NO_RESULTS
    lines.append(f"{len(defs)} definition(s) of `{args.name}`. Open these lines:")
    for d in defs:
        lines.append(f"  {d['file']}:{d['line']}-{d['end_line']}  {d['kind']} {d['qualname']}{_tag(fresh, d['file'])}")
    if calls:
        lines.append(f"{len(calls)} call(s) made directly inside (nested defs listed separately):")
        for c in calls:
            lines.append(f"  {c['file']}:{c['line']}  {c['callee']}()  from {c['caller']}{_tag(fresh, c['file'])}")
    else:
        lines.append("No calls recorded inside these definitions.")
    lines.extend(_footer(fresh, {d["file"] for d in defs}))
    _emit(lines)
    return EXIT_OK


def cmd_impact(args: argparse.Namespace) -> int:
    loaded = _load(args)
    if loaded is None:
        return EXIT_ERROR
    data, fresh = loaded
    target = Path(args.file)
    full = (target if target.is_absolute() else args.repo / target).resolve()
    if not _within(full, args.repo):
        print(f"error: {args.file} is outside {args.repo}", file=sys.stderr)
        return EXIT_ERROR
    relpath = _rel(full, args.repo)
    try:
        result = find_impact(data, relpath)
    except KeyError:
        print(f"error: {relpath} is not in the map. Index it first.", file=sys.stderr)
        return EXIT_ERROR
    if args.json:
        _emit([json.dumps(_json_payload(
            data, args.map, {"impact": relpath}, module=result["module"],
            target_stale=fresh.stale_reason(relpath),
            importers=_with_stale(fresh, result["importers"]),
            call_sites=_with_stale(fresh, result["call_sites"]),
        ), indent=1)])
        return EXIT_OK if result["importers"] else EXIT_NO_RESULTS
    lines = _header(data, args.map, args.repo)
    lines.append(
        f"Impact of {relpath} (module `{result['module']}`, "
        f"{len(result['defs'])} definitions){_tag(fresh, relpath)}."
    )
    if not result["importers"]:
        lines.append("No indexed file imports it. Entry-point scripts and dynamic imports are invisible.")
        _emit(lines)
        return EXIT_NO_RESULTS
    lines.append(f"{len(result['importers'])} import(s). Open these lines:")
    for i in result["importers"]:
        what = f"from {'.' * i['level']}{i['module']} import {i['name']}" if i["name"] else f"import {i['module']}"
        lines.append(f"  {i['file']}:{i['line']}  {what}{_tag(fresh, i['file'])}")
    if result["call_sites"]:
        lines.append(f"{len(result['call_sites'])} call(s) to its top-level names in those files:")
        for c in result["call_sites"]:
            lines.append(f"  {c['file']}:{c['line']}  {c['callee']}()  in {c['caller']}{_tag(fresh, c['file'])}")
    files = {relpath} | {i["file"] for i in result["importers"]}
    lines.extend(_footer(fresh, files))
    _emit(lines)
    return EXIT_OK


# --------------------------------------------------------------------------- CLI


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="code_map.py",
        description="Read-only structural map of Python code. Find with the map, verify in the source.",
    )
    ap.add_argument("--repo", type=Path, default=None, help="repository root (default: Git top level of cwd)")
    ap.add_argument("--map", type=Path, default=None, help="map file (default: <repo>/.hzm/code_map.json)")
    sub = ap.add_subparsers(dest="command", required=True)

    p = sub.add_parser("index", help="index Python files into the map")
    p.add_argument("paths", nargs="*", help="files or directories under the repo (default: whole repo)")
    p.set_defaults(func=cmd_index)

    p = sub.add_parser("callers", help="call sites of a function or method name")
    p.add_argument("name", help="bare name (find) or dotted suffix (where.find, self.save)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_callers)

    p = sub.add_parser("callees", help="calls made inside a function, method or class body")
    p.add_argument("name", help="bare name or dotted qualname (Class.method)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_callees)

    p = sub.add_parser("impact", help="files that import a file, and their calls into it")
    p.add_argument("file", help="path to an indexed file")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_impact)
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    args.repo = (args.repo.resolve() if args.repo else default_repo())
    args.map = (args.map if args.map else args.repo / DEFAULT_MAP_RELPATH).resolve()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
