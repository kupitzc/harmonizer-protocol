from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import guarded_run as gr


def test_happy_path_chain_and_file_guard(tmp_path: Path) -> None:
    out_file = tmp_path / "artifact.json"
    recipe = {
        "schema_version": gr.SCHEMA_VERSION,
        "name": "happy-chain",
        "start": "write",
        "nodes": [
            {
                "id": "write",
                "cmd": [
                    "{python}",
                    "-c",
                    "import json, pathlib; pathlib.Path('artifact.json').write_text(json.dumps({'ok': True, 'n': 3}))",
                ],
                "guards": [
                    {"type": "exit_code", "expected": 0},
                    {"type": "file_exists", "path": "artifact.json"},
                    {"type": "json_field_eq", "path": "artifact.json", "field": "n", "expected": 3},
                ],
                "on_pass": "check",
                "on_fail": "ESCALATE",
            },
            {
                "id": "check",
                "cmd": ["{python}", "-c", "print('ALL_GREEN')"],
                "guards": [
                    {"type": "exit_code", "expected": 0},
                    {"type": "stdout_contains", "text": "ALL_GREEN"},
                    {"type": "stdout_not_contains", "text": "ERROR"},
                ],
                "on_pass": "DONE",
                "on_fail": "ESCALATE",
            },
        ],
    }
    rec = gr.run_recipe(recipe, tmp_path)
    assert rec["status"] == "DONE"
    assert rec["fast_path_steps"] == 2
    assert rec["llm_turns_saved_est"] == 1
    assert out_file.exists()


def test_guard_failure_escalates_with_receipt(tmp_path: Path) -> None:
    recipe = {
        "schema_version": gr.SCHEMA_VERSION,
        "name": "fail-fast",
        "nodes": [
            {
                "id": "step1",
                "cmd": ["{python}", "-c", "print('BOOM_DIAGNOSTIC'); raise SystemExit(1)"],
                "guards": [{"type": "exit_code", "expected": 0}],
                "on_pass": "step2",
                "on_fail": "ESCALATE",
            },
            {
                "id": "step2",
                "cmd": ["{python}", "-c", "print('SHOULD_NOT_RUN')"],
                "guards": [{"type": "exit_code", "expected": 0}],
                "on_pass": "DONE",
            },
        ],
    }
    rec = gr.run_recipe(recipe, tmp_path)
    assert rec["status"] == "ESCALATE"
    assert rec["escalated_at"] == "step1"
    assert rec["fast_path_steps"] == 1
    assert "BOOM_DIAGNOSTIC" in rec["failure_tail"]


def test_fallback_branch_on_fail(tmp_path: Path) -> None:
    recipe = {
        "schema_version": gr.SCHEMA_VERSION,
        "name": "fallback-branch",
        "nodes": [
            {
                "id": "probe",
                "cmd": ["{python}", "-c", "print('MISSING')"],
                "guards": [{"type": "stdout_contains", "text": "PRESENT"}],
                "on_pass": "DONE",
                "on_fail": "repair",
            },
            {
                "id": "repair",
                "cmd": ["{python}", "-c", "print('REPAIRED')"],
                "guards": [{"type": "stdout_regex", "pattern": r"REP.*ED"}],
                "on_pass": "DONE",
                "on_fail": "ESCALATE",
            },
        ],
    }
    rec = gr.run_recipe(recipe, tmp_path)
    assert rec["status"] == "DONE"
    assert [s["id"] for s in rec["trace"]] == ["probe", "repair"]


def test_workspace_recipes_validate() -> None:
    recipes_dir = Path(__file__).resolve().parent / "recipes"
    files = sorted(recipes_dir.glob("*.json"))
    assert len(files) >= 3
    for f in files:
        data = json.loads(f.read_text(encoding="utf-8"))
        assert gr.validate_recipe(data) == [], f"Invalid recipe {f.name}"


