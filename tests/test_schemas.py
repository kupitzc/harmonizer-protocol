"""Draft 2020-12 JSON Schema and SPEC.md §7 semantic invariant tests for Harmonizer Protocol."""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator, FormatChecker

ROOT = Path(__file__).resolve().parents[1]
SCHEMAS_DIR = ROOT / "schemas"
VALID_DIR = ROOT / "examples" / "valid"
INVALID_DIR = ROOT / "examples" / "invalid"

VISIBILITY_RANK = {
    "local-only": 0,
    "private": 1,
    "commercial": 2,
    "public": 3,
}

SECRET_PATTERNS = [
    re.compile("BEGIN " + "(?:RSA |EC |OPENSSH )?" + "PRIVATE KEY"),
    re.compile(r"\b(?:ghp" + r"_[A-Za-z0-9]{20,}|github_pat" + r"_[A-Za-z0-9_]{20,}|sk" + r"-[A-Za-z0-9]{20,})\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._-]{20,}\b"),
]

PERSONAL_PATH_PATTERN = re.compile(r"(?:[A-Za-z]:\\Users\\|/Users/|/home/)")

SCHEMA_MAP = {
    "workspace-manifest.json": "workspace-manifest.v1.schema.json",
    "skill-package.json": "skill-package.v1.schema.json",
    "entitlement-receipt.json": "entitlement-receipt.v1.schema.json",
    "zone-mission-lock.json": "zone-mission-lock.v1.schema.json",
    "human-identity-boundary.json": "human-identity-boundary.v1.schema.json",
    "knowledge-graph.json": "knowledge-graph.v1.schema.json",
    "cognition-profile.json": "cognition-profile.v1.schema.json",
}


def load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def load_validator(schema_name: str) -> Draft202012Validator:
    schema = load_json(SCHEMAS_DIR / schema_name)
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema, format_checker=FormatChecker())


def iter_strings(obj: Any):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield k
            yield from iter_strings(v)
    elif isinstance(obj, list):
        for item in obj:
            yield from iter_strings(item)


