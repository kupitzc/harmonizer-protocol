"""Draft 2020-12 JSON Schema, Ed25519, RFC 8785 JCS, and SPEC.md §7 conformance validator.

Strictly read-only and zero-echo: no raw user-supplied values, non-schema keys,
duplicate keys, or raw exception payloads are ever printed in error messages.
"""

from __future__ import annotations

import base64
import copy
import json
import math
import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import rfc8785
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from jsonschema import Draft202012Validator, FormatChecker
from packaging.licenses import canonicalize_license_expression
from semantic_version import NpmSpec, Version

VISIBILITY_RANK: dict[str, int] = {
    "local-only": 0,
    "private": 1,
    "commercial": 2,
    "public": 3,
}

WINDOWS_RESERVED_NAMES: set[str] = {
    "con",
    "prn",
    "aux",
    "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}

ALLOWED_HOME_SKILL_PREFIXES: tuple[str, ...] = (
    "${HOME}/.claude/skills",
    "${HOME}/.agents/skills",
    "${HOME}/.codex/skills",
    "${HOME}/.cursor/skills",
    "${HOME}/.gemini/skills",
)

SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("pem-private-key", re.compile("BEGIN " + "(?:RSA |EC |OPENSSH |ENCRYPTED )?" + "PRIVATE KEY")),
    ("github-token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)" + r"_[A-Za-z0-9]{20,}\b")),
    ("github-pat", re.compile(r"\bgithub_pat" + r"_[A-Za-z0-9_]{20,}\b")),
    ("api-key-sk", re.compile(r"\bsk" + r"-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}\b")),
    ("aws-access-key", re.compile(r"\bAKIA" + r"[0-9A-Z]{16}\b")),
    ("google-api-key", re.compile(r"\bAIza" + r"[0-9A-Za-z_-]{35}\b")),
    ("gitlab-pat", re.compile(r"\bglpat" + r"-[A-Za-z0-9_-]{20,}\b")),
    ("slack-token", re.compile(r"\bxox[baprs]" + r"-[A-Za-z0-9-]{10,}\b")),
    ("bearer-token", re.compile(r"\bBearer\s+[A-Za-z0-9._-]{20,}\b")),
]

PERSONAL_PATH_PATTERN = re.compile(
    r"(?:[a-z]:\\users\\|/users/|/home/|%userprofile%)", re.IGNORECASE
)

B58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
B58_INDEX = {ch: idx for idx, ch in enumerate(B58_ALPHABET)}

SCHEMA_VERSION_TO_FILE: dict[str, str] = {
    "harmonizer.workspace.v1": "workspace-manifest.v1.schema.json",
    "harmonizer.skill_package.v1": "skill-package.v1.schema.json",
    "harmonizer.entitlement.v1": "entitlement-receipt.v1.schema.json",
    "harmonizer.zone_mission.v1": "zone-mission-lock.v1.schema.json",
    "harmonizer.identity.v1": "human-identity-boundary.v1.schema.json",
    "harmonizer.knowledge_graph.v2": "knowledge-graph.v2.schema.json",
    "harmonizer.cognition_profile.v1": "cognition-profile.v1.schema.json",
}


@dataclass
class ValidationResult:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return len(self.errors) == 0


def get_schemas_dir() -> Path:
    """Locate bundled schemas locally (zero network fetches)."""
    pkg_schemas = Path(__file__).resolve().parent / "schemas"
    if pkg_schemas.is_dir():
        return pkg_schemas
    repo_schemas = Path(__file__).resolve().parents[2] / "schemas"
    if repo_schemas.is_dir():
        return repo_schemas
    raise FileNotFoundError("Bundled Harmonizer Protocol schemas directory not found")


def _bound(value: Any, depth=0, *, signing=False) -> None:
    if depth > 48:
        raise ValueError("Nesting limit exceeded")
    if isinstance(value, (dict, list)):
        if len(value) > 4096:
            raise ValueError("Collection limit exceeded")
        for child in value:
            _bound(child, depth + 1, signing=signing)
            if isinstance(value, dict):
                if not isinstance(child, str):
                    raise TypeError("Non-text key")
                _bound(value[child], depth + 1, signing=signing)
    elif isinstance(value, str):
        if len(value) > 131072 or any(0xD800 <= ord(c) <= 0xDFFF for c in value):
            raise ValueError("Unsupported string")
    elif isinstance(value, int) and abs(value) > (2**53 - 1):
        raise ValueError("Unsafe integer rejected")
    elif isinstance(value, float):
        if signing:
            raise TypeError("Floating-point numbers forbidden in signed records")
        if not math.isfinite(value):
            raise ValueError("Non-finite observed value rejected")
    elif value is not None and not isinstance(value, int):
        raise ValueError("Unknown JSON type")


