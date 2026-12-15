"""Read-only workspace inspection. Never run manifest commands, Git or network clients."""

from __future__ import annotations

import hashlib
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from ._disk_git import inspect_git
from ._disk_io import (
    FILE_LIMIT,
    SKILL_LIMIT,
    Budget,
    CheckResult,
    Unsafe,
    checked_path,
    document,
    git_ancestors,
    has_git,
    maybe_stat,
    read_regular,
)
from .validator import VISIBILITY_RANK as RANK
from .validator import (
    ValidationResult,
    parse_json_strict,
    validate_document,
)


def _check_symlinks_within(root: Path, boundary: Path, label: str, res: ValidationResult) -> None:
    """Compatibility API; reject internal links as well as escapes."""
    try:
        path = checked_path(root, boundary)
        for _ in Budget().inventory(path):
            pass
    except Unsafe as exc:
        res.errors.append(f"{label} {exc}")
    except OSError:
        res.errors.append(f"{label} unreadable tree")


def _overlap(a: Path, b: Path) -> bool:
    return a.is_relative_to(b) or b.is_relative_to(a)


def _skill(file: Path, name: str, budget: Budget) -> None:
    from ._skill import parse_skill

    budget.spend(checked_path(file).stat().st_size)
    try:
        parse_skill(read_regular(file, SKILL_LIMIT).decode(), name)
    except (ValueError, RecursionError):
        raise Unsafe("Invalid Agent Skills SKILL.md") from None


def _trust(ws: dict, trust: dict | None, res: CheckResult) -> dict:
    signed = {s["id"] for s in ws["skill_sources"] if s["source_type"] == "signed_package"}
    if trust is None:
        if signed:
            res.unknown.append("HZM.TRUST signed sources lack independent local --trust pins")
        return {}
    # Exact equality also rejects workspace additions to a previously trusted signer list.
    policy = {"owner_did", "trusted_publishers", "trusted_issuers"}
    if (
        set(trust) != policy | {"packages"}
        or any(trust[key] != ws.get(key, [] if key != "owner_did" else None) for key in policy)
        or not trust["owner_did"]
        or not isinstance(trust["packages"], dict)
        or set(trust["packages"]) != signed
    ):
        raise Unsafe("Detached owner, signer or package policy does not match workspace")
    return trust["packages"]


def _package(
    src: dict,
    directory: Path,
    ws: dict,
    root: Path,
    pins: dict,
    budget: Budget,
    res: CheckResult,
    now: datetime | None,
) -> int:
    from .validator import version_matches

    raw = read_regular(directory / "harmonizer-package.json")
    budget.spend(len(raw))
    pkg = parse_json_strict(raw.decode())
    validated = validate_document(
        pkg,
        "skill-package.v1.schema.json",
        trusted_publishers=ws.get("trusted_publishers", []),
        now_utc=now,
    )
    res.absorb(validated, "HZM.PACKAGE ")
    if not validated.ok:
        raise Unsafe("Signed manifest validation failed")
    if pins and pins[src["id"]] != {
        "package_id": pkg["package_id"],
        "version": pkg["version"],
        "publisher_did": pkg["provenance"]["publisher_did"],
        "manifest_sha256": hashlib.sha256(raw).hexdigest(),
    }:
        raise Unsafe("Package differs from detached source pin")

    expected = pkg["file_sha256"]
    seen = set()
    for child in budget.inventory(directory):
        rel = child.relative_to(directory).as_posix()
        if rel == "harmonizer-package.json":
            continue
        if rel not in expected:
            raise Unsafe("Package contains unlisted file on disk")
        budget.spend(child.stat().st_size)
        if hashlib.sha256(read_regular(child, FILE_LIMIT)).hexdigest() != expected[rel]:
            raise Unsafe("Package SHA-256 mismatch on disk")
        seen.add(rel)
    if seen != set(expected):
        raise Unsafe("Package listed file missing on disk")
    names = set()
    for skill in pkg["skills"]:
        name, rel = skill["name"], skill["skill_md_path"]
        if name in names or rel not in seen or Path(rel).name != "SKILL.md":
            raise Unsafe("Duplicate skill or unbound SKILL.md")
        names.add(name)
        _skill(directory / rel, name, budget)
    if not set(src["skills"]).issubset(names):
        raise Unsafe("Requested skill absent from signed inventory")

    license_info = pkg["license"]
    visibility = RANK[license_info["visibility"]]
    if RANK[src["visibility"]] > visibility:
        raise Unsafe("Declared source broadens signed license visibility")
    distribution = {"none": 0, "internal_team": 1, "allowed": 2}
    rights = distribution[license_info["redistribution"]]
    receipt_rel = src.get("entitlement_receipt_path")
    if license_info["license_tier"] == "commercial" and not receipt_rel:
        raise Unsafe("Commercial package requires receipt regardless of source label")
    if receipt_rel:
        receipt_path = checked_path(root / receipt_rel, root)
        check_sensitive(receipt_path, root, ws, "private")
        receipt = document(receipt_path)
        validated = validate_document(
            receipt,
            "entitlement-receipt.v1.schema.json",
            trusted_issuers=ws.get("trusted_issuers", []),
            now_utc=now,
        )
        res.absorb(validated, "HZM.RECEIPT ")
        if not validated.ok:
            raise Unsafe("Invalid receipt")
        grant = receipt["grant"]
        if receipt["holder_did"] != ws.get("owner_did"):
            raise Unsafe("Receipt holder differs from workspace owner")
        if grant["package_id"] != pkg["package_id"]:
            raise Unsafe("Receipt covers a different package")
        if not version_matches(pkg["version"], grant["version_range"]):
            raise Unsafe("Receipt does not cover installed version")
        rights = min(rights, distribution[grant["redistribution"]])
        if grant["license_tier"] == "personal_commercial":
            rights = 0
    return rights