def check_semantics(doc: dict[str, Any]) -> list[str]:
    """Enforce SPEC.md §7 companion semantic checks beyond JSON Schema."""
    errors: list[str] = []

    # 1. No raw secrets or hardcoded personal OS paths anywhere
    for text in iter_strings(doc):
        for pat in SECRET_PATTERNS:
            if pat.search(text):
                errors.append(f"Raw secret pattern detected: {pat.pattern}")
        if PERSONAL_PATH_PATTERN.search(text):
            errors.append(f"Hardcoded personal machine path detected: {text}")

    sv = doc.get("schema_version")

    # 2. Workspace manifest: monotonic visibility lattice + source ID resolution + unique IDs
    if sv == "harmonizer.workspace.v1":
        src_by_id: dict[str, dict[str, Any]] = {}
        for src in doc.get("skill_sources", []):
            sid = src["id"]
            if sid in src_by_id:
                errors.append(f"Duplicate skill_source id: {sid}")
            src_by_id[sid] = src

        proj_ids: set[str] = set()
        for proj in doc.get("projects", []):
            pid = proj["id"]
            if pid in proj_ids:
                errors.append(f"Duplicate project id: {pid}")
            proj_ids.add(pid)

        for target in doc.get("agent_targets", []):
            target_rank = VISIBILITY_RANK[target["max_visibility"]]
            for sid in target.get("include_sources", []):
                if sid not in src_by_id:
                    errors.append(f"Target {target['id']} references unknown skill_source: {sid}")
                    continue
                src_vis = src_by_id[sid]["visibility"]
                if VISIBILITY_RANK[src_vis] < target_rank:
                    errors.append(
                        f"Visibility firewall violation: target {target['id']} "
                        f"({target['max_visibility']}) includes stricter source {sid} ({src_vis})"
                    )

    # 3. Skill package: every declared SKILL.md and bundled script must appear in file_sha256
    elif sv == "harmonizer.skill_package.v1":
        hashes = doc.get("file_sha256", {})
        for skill in doc.get("skills", []):
            if skill["skill_md_path"] not in hashes:
                errors.append(f"Missing file_sha256 entry for {skill['skill_md_path']}")
            for script_path in skill.get("bundled_scripts", []):
                if script_path not in hashes:
                    errors.append(f"Missing file_sha256 entry for bundled script {script_path}")

    # 4. Zone mission lock: non-self-clearance, revision match, and criteria consistency
    elif sv == "harmonizer.zone_mission.v1":
        rc = doc.get("review_contract")
        if rc and rc.get("record"):
            rec = rc["record"]
            contributors = {c.strip().casefold() for c in rc["contributors"]}
            reviewer = rec["reviewer"].strip().casefold()
            starter = rec["reviewer_started_by"].strip().casefold()
            criteria_ids = {c["id"] for c in rc["criteria"]}
            result_ids = [r["id"] for r in rec["results"]]
            if len(result_ids) != len(set(result_ids)):
                errors.append("Duplicate criterion id in review results")
            if set(result_ids) != criteria_ids:
                errors.append("Review result ids do not match review_contract criteria")

            eligible = (
                reviewer not in contributors
                and starter not in contributors
                and not rec["saw_other_verdicts"]
                and rec["reviewed_revision"].strip() == rc["target_revision"].strip()
            )
            all_met = all(r["outcome"] == "met" for r in rec["results"])
            if rec["disposition"] == "READY_FOR_HUMAN":
                if not eligible:
                    errors.append("Non-self-clearance violation: ineligible reviewer claimed READY_FOR_HUMAN")
                if not all_met:
                    errors.append("READY_FOR_HUMAN claimed despite unmet or unknown criterion")

    # 5. Knowledge graph: unique IDs, no node/trust overlap, resolvable edges and domain_id
    elif sv == "knowledge_mapper.graph.v1":
        node_ids: set[str] = set()
        for n in doc.get("nodes", []):
            if n["id"] in node_ids:
                errors.append(f"Duplicate node id: {n['id']}")
            node_ids.add(n["id"])
        trust_ids: set[str] = set()
        for t in doc.get("taken_on_trust", []):
            if t["id"] in trust_ids:
                errors.append(f"Duplicate taken_on_trust id: {t['id']}")
            if t["id"] in node_ids:
                errors.append(f"ID appears in both nodes and taken_on_trust: {t['id']}")
            trust_ids.add(t["id"])
            if t.get("domain_id") is not None and t["domain_id"] not in node_ids:
                errors.append(f"Unresolved taken_on_trust domain_id: {t['domain_id']}")
        for e in doc.get("edges", []):
            if e["from_id"] not in node_ids or e["to_id"] not in node_ids:
                errors.append(f"Dangling edge: {e['from_id']} -> {e['to_id']}")

    # 6. Cognition profile: unique source/pattern IDs, resolvable evidence, zero holdout contamination
    elif sv == "harmonizer.cognition_profile.v1":
        holdouts = set(doc.get("holdout_families", []))
        source_ids: set[str] = set()
        for src in doc.get("sources", []):
            if src["id"] in source_ids:
                errors.append(f"Duplicate source id: {src['id']}")
            source_ids.add(src["id"])
            if src["project_family"] in holdouts:
                errors.append(f"Holdout contamination: source {src['id']} belongs to held-out family {src['project_family']}")
        pattern_ids: set[str] = set()
        for pat in doc.get("patterns", []):
            if pat["id"] in pattern_ids:
                errors.append(f"Duplicate pattern id: {pat['id']}")
            pattern_ids.add(pat["id"])
            for ev in pat.get("evidence", []):
                if ev["source_id"] not in source_ids:
                    errors.append(f"Dangling evidence source_id in pattern {pat['id']}: {ev['source_id']}")

    return errors


def validate_full(doc: dict[str, Any], schema_name: str) -> list[str]:
    v = load_validator(schema_name)
    schema_errors = [e.message for e in v.iter_errors(doc)]
    semantic_errors = check_semantics(doc)
    return schema_errors + semantic_errors


@pytest.mark.parametrize("schema_path", sorted(SCHEMAS_DIR.glob("*.schema.json")))
def test_all_schemas_are_valid_draft_2020_12(schema_path: Path) -> None:
    schema = load_json(schema_path)
    Draft202012Validator.check_schema(schema)
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"


@pytest.mark.parametrize("example_name,schema_name", list(SCHEMA_MAP.items()))
def test_valid_examples_pass_schema_and_semantics(example_name: str, schema_name: str) -> None:
    doc = load_json(VALID_DIR / example_name)
    errors = validate_full(doc, schema_name)
    assert errors == [], f"{example_name} failed validation: {errors}"