def parse_json_strict(raw: str) -> Any:
    """Parse JSON while rejecting duplicate keys and non-finite numbers without echoing keys/values."""

    def _no_dups(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in pairs:
            if k in out:
                raise ValueError("Duplicate JSON object key rejected")
            out[k] = v
        return out

    def _reject_constant(_val: str) -> Any:
        raise ValueError("Non-finite JSON constant rejected")

    def _finite_float(raw_num: str) -> float:
        val = float(raw_num)
        if not math.isfinite(val):
            raise ValueError("Non-finite JSON number rejected")
        return val

    try:
        if len(raw) > 4 * 1024 * 1024:
            raise ValueError("JSON size exceeded")
        result = json.loads(
            raw,
            object_pairs_hook=_no_dups,
            parse_constant=_reject_constant,
            parse_float=_finite_float,
        )
        _bound(result)
        return result
    except (RecursionError, OverflowError):
        raise ValueError("Invalid JSON limits") from None
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON syntax at line {exc.lineno}, column {exc.colno}") from None


def load_json_file(path: Path) -> Any:
    if not path.is_file() or path.is_symlink():
        raise ValueError("Regular file required")
    with path.open("rb") as f:
        data = f.read(4 * 1024 * 1024 + 1)
    if len(data) > 4 * 1024 * 1024:
        raise ValueError("JSON size exceeded")
    return parse_json_strict(data.decode("utf-8"))


def collect_schema_keys(schema: Any) -> set[str]:
    """Collect all property names explicitly declared in a JSON Schema (for zero-echo path formatting)."""
    keys: set[str] = set()
    if isinstance(schema, dict):
        props = schema.get("properties")
        if isinstance(props, dict):
            keys.update(k for k in props if isinstance(k, str))
        for v in schema.values():
            keys.update(collect_schema_keys(v))
    elif isinstance(schema, list):
        for item in schema:
            keys.update(collect_schema_keys(item))
    return keys


def format_safe_path(parts: Iterable[str | int], known_keys: set[str]) -> str:
    """Render a JSON path using schema-known property names only; mask unknown/map keys."""
    out = "$"
    for part in parts:
        if isinstance(part, int):
            out += f"[{part}]"
        elif part in known_keys:
            out += f".{part}"
        else:
            out += ".<redacted-key>"
    return out


@lru_cache(maxsize=16)
def load_schema_validator(schema_name: str) -> tuple[Draft202012Validator, set[str]]:
    if schema_name not in SCHEMA_VERSION_TO_FILE.values():
        raise ValueError("Unsupported schema")
    schema = load_json_file(get_schemas_dir() / schema_name)
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema, format_checker=FormatChecker()), collect_schema_keys(schema)


def detect_schema_name(doc: Any) -> str | None:
    if not isinstance(doc, dict):
        return None
    sv = doc.get("schema_version")
    if isinstance(sv, str):
        return SCHEMA_VERSION_TO_FILE.get(sv)
    return None


def b58encode(data: bytes) -> str:
    num = int.from_bytes(data, "big")
    chars: list[str] = []
    while num > 0:
        num, rem = divmod(num, 58)
        chars.append(B58_ALPHABET[rem])
    pad = len(data) - len(data.lstrip(b"\x00"))
    return ("1" * pad) + "".join(reversed(chars))