def check_sensitive(path: Path, root: Path, ws: dict, visibility: str) -> None:
    """Reconcile the stricter boundary with the real file location, separately from model consent."""
    path = checked_path(path, root)
    if visibility == "local-only" and next(git_ancestors(path), None) is not None:
        raise Unsafe("Local-only file inside Git repository")
    decl = ws.get("workspace_root")
    if decl and decl["git_repo"] and RANK[decl["default_visibility"]] > RANK[visibility]:
        raise Unsafe("Sensitive file under a more public Git workspace")
    for proj in ws.get("projects", []):
        if path.is_relative_to(root / proj["path"]) and RANK[proj["visibility"]] > RANK[visibility]:
            raise Unsafe("Sensitive file under a more public project")
    zone = ws.get("zone")
    if zone and path.is_relative_to(root / zone["local_root"]):
        raise Unsafe("Sensitive file inside Zone")
    for entry in [*ws.get("agent_targets", []), *ws.get("skill_sources", [])]:
        if entry["path"].startswith("${HOME}/"):
            continue
        if path.is_relative_to(root / entry["path"]):
            raise Unsafe("Sensitive file inside skill or target tree")


class Inspector:
    def __init__(
        self, ws: dict, root: Path, result: CheckResult, now: datetime | None, home: Path | None
    ):
        self.ws = ws
        self.root = root
        self.res = result
        self.now = now
        self.home = home
        self.targets: list[Path] = []
        self.projects: dict[Path, int] = {}
        self.git: set[Path] = set()
        self.sources: dict[str, tuple[Path, int, int]] = {}
        self.default: int | None = None
        self.budget = Budget()

    def folder(self, raw: str, *, required: bool = True) -> Path:
        path = checked_path(self.root / raw, self.root)
        st = maybe_stat(path)
        if st is None:
            if required:
                raise Unsafe("Required directory is missing")
            self.res.unknown.append("HZM.PATH prospective directory missing on disk")
        elif not path.is_dir():
            raise Unsafe("Expected a directory on disk")
        return path

    def projects_on_disk(self) -> None:
        root_decl = self.ws.get("workspace_root")
        if root_decl:
            self.default = RANK[root_decl["default_visibility"]]
            if root_decl["git_repo"]:
                self.projects[self.root] = self.default
                self.git.add(self.root)
                if has_git(self.root):
                    inspect_git(self.root, self.root, "workspace_root", self.res)
                else:
                    self.res.unknown.append("HZM.GIT declared root repository missing")
            elif has_git(self.root):
                raise Unsafe("Workspace root declares git_repo=false but .git exists on disk")
        for i, proj in enumerate(self.ws["projects"]):
            label = f"$.projects[{i}]"
            path = self.folder(proj["path"], required=False)
            rank = RANK[proj["visibility"]]
            if path in self.projects and self.projects[path] != rank:
                raise Unsafe("Conflicting project declarations")
            self.projects[path] = rank
            if not rank:
                if next(git_ancestors(path), None) is not None:
                    raise Unsafe(f"local-only {label} has or sits inside a real .git directory")
                if maybe_stat(path):
                    for _ in self.budget.inventory(path):
                        pass
            if proj["git_repo"]:
                self.git.add(path)
                if has_git(path):
                    inspect_git(
                        path, self.root, label, self.res, proj.get("remote_url"), compare=True
                    )
                else:
                    self.res.unknown.append(f"HZM.GIT {label} declared repository missing")
            elif has_git(path) or proj.get("remote_url"):
                raise Unsafe("Unexpected Git repository or remote on non-Git project")
        if next(git_ancestors(self.root), None) is not None and self.root not in self.git:
            self.res.unknown.append("HZM.GIT workspace inside undeclared repository")

    def audience(self, path: Path, declared: int = 0) -> int:
        ranks = [rank for p, rank in self.projects.items() if _overlap(p, path)]
        # A nested project cannot waive an enclosing default on the rest of a destination.
        if not any(path.is_relative_to(p) for p in self.projects):
            if self.default is None:
                raise Unsafe("Target lacks a containing project or root audience")
            ranks.append(self.default)
        return max([declared, *ranks])

    def source(self, src: dict, pins: dict) -> None:
        path = self.folder(src["path"])
        if any(_overlap(path, previous) for previous, _, _ in self.sources.values()):
            raise Unsafe("Overlapping skill sources have ambiguous ownership")
        rank = RANK[src["visibility"]]
        ranks = [r for proj, r in self.projects.items() if _overlap(path, proj)]
        if (
            self.default == 0
            and rank > 0
            and not any(path.is_relative_to(proj) for proj in self.projects)
        ):
            raise Unsafe("Uncovered source under local-only root needs explicit enclosing project")
        if ranks and rank > min(ranks):
            raise Unsafe("Source overlaps stricter project on disk")
        if not rank and next(git_ancestors(path), None) is not None:
            raise Unsafe("Local-only source inside Git repository")
        rights = 2
        if src["source_type"] == "signed_package":
            rights = _package(src, path, self.ws, self.root, pins, self.budget, self.res, self.now)
        else:
            if src.get("entitlement_receipt_path"):
                raise Unsafe("Unbound receipt on unsigned skill source")
            if maybe_stat(path / "harmonizer-package.json"):
                raise Unsafe("Signed manifest in source declared unsigned")
            git_source = src["source_type"] == "git_repo"
            if git_source and not rank:
                raise Unsafe("Local-only source cannot be Git-backed")
            if git_source and has_git(path):
                inspect_git(path, self.root, "skill source", self.res)
            elif git_source and not any(g in self.git for g in git_ancestors(path)):
                self.res.unknown.append("HZM.GIT Git skill source lacks a declared repository")
            for item in self.budget.inventory(path, allow_git_root=git_source):
                if item.name.casefold() == "harmonizer-package.json":
                    raise Unsafe("Signed manifest inside source declared unsigned")
            for name in src["skills"]:
                _skill(path / name / "SKILL.md", name, self.budget)
        self.sources[src["id"]] = path, rank, rights

    def route(self, ids: list[str], dest: Path, audience: int, *, shared: bool) -> None:
        ancestors = set(git_ancestors(dest))
        if ancestors - self.git:
            self.res.unknown.append("HZM.GIT destination inside undeclared Git repository")
        for sid in ids:
            if sid not in self.sources:
                raise Unsafe("Source was not verified")
            path, rank, rights = self.sources[sid]
            if _overlap(path, dest):
                raise Unsafe("Source and destination overlap")
            if rank < audience or (not rank and ancestors):
                raise Unsafe("Source cannot flow to effective destination")
            if rights < 2 and audience >= RANK["commercial"]:
                raise Unsafe("Signed rights do not permit outward distribution")
            if rights == 0 and (shared or ancestors):
                raise Unsafe("Redistribution prohibited for shared or Git-backed route")

    def target(self, target: dict) -> None:
        raw = target["path"]
        if raw.startswith("${HOME}/"):
            if self.home is None:
                self.res.unknown.append("HZM.HOME external HOME destination was not inspected")
                return
            path = checked_path(self.home / raw.split("/", 1)[1], self.home)
            if not maybe_stat(path):
                self.res.unknown.append("HZM.HOME prospective external directory missing")
            elif not path.is_dir():
                raise Unsafe("HOME destination must be a directory")
            if self.root.is_relative_to(path):
                raise Unsafe("HOME destination would cover workspace")
        else:
            path = self.folder(raw, required=False)
        if any(_overlap(path, previous) for previous in self.targets):
            raise Unsafe("Overlapping target directories")
        self.targets.append(path)
        if maybe_stat(path):
            for _ in self.budget.inventory(path):
                pass
        audience = RANK[target["audience"]]
        if path.is_relative_to(self.root):
            audience = self.audience(path, audience)
        zone = self.ws["zone"]
        shared = _overlap(path, self.root / zone["local_root"])
        if shared and zone["storage_adapter"] != "none":
            audience = max(audience, RANK[zone["cloud_audience"]])
        self.route(target["include_sources"], path, audience, shared=shared)

    def zone(self) -> None:
        z = self.ws["zone"]
        path = self.folder(z["local_root"], required=False)
        if maybe_stat(path):
            for _ in self.budget.inventory(path):
                pass
        cloud = z["storage_adapter"] != "none"
        tier = RANK[z["cloud_audience"]] if cloud else 0
        for p, rank in self.projects.items():
            if _overlap(p, path) and (rank > 1 or (cloud and (not rank or rank < tier))):
                raise Unsafe("Zone overlaps incompatible project")
        if cloud:
            if not any(path.is_relative_to(p) for p in self.projects) and (
                not self.default or self.default < tier
            ):
                raise Unsafe("Cloud Zone lacks a compatible enclosing policy")
            for p, rank, rights in self.sources.values():
                if _overlap(p, path) and (not rank or rank < tier or not rights):
                    raise Unsafe("Cloud Zone overlaps restricted source")
        allowed = z["onboarding_include_sources"]
        self.route(allowed, path, tier, shared=True)
        if z.get("onboarding_pack_path"):
            pack = checked_path(self.root / z["onboarding_pack_path"], self.root)
            if maybe_stat(pack) is None:
                self.res.unknown.append("HZM.PACK prospective onboarding pack missing")
            elif not pack.is_file() or pack.stat().st_nlink != 1:
                raise Unsafe("Unsafe onboarding pack file")
            self.route(allowed, pack, self.audience(pack), shared=True)

    @contextmanager
    def stage(self, key: str):
        before = self.res.counts()
        self.res.coverage[key] = "FAIL"
        yield
        self.res.mark(key, before)

    def check(self, trust: dict | None) -> None:
        with self.stage("HZM.TRUST"):
            pins = _trust(self.ws, trust, self.res)
        if trust is None and not self.res.unknown:
            self.res.coverage["HZM.TRUST"] = "NOT_APPLICABLE"
        with self.stage("HZM.PROJECTS"):
            self.projects_on_disk()
        for i, src in enumerate(self.ws["skill_sources"]):
            with self.stage(f"HZM.SOURCE[{i}]"):
                self.source(src, pins)
        for i, target in enumerate(self.ws["agent_targets"]):
            with self.stage(f"HZM.TARGET[{i}]"):
                self.target(target)
        with self.stage("HZM.ZONE"):
            self.zone()


def inspect_workspace_on_disk(
    ws_doc: dict[str, Any],
    workspace_root: Path,
    *,
    now_utc: datetime | None = None,
    trust: dict | None = None,
    home_root: Path | None = None,
) -> CheckResult:
    """Inspect a schema-valid workspace. The CLI verifies detached policy isolation."""
    result = CheckResult(scope="workspace")
    try:
        root = checked_path(workspace_root)
        if not root.is_dir():
            raise Unsafe("Workspace root directory does not exist on disk")
        if home_root is not None:
            if not home_root.is_absolute() or not checked_path(home_root).is_dir():
                raise Unsafe("HOME root must be an absolute directory")
            home_root = checked_path(home_root)
        Inspector(ws_doc, root, result, now_utc, home_root).check(trust)
    except Unsafe as exc:
        result.errors.append(f"HZM.DISK {exc}")
    except (OSError, ValueError, RuntimeError, OverflowError):
        result.errors.append("HZM.DISK invalid or unreadable evidence")
    result.coverage["HZM.DISK"] = result.status
    return result