@pytest.mark.parametrize(
    "fixture_name,schema_name,expected_substring",
    [
        ("workspace-local-only-git.json", "workspace-manifest.v1.schema.json", "False was expected"),
        ("workspace-visibility-escalation.json", "workspace-manifest.v1.schema.json", "Visibility firewall violation"),
        ("identity-agents-read-master-keys.json", "human-identity-boundary.v1.schema.json", "False was expected"),
        ("zone-self-clearance.json", "zone-mission-lock.v1.schema.json", "Non-self-clearance violation"),
        ("knowledge-graph-public-unverified.json", "knowledge-graph.v1.schema.json", "'public' is not one of"),
        ("cognition-profile-holdout-leak.json", "cognition-profile.v1.schema.json", "Holdout contamination"),
    ],
)
def test_invalid_fixtures_fail_for_expected_reason(
    fixture_name: str, schema_name: str, expected_substring: str
) -> None:
    doc = load_json(INVALID_DIR / fixture_name)
    errors = validate_full(doc, schema_name)
    assert errors, f"Expected {fixture_name} to fail, but it passed"
    assert any(expected_substring in err for err in errors), f"Expected '{expected_substring}' in {errors}"


def test_adversarial_mutations_rejected() -> None:
    # 1. Path traversal in workspace manifest
    ws = load_json(VALID_DIR / "workspace-manifest.json")
    bad_ws = copy.deepcopy(ws)
    bad_ws["projects"][0]["path"] = "../../.ssh"
    assert validate_full(bad_ws, "workspace-manifest.v1.schema.json")

    # 2. Commercial skill package marked public
    pkg = load_json(VALID_DIR / "skill-package.json")
    bad_pkg = copy.deepcopy(pkg)
    bad_pkg["license"]["visibility"] = "public"
    assert validate_full(bad_pkg, "skill-package.v1.schema.json")

    # 3. Missing script hash in skill package
    bad_pkg2 = copy.deepcopy(pkg)
    bad_pkg2["file_sha256"].pop("skills/scientific-audit/scripts/check_review.py")
    errs = validate_full(bad_pkg2, "skill-package.v1.schema.json")
    assert any("Missing file_sha256 entry" in e for e in errs)

    # 4. Raw secret smuggled into identity manifest display_handle
    ident = load_json(VALID_DIR / "human-identity-boundary.json")
    bad_ident = copy.deepcopy(ident)
    bad_ident["display_handle"] = "ghp_" + ("a" * 24)
    errs = validate_full(bad_ident, "human-identity-boundary.v1.schema.json")
    assert any("Raw secret pattern" in e for e in errs)

    # 5. Consumer web session proxying enabled
    bad_ident2 = copy.deepcopy(ident)
    bad_ident2["agent_isolation_policy"]["allow_consumer_web_session_proxying"] = True
    assert validate_full(bad_ident2, "human-identity-boundary.v1.schema.json")

    # 6. Empty owned_files in zone lock
    zm = load_json(VALID_DIR / "zone-mission-lock.json")
    bad_zm = copy.deepcopy(zm)
    bad_zm["owned_files"] = []
    assert validate_full(bad_zm, "zone-mission-lock.v1.schema.json")

    # 7. Stale revision claiming READY_FOR_HUMAN
    bad_zm2 = copy.deepcopy(zm)
    bad_zm2["review_contract"]["record"]["reviewed_revision"] = "0000000"
    errs = validate_full(bad_zm2, "zone-mission-lock.v1.schema.json")
    assert any("Non-self-clearance violation" in e for e in errs)

    # 8. Reviewer exposed to prior verdicts claiming READY_FOR_HUMAN
    bad_zm3 = copy.deepcopy(zm)
    bad_zm3["review_contract"]["record"]["saw_other_verdicts"] = True
    errs = validate_full(bad_zm3, "zone-mission-lock.v1.schema.json")
    assert any("Non-self-clearance violation" in e for e in errs)

    # 9. Dangling edge in knowledge graph
    kg = load_json(VALID_DIR / "knowledge-graph.json")
    bad_kg = copy.deepcopy(kg)
    bad_kg["edges"].append({"from_id": "python_sql", "to_id": "nonexistent", "relation": "depends_on"})
    errs = validate_full(bad_kg, "knowledge-graph.v1.schema.json")
    assert any("Dangling edge" in e for e in errs)

    # 10. Confirmed cognition pattern missing confirmed_date
    cp = load_json(VALID_DIR / "cognition-profile.json")
    bad_cp = copy.deepcopy(cp)
    bad_cp["patterns"][0]["confirmation"].pop("confirmed_date")
    assert validate_full(bad_cp, "cognition-profile.v1.schema.json")