def b58decode(data: str) -> bytes:
    num = 0
    for ch in data:
        if ch not in B58_INDEX:
            raise ValueError("Invalid base58btc character")
        num = num * 58 + B58_INDEX[ch]
    raw = num.to_bytes((num.bit_length() + 7) // 8, "big") if num else b""
    pad = len(data) - len(data.lstrip("1"))
    return (b"\x00" * pad) + raw


def decode_ed25519_did_key(did: str) -> Ed25519PublicKey:
    if len(did) != 56 or not did.startswith("did:key:z"):
        raise ValueError("Unsupported DID format; expected Ed25519 did:key")
    decoded = b58decode(did[len("did:key:z") :])
    if len(decoded) != 34 or decoded[:2] != b"\xed\x01":
        raise ValueError("DID is not a valid Ed25519 multicodec did:key")
    return Ed25519PublicKey.from_public_bytes(decoded[2:])


def jcs_serialize(obj: Any) -> str:
    return jcs_bytes(obj).decode("utf-8")


def jcs_bytes(obj: Any) -> bytes:
    """M1 signatures use the integer-only subset of RFC 8785."""
    _bound(obj, signing=True)
    return rfc8785.dumps(obj)


def _range(expression: str) -> NpmSpec:
    if expression == "*":
        return NpmSpec("*")
    if len(expression) > 256 or not expression.isascii():
        raise ValueError("Invalid version range")
    terms = expression.split(" ")
    if len(terms) > 8:
        raise ValueError("Too many comparators")
    for term in terms:
        m = re.fullmatch(r"(?:>=|<=|>|<|~|\^)?([0-9][0-9a-zA-Z.-]*)", term)
        if not m or str(Version(m[1])) != m[1]:
            raise ValueError("Invalid version comparator")
    return NpmSpec(expression)


def version_matches(version: str, version_range: str) -> bool:
    try:
        return _range(version_range).match(Version(version))
    except (ValueError, TypeError):
        return False


def https_url(value: str) -> bool:
    try:
        url = urlsplit(value)
        return (
            value.startswith("https://")
            and bool(url.hostname)
            and url.username is None
            and all(c not in value for c in ("#", "?", "\\"))
            and value.isascii()
            and all(32 < ord(c) < 127 for c in value)
            and url.port != 0
            and "%" not in url.netloc
        )
    except (TypeError, ValueError, AttributeError):
        return False


def verify_ed25519_envelope(
    doc: dict[str, Any], did: str, domain_prefix: str, sig_path: tuple[str, str]
) -> str | None:
    try:
        pub = decode_ed25519_did_key(did)
        sig_b64 = doc[sig_path[0]][sig_path[1]]
        sig = base64.urlsafe_b64decode(sig_b64 + "==")
        canonical = base64.urlsafe_b64encode(sig).decode()
        if len(sig) != 64 or sig_b64 not in (canonical, canonical.rstrip("=")):
            raise ValueError("Invalid signature encoding")
        unsigned = copy.deepcopy(doc)
        unsigned[sig_path[0]].pop(sig_path[1], None)
        payload = domain_prefix.encode("utf-8") + jcs_bytes(unsigned)
        pub.verify(sig, payload)
        return None
    except (TypeError, ValueError, KeyError, InvalidSignature):
        return f"Ed25519 signature verification failed for {sig_path[0]}"


def iter_strings(obj: Any, path_parts: tuple[str | int, ...] = ()):
    if isinstance(obj, str):
        yield path_parts, obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            next_parts = (*path_parts, k)
            yield next_parts, k
            yield from iter_strings(v, next_parts)
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            yield from iter_strings(item, (*path_parts, idx))


def check_safe_path(
    raw: str,
    *,
    allow_home_skills: bool = False,
    is_target: bool = False,
    allow_root_dot: bool = False,
) -> list[str]:
    """Enforce SPEC §3.1 segment-level path safety (never echoes raw path)."""
    errors: list[str] = []
    if not isinstance(raw, str) or not raw or len(raw) > 4096:
        return ["Empty or non-string path"]
    if allow_root_dot and not is_target and raw == ".":
        return []
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        errors.append("Path contains ASCII control character")
    if "\\" in raw or ":" in raw or "%" in raw:
        errors.append("Path contains forbidden separator or variable character")

    rest = raw
    if raw.startswith("${HOME}/"):
        if not allow_home_skills:
            errors.append("${HOME} prefix not permitted for this path field")
            return errors
        if not any(raw == p or raw.startswith(p + "/") for p in ALLOWED_HOME_SKILL_PREFIXES):
            errors.append("${HOME} target path outside allowlisted agent skill directories")
            return errors
        rest = raw[len("${HOME}/") :]
    elif "$" in raw or raw.startswith(("~", "/")):
        errors.append("Path must be relative (no absolute, tilde, or unallowed variable prefix)")
        return errors

    if "$" in rest or any(c in rest for c in '<>"|?*'):
        errors.append("Unsupported portable path")
    if is_target and rest in (".", ""):
        errors.append("Target path cannot be workspace root")

    for seg in rest.split("/"):
        if seg in ("", ".", ".."):
            errors.append("Path contains empty, dot, or parent-traversal segment")
            break
        if seg.endswith((".", " ")):
            errors.append("Path segment has trailing dot or space")
            break
        stem = unicodedata.normalize("NFKC", seg.split(".", 1)[0]).rstrip().casefold()
        if stem in WINDOWS_RESERVED_NAMES:
            errors.append("Path segment uses reserved Windows device name")
            break
        if is_target and seg.casefold() in (".git", ".ssh"):
            errors.append("Target path cannot write into .git or .ssh")
            break
    return errors


def norm_rel(path: str) -> str:
    if path == ".":
        return ""
    return "/".join(
        unicodedata.normalize("NFC", seg).casefold() for seg in path.strip("/").split("/")
    )


def path_contains(parent: str, child: str) -> bool:
    p = norm_rel(parent)
    c = norm_rel(child)
    if p == "":
        return True
    return c == p or c.startswith(p + "/")


def _contains_exact(parent, child):
    return parent == "." or child == parent or child.startswith(parent + "/")


def path_overlaps(a: str, b: str) -> bool:
    return path_contains(a, b) or path_contains(b, a)


def parse_iso_utc(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def scan_secrets_and_paths(doc: Any, safe_keys: set[str]) -> list[str]:
    """Run zero-echo defense-in-depth secret, URL userinfo, and personal machine-path checks."""
    errors: list[str] = []
    for path_parts, text in iter_strings(doc):
        safe_loc = format_safe_path(path_parts, safe_keys)
        for label, pat in SECRET_PATTERNS:
            if pat.search(text):
                errors.append(f"Raw secret pattern detected ({label}) at {safe_loc}")
        if PERSONAL_PATH_PATTERN.search(text):
            errors.append(f"Hardcoded personal machine path detected at {safe_loc}")
        for match in re.finditer(r"""(?:https?|ssh)://[^\s"'<>]*""", text, re.IGNORECASE):
            try:
                parsed = urlsplit(match[0])
                if not parsed.hostname or parsed.port == 0:
                    raise ValueError
                if parsed.password is not None or (
                    parsed.username is not None and parsed.scheme != "ssh"
                ):
                    errors.append(
                        f"URL contains forbidden embedded userinfo credentials at {safe_loc}"
                    )
            except ValueError:
                errors.append(f"Malformed URL at {safe_loc}")
    return errors


def _pins(pins, role):
    if not isinstance(pins, list) or not pins:
        return False
    seen = set()
    for pin in pins:
        if not isinstance(pin, dict) or not isinstance(pin.get(role), str) or pin[role] in seen:
            return False
        seen.add(pin[role])
        items = pin.get("allowed_packages")
        if (
            not isinstance(items, list)
            or not items
            or not all(isinstance(v, str) and v for v in items)
        ):
            return False
    return True


def check_semantics(doc, **options):
    """Fail closed on malformed direct API calls, including pre-schema inputs."""
    try:
        _bound(doc)
        return _semantics(doc, **options)
    except (
        KeyError,
        TypeError,
        ValueError,
        OverflowError,
        IndexError,
        AttributeError,
        RecursionError,
    ):
        return ValidationResult(errors=["Invalid semantic input"])


def _semantics(
    doc: dict[str, Any],
    *,
    known_keys: set[str] | None = None,
    trusted_publishers: list[dict[str, Any]] | None = None,
    trusted_issuers: list[dict[str, Any]] | None = None,
    now_utc: datetime | None = None,
    include_secret_scan: bool = True,
) -> ValidationResult:
    """Enforce all SPEC.md §7 mandatory conformance checks (strict zero-echo error formatting)."""
    safe_keys = known_keys or set()
    res = ValidationResult()
    if include_secret_scan:
        res.errors.extend(scan_secrets_and_paths(doc, safe_keys))

    check_time = now_utc if now_utc is not None else datetime.now(UTC)
    sv = doc.get("schema_version")

    for parts, text in iter_strings(doc):
        if (
            parts
            and text != parts[-1]
            and parts[-1]
            in {"owner_did", "human_did", "publisher_did", "issuer_did", "holder_did", "did"}
        ):
            try:
                decode_ed25519_did_key(text)
            except ValueError:
                res.errors.append("Malformed Ed25519 did:key")
    # 1. Workspace manifest
    if sv == "harmonizer.workspace.v1":
        seen_pub_dids: set[str] = set()
        for tp in doc.get("trusted_publishers", []):
            if tp["publisher_did"] in seen_pub_dids:
                res.errors.append("Duplicate publisher_did in trusted_publishers")
            seen_pub_dids.add(tp["publisher_did"])

        seen_iss_dids: set[str] = set()
        for ti in doc.get("trusted_issuers", []):
            if ti["issuer_did"] in seen_iss_dids:
                res.errors.append("Duplicate issuer_did in trusted_issuers")
            seen_iss_dids.add(ti["issuer_did"])

        projects = doc.get("projects", [])
        proj_ids: set[str] = set()
        for proj in projects:
            pid = proj["id"]
            if pid in proj_ids:
                res.errors.append("Duplicate project id")
            proj_ids.add(pid)
            res.errors.extend(check_safe_path(proj["path"], allow_root_dot=True))

        ws_root = doc.get("workspace_root")
        effective_projects = list(projects)
        if ws_root and ws_root.get("git_repo"):
            effective_projects.append(
                {
                    "id": "__workspace_root__",
                    "path": ".",
                    "visibility": ws_root["default_visibility"],
                    "git_repo": True,
                }
            )
        non_git_root_rank: int | None = (
            VISIBILITY_RANK[ws_root["default_visibility"]]
            if ws_root and not ws_root.get("git_repo")
            else None
        )

        # Project nesting: no stricter project inside a more public project, and no Git <-> local-only overlap
        for child_idx, child in enumerate(effective_projects):
            for parent_idx, parent in enumerate(effective_projects):
                if parent_idx == child_idx:
                    continue
                if path_contains(parent["path"], child["path"]):
                    if VISIBILITY_RANK[child["visibility"]] < VISIBILITY_RANK[parent["visibility"]]:
                        res.errors.append(
                            f"Visibility firewall violation: stricter project ({child['visibility']}) "
                            f"nested inside more public project ({parent['visibility']})"
                        )
                    if child["visibility"] == "local-only" and parent["git_repo"]:
                        res.errors.append(
                            "Visibility firewall violation: local-only project nested inside Git project"
                        )
                    if parent["visibility"] == "local-only" and child["git_repo"]:
                        res.errors.append(
                            "Visibility firewall violation: Git project nested inside local-only project"
                        )

        # Effective source tier (bidirectional overlap across source.path and source.path/<skill>)
        src_by_id: dict[str, dict[str, Any]] = {}
        src_paths_by_id: dict[str, list[str]] = {}
        src_covered_by_project: dict[str, bool] = {}
        eff_src_rank: dict[str, int] = {}
        for src in doc.get("skill_sources", []):
            sid = src["id"]
            if sid in src_by_id:
                res.errors.append("Duplicate skill_source id")
            src_by_id[sid] = src
            res.errors.extend(check_safe_path(src["path"]))
            if src.get("entitlement_receipt_path"):
                res.errors.extend(check_safe_path(src["entitlement_receipt_path"]))

            candidate_paths = [
                src["path"],
                *(f"{src['path']}/{sk}" for sk in src.get("skills", [])),
            ]
            src_paths_by_id[sid] = candidate_paths
            overlapping_ranks = [
                VISIBILITY_RANK[p["visibility"]]
                for p in effective_projects
                if any(path_overlaps(p["path"], q) for q in candidate_paths)
            ]
            src_covered_by_project[sid] = bool(overlapping_ranks)
            declared_rank = VISIBILITY_RANK[src["visibility"]]
            if overlapping_ranks and declared_rank > min(overlapping_ranks):
                res.errors.append(
                    "Visibility firewall violation: skill_source overlaps stricter project path and relabels upward"
                )
            eff_src_rank[sid] = min([declared_rank, *overlapping_ranks])

        # Effective target audience (bidirectional overlap; non-Git workspace_root fallback if uncovered)
        seen_target_ids: set[str] = set()
        installed = set()
        for t_idx, target in enumerate(doc.get("agent_targets", [])):
            tid = target["id"]
            if tid in seen_target_ids:
                res.errors.append("Duplicate agent_target id")
            seen_target_ids.add(tid)
            res.errors.extend(
                check_safe_path(target["path"], allow_home_skills=True, is_target=True)
            )

            included_skills = [
                sk
                for sid in target.get("include_sources", [])
                if sid in src_by_id
                for sk in src_by_id[sid].get("skills", [])
            ]
            for skill in included_skills:
                dest = norm_rel(target["path"] + "/" + skill)
                if dest in installed:
                    res.errors.append("Conflicting installed skill destinations")
                installed.add(dest)
            overlapping_ranks: list[int] = []
            if not target["path"].startswith("${HOME}/"):
                candidate_paths = [
                    target["path"],
                    *(f"{target['path']}/{sk}" for sk in included_skills),
                ]
                overlapping_ranks = [
                    VISIBILITY_RANK[p["visibility"]]
                    for p in effective_projects
                    if any(path_overlaps(p["path"], q) for q in candidate_paths)
                ]
                if overlapping_ranks and not any(
                    _contains_exact(p["path"], target["path"]) for p in effective_projects
                ):
                    if non_git_root_rank is None:
                        res.errors.append("UNKNOWN uncovered target audience")
                    else:
                        overlapping_ranks.append(non_git_root_rank)
                if not overlapping_ranks:
                    if non_git_root_rank is not None:
                        overlapping_ranks = [non_git_root_rank]
                    else:
                        res.errors.append(
                            f"UNKNOWN target audience: $.agent_targets[{t_idx}] does not overlap any declared project"
                        )
            eff_audience_rank = max([VISIBILITY_RANK[target["audience"]], *overlapping_ranks])
            for sid in target.get("include_sources", []):
                if sid not in src_by_id:
                    res.errors.append(f"$.agent_targets[{t_idx}] references unknown skill_source")
                    continue
                if eff_src_rank[sid] < eff_audience_rank:
                    res.errors.append(
                        f"Visibility firewall violation: skill_source (effective rank {eff_src_rank[sid]}) "
                        f"cannot flow to $.agent_targets[{t_idx}] (effective audience rank {eff_audience_rank})"
                    )
                elif (
                    eff_audience_rank == VISIBILITY_RANK["public"]
                    and not src_covered_by_project[sid]
                    and non_git_root_rank is not None
                    and non_git_root_rank < VISIBILITY_RANK["public"]
                ):
                    res.warnings.append(
                        f"Public skill_source flowing to public $.agent_targets[{t_idx}] sits in an undeclared folder "
                        "under a stricter non-Git workspace_root; verify it is intentionally public."
                    )

        seen_mcp_ids: set[str] = set()
        for mcp in doc.get("mcp_servers", []):
            if mcp["id"] in seen_mcp_ids:
                res.errors.append("Duplicate mcp_server id")
            seen_mcp_ids.add(mcp["id"])
            if mcp["transport"] == "streamable_http":
                ep, resource = mcp["endpoint_url"], mcp["resource_uri"]
                if (
                    not https_url(ep)
                    or not https_url(resource)
                    or mcp.get("command") is not None
                    or not (ep == resource or ep.startswith(resource.rstrip("/") + "/"))
                    or any(seg in {".", ".."} or "%" in seg for seg in urlsplit(ep).path.split("/"))
                ):
                    res.errors.append("Invalid MCP transport or unbound resource")
            elif (
                mcp.get("endpoint_url") is not None
                or mcp.get("resource_uri") is not None
                or mcp.get("required_scopes")
            ):
                res.errors.append("stdio cannot declare HTTP resource or scopes")

        # Zone containment (bidirectional overlap against BOTH projects AND skill_sources; D1 root containment)
        zone = doc.get("zone", {})
        if zone:
            res.errors.extend(check_safe_path(zone["local_root"], is_target=True))
            cloud_rank = VISIBILITY_RANK[zone["cloud_audience"]]
            remote = zone.get("remote_target") or ""
            if zone["storage_adapter"] != "none" and (not remote.strip() or remote.startswith("-")):
                res.errors.append("Missing cloud mirror destination")
            if zone["storage_adapter"] == "rclone" and (
                not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*:[^:\s]+", remote)
                or check_safe_path(remote.partition(":")[2])
            ):
                res.errors.append("Invalid rclone remote path")
            zone_contained_by_project = False
            for p in effective_projects:
                if _contains_exact(p["path"], zone["local_root"]):
                    zone_contained_by_project = True
                if path_overlaps(p["path"], zone["local_root"]):
                    if p["visibility"] in ("public", "commercial"):
                        res.errors.append(
                            f"Visibility firewall violation: zone local_root overlaps {p['visibility']} project"
                        )
                    if zone["storage_adapter"] != "none":
                        if p["visibility"] == "local-only":
                            res.errors.append(
                                "Visibility firewall violation: cloud-synced zone local_root overlaps local-only project"
                            )
                        elif VISIBILITY_RANK[p["visibility"]] < cloud_rank:
                            res.errors.append(
                                f"Visibility firewall violation: zone local_root overlaps project stricter "
                                f"than cloud_audience ({zone['cloud_audience']})"
                            )

            if zone["storage_adapter"] != "none":
                for sid, cand_paths in src_paths_by_id.items():
                    if any(path_overlaps(q, zone["local_root"]) for q in cand_paths):
                        if eff_src_rank[sid] == 0:
                            res.errors.append(
                                "Visibility firewall violation: cloud-synced zone local_root overlaps local-only skill_source"
                            )
                        elif eff_src_rank[sid] < cloud_rank:
                            res.errors.append(
                                f"Visibility firewall violation: cloud-synced zone local_root overlaps skill_source "
                                f"stricter than cloud_audience ({zone['cloud_audience']})"
                            )
                if not zone_contained_by_project and non_git_root_rank is None:
                    res.errors.append("UNKNOWN cloud Zone root audience")
                if not zone_contained_by_project and non_git_root_rank is not None:
                    if non_git_root_rank == 0:
                        res.errors.append(
                            "Visibility firewall violation: cloud-synced zone local_root under local-only workspace_root"
                        )
                    elif non_git_root_rank < cloud_rank:
                        res.errors.append(
                            f"Visibility firewall violation: zone local_root under workspace_root stricter "
                            f"than cloud_audience ({zone['cloud_audience']})"
                        )

            pack_path = zone.get("onboarding_pack_path")
            pack_audience_rank: int | None = None
            if pack_path:
                res.errors.extend(check_safe_path(pack_path, is_target=True))
                pack_overlaps = [
                    VISIBILITY_RANK[p["visibility"]]
                    for p in effective_projects
                    if path_overlaps(p["path"], pack_path)
                ]
                if pack_overlaps:
                    pack_audience_rank = max(pack_overlaps)
                elif non_git_root_rank is not None:
                    pack_audience_rank = non_git_root_rank
                else:
                    res.errors.append("UNKNOWN onboarding pack audience")

            for sid in zone.get("onboarding_include_sources", []):
                if sid not in src_by_id:
                    res.errors.append("Zone onboarding references unknown skill_source")
                    continue
                if zone["storage_adapter"] != "none" and eff_src_rank[sid] < cloud_rank:
                    res.errors.append(
                        f"Visibility firewall violation: Zone cloud audience ({zone['cloud_audience']}) "
                        "cannot include stricter skill_source"
                    )
                if pack_audience_rank is not None and eff_src_rank[sid] < pack_audience_rank:
                    res.errors.append(
                        f"Visibility firewall violation: onboarding_pack_path audience (rank {pack_audience_rank}) "
                        "cannot include stricter skill_source"
                    )

    # 2. Skill package
    elif sv == "harmonizer.skill_package.v1":
        hashes = doc.get("file_sha256", {})
        try:
            Version(doc["version"])
            canonicalize_license_expression(doc["license"]["spdx_id"])
        except ValueError:
            res.errors.append("Invalid SemVer or SPDX expression")
        if len({skill["name"] for skill in doc["skills"]}) != len(doc["skills"]):
            res.errors.append("Duplicate package skill name")
        if "harmonizer-package.json" in map(norm_rel, hashes):
            res.errors.append("Manifest harmonizer-package.json cannot list its own SHA-256")
        seen_files: set[str] = set()
        for fpath in hashes:
            res.errors.extend(check_safe_path(fpath))
            nf = norm_rel(fpath)
            if nf in seen_files:
                res.errors.append("Case-colliding path in file_sha256")
            seen_files.add(nf)
        for s_idx, skill in enumerate(doc.get("skills", [])):
            md_path = skill["skill_md_path"]
            res.errors.extend(check_safe_path(md_path))
            parts = md_path.split("/")
            if len(parts) < 2 or parts[-2] != skill["name"]:
                res.errors.append(
                    f"$.skills[{s_idx}] name does not match parent folder of skill_md_path"
                )
            if md_path not in hashes:
                res.errors.append(f"Missing file_sha256 entry for $.skills[{s_idx}].skill_md_path")
            for b_idx, script_path in enumerate(skill.get("bundled_scripts", [])):
                res.errors.extend(check_safe_path(script_path))
                if script_path not in hashes:
                    res.errors.append(
                        f"Missing file_sha256 entry for $.skills[{s_idx}].bundled_scripts[{b_idx}]"
                    )
        prov = doc.get("provenance", {})
        pub_did = prov.get("publisher_did", "")
        pkg_id = doc.get("package_id", "")
        sig_err = verify_ed25519_envelope(
            doc, pub_did, prov.get("domain_prefix", ""), ("provenance", "signature")
        )
        if sig_err:
            res.errors.append(sig_err)
        if not _pins(trusted_publishers, "publisher_did"):
            res.errors.append("UNTRUSTED package publisher: no trusted_publishers configured")
        else:
            authorized = any(
                tp["publisher_did"] == pub_did and pkg_id in tp["allowed_packages"]
                for tp in trusted_publishers
            )
            if not authorized:
                res.errors.append("UNTRUSTED package publisher for $.package_id")

    # 3. Entitlement receipt
    elif sv == "harmonizer.entitlement.v1":
        issuer_did = doc.get("issuer", {}).get("did", "")
        grant = doc.get("grant", {})
        pkg_id = grant.get("package_id", "")
        proof = doc.get("proof", {})
        sig_err = verify_ed25519_envelope(
            doc, issuer_did, proof.get("domain_prefix", ""), ("proof", "signature")
        )
        if sig_err:
            res.errors.append(sig_err)
        if not _pins(trusted_issuers, "issuer_did"):
            res.errors.append("UNTRUSTED receipt issuer: no trusted_issuers configured")
        else:
            authorized = any(
                ti["issuer_did"] == issuer_did and pkg_id in ti["allowed_packages"]
                for ti in trusted_issuers
            )
            if not authorized:
                res.errors.append("UNTRUSTED receipt issuer for $.grant.package_id")
        expires_raw = grant.get("expires_utc")
        issued_raw = grant.get("issued_utc")
        try:
            _range(grant["version_range"])
        except ValueError:
            res.errors.append("Invalid $.grant.version_range")
        if parse_iso_utc(issued_raw) > check_time:
            res.errors.append("Future receipt issue date")
        if expires_raw is not None:
            try:
                exp_dt = parse_iso_utc(expires_raw)
                if issued_raw and exp_dt <= parse_iso_utc(issued_raw):
                    res.errors.append("Receipt expires_utc must be later than issued_utc")
                if exp_dt <= check_time:
                    res.errors.append("Entitlement receipt has expired")
            except ValueError:
                res.errors.append("Invalid receipt timestamp format")

    # 4. Zone mission lock
    elif sv == "harmonizer.zone_mission.v1":
        repo_id = doc["repo_id"]
        seen_owned: list[str] = []
        for fpath in doc.get("owned_files", []):
            res.errors.extend(check_safe_path(fpath))
            if not fpath.startswith(repo_id + "/"):
                res.errors.append("owned_files entry must begin with repo_id prefix")
            normed = norm_rel(fpath)
            if any(path_overlaps(prev, normed) for prev in seen_owned):
                res.errors.append(
                    "Duplicate or overlapping owned_files entry after path normalization"
                )
            seen_owned.append(normed)
        if doc.get("git_worktree"):
            res.errors.extend(check_safe_path(doc["git_worktree"]))

        for fpath in doc.get("shared_singletons", []):
            res.errors.extend(check_safe_path(fpath, is_target=True))
            normed = norm_rel(fpath)
            if any(path_overlaps(prev, normed) for prev in seen_owned):
                res.errors.append("Singleton ownership conflict")
            seen_owned.append(normed)
        rc = doc.get("review_contract")
        if rc:
            if rc["human_final_clearance"]["assurance_mode"] != "cooperative_local_record":
                res.errors.append("Unsupported human assurance mode")
            if doc.get("result_commit") and not re.fullmatch(
                r"[0-9a-f]{40}|[0-9a-f]{64}", doc["result_commit"]
            ):
                res.errors.append("Full result commit required")
            if (
                doc.get("status") in ("ready_for_human", "closed")
                and doc.get("operating_mode") in ("audit_prep", "campaign_multi_agent")
                and not doc.get("result_commit")
            ):
                res.errors.append("Full result commit required for reviewed or closed mission")
            contributors = {c.strip().casefold() for c in rc["contributors"]}
            if doc["owner_seat"].strip().casefold() not in contributors:
                res.errors.append("owner_seat must appear in review_contract.contributors")
            if (
                doc.get("result_commit")
                and doc["result_commit"].strip() != rc["target_revision"].strip()
            ):
                res.errors.append("result_commit does not match review_contract.target_revision")

            crit_map: dict[str, dict[str, Any]] = {}
            for c_idx, c in enumerate(rc["criteria"]):
                if c["id"] in crit_map:
                    res.errors.append(
                        f"Duplicate criterion id at $.review_contract.criteria[{c_idx}]"
                    )
                for bound_key in ("min", "max"):
                    if bound_key in c and (
                        isinstance(c[bound_key], bool) or not math.isfinite(c[bound_key])
                    ):
                        res.errors.append(
                            f"Non-finite {bound_key} bound at $.review_contract.criteria[{c_idx}]"
                        )
                if (
                    "min" in c
                    and "max" in c
                    and math.isfinite(c["min"])
                    and math.isfinite(c["max"])
                    and c["min"] > c["max"]
                ):
                    res.errors.append(
                        f"Criterion at $.review_contract.criteria[{c_idx}] has min > max"
                    )
                crit_map[c["id"]] = c

            rec = rc.get("record")
            if rec:
                reviewer = rec["reviewer"].strip().casefold()
                starter = rec["reviewer_started_by"].strip().casefold()
                result_ids = [r["id"] for r in rec["results"]]
                if len(result_ids) != len(set(result_ids)):
                    res.errors.append("Duplicate criterion id in review results")
                if set(result_ids) != set(crit_map):
                    res.errors.append("Review result ids do not match review_contract criteria")

                for r_idx, r in enumerate(rec["results"]):
                    c = crit_map.get(r["id"], {})
                    obs = r.get("observed")
                    if obs is not None and (isinstance(obs, bool) or not math.isfinite(obs)):
                        res.errors.append(
                            f"Non-finite observed value at $.review_contract.record.results[{r_idx}]"
                        )
                        continue
                    has_bounds = "min" in c or "max" in c
                    if has_bounds:
                        out_of_bounds = obs is not None and (
                            ("min" in c and obs < c["min"]) or ("max" in c and obs > c["max"])
                        )
                        if r["outcome"] == "met" and obs is None:
                            res.errors.append(
                                f"Numeric criterion at $.review_contract.record.results[{r_idx}] marked met without observed"
                            )
                        elif out_of_bounds and r["outcome"] != "not_met":
                            res.errors.append(
                                f"Numeric criterion at $.review_contract.record.results[{r_idx}] out of bounds must be not_met"
                            )

                eligible = (
                    reviewer not in contributors
                    and starter not in contributors
                    and not rec["saw_other_verdicts"]
                    and rec["reviewed_revision"].strip() == rc["target_revision"].strip()
                )
                all_met = all(r["outcome"] == "met" for r in rec["results"])
                if (
                    any(r["outcome"] == "not_met" for r in rec["results"])
                    and rec["disposition"] != "REJECTED"
                ):
                    res.errors.append("A failed criterion requires REJECTED")
                if rec["disposition"] == "READY_FOR_HUMAN":
                    if not eligible:
                        res.errors.append(
                            "Non-self-clearance violation: ineligible reviewer claimed READY_FOR_HUMAN"
                        )
                    if not all_met:
                        res.errors.append(
                            "READY_FOR_HUMAN claimed despite unmet or unknown criterion"
                        )

    # 5. Human identity boundary
    elif sv == "harmonizer.identity.v1":
        for method in doc.get("auth_methods", []):
            if method["kind"] == "oidc_provider" and (
                not https_url(method.get("issuer_url") or "") or not method.get("client_id")
            ):
                res.errors.append("Invalid OpenID issuer or client binding")
        seat_hosting: dict[str, str] = {}
        for seat in doc.get("seats", []):
            sid = seat["id"]
            if sid in seat_hosting:
                res.errors.append("Duplicate seat id")
            seat_hosting[sid] = seat["hosting"]
        pb = doc.get("profile_boundaries", {})
        for key in ("knowledge_graph", "cognition_profile"):
            ref = pb.get(key, {})
            if ref.get("path"):
                res.errors.extend(check_safe_path(ref["path"]))
            for s_idx, seat_id in enumerate(ref.get("authorized_seats", [])):
                if seat_id not in seat_hosting:
                    res.errors.append(
                        f"$.profile_boundaries.{key}.authorized_seats[{s_idx}] references unregistered seat"
                    )
                elif (
                    ref.get("model_exposure") == "local_model_only"
                    and seat_hosting[seat_id] != "local"
                ):
                    res.errors.append(
                        f"Model exposure violation: hosted seat at $.profile_boundaries.{key}.authorized_seats[{s_idx}] "
                        "on local_model_only profile"
                    )

    # 6. Knowledge graph v2
    elif sv == "harmonizer.knowledge_graph.v2":
        node_ids: set[str] = set()
        confirmed_count = 0
        unconfirmed_entries = 0
        for n_idx, n in enumerate(doc.get("nodes", [])):
            if n["id"] in node_ids:
                res.errors.append(f"Duplicate node id at $.nodes[{n_idx}]")
            node_ids.add(n["id"])
            if n["confirmation"]["status"] in ("confirmed", "corrected"):
                confirmed_count += 1
            else:
                unconfirmed_entries += 1
        trust_ids: set[str] = set()
        for t_idx, t in enumerate(doc.get("taken_on_trust", [])):
            if t["id"] in trust_ids:
                res.errors.append(f"Duplicate taken_on_trust id at $.taken_on_trust[{t_idx}]")
            if t["id"] in node_ids:
                res.errors.append(f"ID at $.taken_on_trust[{t_idx}] overlaps with $.nodes")
            trust_ids.add(t["id"])
            if t.get("domain_id") is not None and t["domain_id"] not in node_ids:
                res.errors.append(f"Unresolved domain_id at $.taken_on_trust[{t_idx}].domain_id")
            if t["confirmation"]["status"] in ("confirmed", "corrected"):
                confirmed_count += 1
            else:
                unconfirmed_entries += 1
        for e_idx, e in enumerate(doc.get("edges", [])):
            if e["from_id"] not in node_ids or e["to_id"] not in node_ids:
                res.errors.append(f"Dangling edge at $.edges[{e_idx}]")
        if doc.get("profile_status") == "confirmed":
            if confirmed_count == 0:
                res.errors.append("profile_status confirmed requires at least one confirmed entry")
            if unconfirmed_entries > 0:
                res.errors.append("profile_status confirmed forbids pending or rejected entries")

    # 7. Cognition profile v1
    elif sv == "harmonizer.cognition_profile.v1":
        holdouts = set(doc.get("holdout_families", []))
        source_ids: set[str] = set()
        for s_idx, src in enumerate(doc.get("sources", [])):
            if src["id"] in source_ids:
                res.errors.append(f"Duplicate source id at $.sources[{s_idx}]")
            source_ids.add(src["id"])
            if src["project_family"] in holdouts:
                res.errors.append(f"Holdout contamination at $.sources[{s_idx}]")
        pattern_ids: set[str] = set()
        confirmed_patterns = 0
        unconfirmed_patterns = 0
        for p_idx, pat in enumerate(doc.get("patterns", [])):
            if pat["id"] in pattern_ids:
                res.errors.append(f"Duplicate pattern id at $.patterns[{p_idx}]")
            pattern_ids.add(pat["id"])
            if pat["confirmation"]["status"] in ("confirmed", "corrected"):
                confirmed_patterns += 1
            else:
                unconfirmed_patterns += 1
            for e_idx, ev in enumerate(pat.get("evidence", [])):
                if ev["source_id"] not in source_ids:
                    res.errors.append(
                        f"Dangling evidence source_id at $.patterns[{p_idx}].evidence[{e_idx}]"
                    )
        if doc.get("profile_status") == "confirmed":
            if confirmed_patterns == 0:
                res.errors.append(
                    "profile_status confirmed requires at least one confirmed pattern"
                )
            if unconfirmed_patterns > 0:
                res.errors.append("profile_status confirmed forbids pending or rejected patterns")

    return res


def check_identity_profile_consistency(
    identity_doc: dict[str, Any], profile_doc: dict[str, Any]
) -> ValidationResult:
    """Enforce strictest-wins model_exposure consistency between human-identity-boundary.v1 and profile files."""
    res = ValidationResult()
    sv = profile_doc.get("schema_version")
    key = (
        "knowledge_graph"
        if sv == "harmonizer.knowledge_graph.v2"
        else "cognition_profile"
        if sv == "harmonizer.cognition_profile.v1"
        else None
    )
    if key is None or identity_doc.get("schema_version") != "harmonizer.identity.v1":
        return ValidationResult(errors=["Expected identity and profile pair"])
    seat_hosting = {s["id"]: s["hosting"] for s in identity_doc.get("seats", [])}
    boundary = identity_doc.get("profile_boundaries", {}).get(key, {})
    if not boundary or not boundary.get("path"):
        res.errors.append("Missing profile boundary")
    if not set(profile_doc.get("authorized_readers", [])) <= set(
        boundary.get("authorized_seats", [])
    ):
        res.errors.append("Profile reader outside identity boundary")
    effective_exposure = (
        "local_model_only"
        if boundary.get("model_exposure") == "local_model_only"
        or profile_doc.get("model_exposure") == "local_model_only"
        else "hosted_model_allowed"
    )
    if effective_exposure == "local_model_only":
        for idx, seat_id in enumerate(boundary.get("authorized_seats", [])):
            if seat_hosting.get(seat_id) != "local":
                res.errors.append(
                    f"Model exposure violation (strictest-wins): hosted seat at "
                    f"$.profile_boundaries.{key}.authorized_seats[{idx}] blocked by local_model_only"
                )
    return res


def validate_document(
    doc: Any,
    schema_name: str | None = None,
    *,
    trusted_publishers: list[dict[str, Any]] | None = None,
    trusted_issuers: list[dict[str, Any]] | None = None,
    now_utc: datetime | None = None,
) -> ValidationResult:
    """Validate schema (zero-echo) + secret scan; stop before semantics if schema errors exist (D2)."""
    res = ValidationResult()
    try:
        _bound(doc)
    except (ValueError, TypeError, RecursionError, OverflowError):
        return ValidationResult(errors=["Non-finite observed value or document limits exceeded"])
    resolved_schema = schema_name or detect_schema_name(doc)
    if resolved_schema not in SCHEMA_VERSION_TO_FILE.values():
        res.errors.append("Unknown or missing schema_version; pass --schema explicitly")
        res.errors.extend(scan_secrets_and_paths(doc, set()))
        return res

    if isinstance(doc, dict) and any(
        isinstance(doc.get(k), list) and len(doc[k]) > 256
        for k in ("projects", "agent_targets", "skill_sources", "mcp_servers")
    ):
        return ValidationResult(errors=["Manifest entry limit exceeded"])
    v, known_keys = load_schema_validator(resolved_schema)
    schema_errors = [
        f"Schema violation at {format_safe_path(e.absolute_path, known_keys)} (rule: {e.validator})"
        for e in v.iter_errors(doc)
    ]
    secret_errors = scan_secrets_and_paths(doc, known_keys)
    res.errors.extend(schema_errors)
    res.errors.extend(secret_errors)
    if schema_errors:
        return res

    sem = check_semantics(
        doc,
        known_keys=known_keys,
        trusted_publishers=trusted_publishers,
        trusted_issuers=trusted_issuers,
        now_utc=now_utc,
        include_secret_scan=False,
    )
    res.errors.extend(sem.errors)
    res.warnings.extend(sem.warnings)
    return res