def test_json_schema_boundary_passes_and_rejects_prose(tmp_path: Path) -> None:
    recipe_ok = {
        "schema_version": gr.SCHEMA_VERSION,
        "name": "strict-json-ok",
        "nodes": [
            {
                "id": "emit",
                "cmd": [
                    "{python}",
                    "-c",
                    "import json; print(json.dumps({'status': 'ok', 'count': 4, 'meta': {'clean': True}}))",
                ],
                "guards": [
                    {"type": "exit_code", "expected": 0},
                    {
                        "type": "json_schema",
                        "exact_keys": ["status", "count", "meta"],
                        "types": {"status": "str", "count": "int", "meta": "dict"},
                        "equals": {"status": "ok", "meta.clean": True},
                    },
                ],
                "on_pass": "DONE",
                "on_fail": "ESCALATE",
            }
        ],
    }
    rec = gr.run_recipe(recipe_ok, tmp_path)
    assert rec["status"] == "DONE"

    # Loose prose leaking before JSON must fail strict boundary parsing
    recipe_prose = {
        "schema_version": gr.SCHEMA_VERSION,
        "name": "strict-json-reject-prose",
        "nodes": [
            {
                "id": "emit",
                "cmd": ["{python}", "-c", "print('Here is your result: {\"status\": \"ok\"}')"],
                "guards": [{"type": "json_keys", "keys": ["status"]}],
                "on_pass": "DONE",
                "on_fail": "ESCALATE",
            }
        ],
    }
    rec_bad = gr.run_recipe(recipe_prose, tmp_path)
    assert rec_bad["status"] == "ESCALATE"

    # Bool must not pass as int
    recipe_bool = {
        "schema_version": gr.SCHEMA_VERSION,
        "name": "strict-json-reject-bool-as-int",
        "nodes": [
            {
                "id": "emit",
                "cmd": ["{python}", "-c", "import json; print(json.dumps({'count': True}))"],
                "guards": [{"type": "json_schema", "required_keys": ["count"], "types": {"count": "int"}}],
                "on_pass": "DONE",
                "on_fail": "ESCALATE",
            }
        ],
    }
    assert gr.run_recipe(recipe_bool, tmp_path)["status"] == "ESCALATE"


def test_guarded_run_non_dict_bool_equality_and_guard_validation(tmp_path: Path) -> None:
    # Non-dict recipe must return INVALID_RECIPE cleanly without AttributeError
    rec_bad = gr.run_recipe(["not", "a", "dict"], tmp_path)  # type: ignore[arg-type]
    assert rec_bad["status"] == "INVALID_RECIPE"
    assert rec_bad["name"] == "<invalid>"

    # Guard definitions missing required fields or with bool exit_code / bad regex fail validate_recipe
    for bad_guard in (
        {"type": "exit_code", "expected": True},
        {"type": "file_exists"},
        {"type": "stdout_regex", "pattern": "[unclosed"},
        {"type": "json_field_eq", "field": "ok"},
    ):
        bad_recipe = {
            "schema_version": gr.SCHEMA_VERSION,
            "name": "bad-guard",
            "nodes": [{"id": "n1", "cmd": ["{python}", "-c", "pass"], "guards": [bad_guard]}],
        }
        assert gr.validate_recipe(bad_recipe) != []

    # True must NOT match expected int 1 in json_field_eq or json_schema.equals
    recipe_bool_eq = {
        "schema_version": gr.SCHEMA_VERSION,
        "name": "reject-true-eq-1",
        "nodes": [
            {
                "id": "emit",
                "cmd": ["{python}", "-c", "import json; print(json.dumps({'ok': True}))"],
                "guards": [{"type": "json_field_eq", "field": "ok", "expected": 1}],
                "on_pass": "DONE",
                "on_fail": "ESCALATE",
            }
        ],
    }
    assert gr.run_recipe(recipe_bool_eq, tmp_path)["status"] == "ESCALATE"
