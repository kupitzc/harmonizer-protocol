"""
Guarded Deterministic Pipeline Runner (harmonizer.guarded_run.v1).

Inspired by HarnessMM's Guarded Decision Reuse (GDR) and Certified Callback
Substitution (CCS): executes routine multi-step verification/build chains in
one deterministic call (zero intermediate LLM turns on the happy path), and
explicitly abstains / escalates with a compact structured JSON receipt the
moment any public guard fails.

Usage:
  python tools/guarded_run.py run <recipe.json> [--cwd <dir>] [--json]
  python tools/guarded_run.py validate <recipe.json>
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "harmonizer.guarded_run.v1"
VALID_GUARD_TYPES = {
    "exit_code",
    "file_exists",
    "stdout_contains",
    "stdout_not_contains",
    "stdout_regex",
    "json_field_eq",
    "json_schema",
    "json_keys",
}

_JSON_TYPE_MAP: dict[str, type | tuple[type, ...]] = {
    "str": str,
    "int": int,
    "float": (int, float),
    "bool": bool,
    "list": list,
    "dict": dict,
    "null": type(None),
}


def _check_json_type(val: Any, expected_type: str) -> bool:
    if expected_type == "int":
        return isinstance(val, int) and not isinstance(val, bool)
    if expected_type == "float":
        return isinstance(val, (int, float)) and not isinstance(val, bool)
    py_t = _JSON_TYPE_MAP.get(expected_type)
    if py_t is None:
        return False
    return isinstance(val, py_t)


def _json_equal(actual: Any, expected: Any) -> bool:
    """Strict JSON equality that never equates bool with int/float (e.g. True != 1)."""
    if isinstance(actual, bool) or isinstance(expected, bool):
        return isinstance(actual, bool) and isinstance(expected, bool) and actual is expected
    if isinstance(actual, dict) and isinstance(expected, dict):
        return actual.keys() == expected.keys() and all(
            _json_equal(actual[k], expected[k]) for k in actual
        )
    if isinstance(actual, list) and isinstance(expected, list):
        return len(actual) == len(expected) and all(
            _json_equal(a, b) for a, b in zip(actual, expected, strict=True)
        )
    return actual == expected


def _validate_guard(guard: Any) -> str | None:
    if not isinstance(guard, dict) or guard.get("type") not in VALID_GUARD_TYPES:
        return f"invalid guard {guard!r}"
    gtype = guard["type"]
    if gtype == "exit_code":
        exp = guard.get("expected", 0)
        if type(exp) is not int:
            return "exit_code guard expected must be an integer"
    elif gtype == "file_exists":
        if not isinstance(guard.get("path"), str) or not guard["path"].strip():
            return "file_exists guard requires non-empty string path"
    elif gtype in ("stdout_contains", "stdout_not_contains"):
        if not isinstance(guard.get("text"), str):
            return f"{gtype} guard requires string text"
    elif gtype == "stdout_regex":
        pat = guard.get("pattern")
        if not isinstance(pat, str) or not pat:
            return "stdout_regex guard requires non-empty string pattern"
        try:
            re.compile(pat)
        except re.error as exc:
            return f"stdout_regex invalid pattern: {exc}"
    elif gtype == "json_field_eq":
        if not isinstance(guard.get("field"), str) or not guard["field"].strip():
            return "json_field_eq guard requires non-empty string field"
        if "expected" not in guard:
            return "json_field_eq guard requires expected value"
        if "path" in guard and guard["path"] is not None and not isinstance(guard["path"], str):
            return "json_field_eq guard path must be a string"
    elif (
        gtype in ("json_schema", "json_keys")
        and "path" in guard
        and guard["path"] is not None
        and not isinstance(guard["path"], str)
    ):
        return f"{gtype} guard path must be a string"
    return None


def utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def validate_recipe(recipe: dict[str, Any]) -> list[str]:
    if not isinstance(recipe, dict):
        return ["Expected a JSON object"]
    errors: list[str] = []
    if recipe.get("schema_version") != SCHEMA_VERSION:
        errors.append(f"schema_version must be {SCHEMA_VERSION!r}")
    if not isinstance(recipe.get("name"), str) or not recipe["name"].strip():
        errors.append("name must be a non-empty string")
    nodes = recipe.get("nodes")
    if not isinstance(nodes, list) or not nodes:
        errors.append("nodes must be a non-empty list")
        return errors
    ids = set()
    for idx, node in enumerate(nodes):
        if not isinstance(node, dict):
            errors.append(f"node[{idx}] must be an object")
            continue
        nid = node.get("id")
        if not isinstance(nid, str) or not nid.strip():
            errors.append(f"node[{idx}].id must be a non-empty string")
        elif nid in {"DONE", "ESCALATE"}:
            errors.append(f"node id {nid!r} is reserved")
        elif nid in ids:
            errors.append(f"duplicate node id {nid!r}")
        else:
            ids.add(nid)
        cmd = node.get("cmd")
        if not isinstance(cmd, list) or not cmd or not all(isinstance(x, str) for x in cmd):
            errors.append(f"node {nid!r}: cmd must be a non-empty list of strings")
        guards = node.get("guards", [{"type": "exit_code", "expected": 0}])
        if not isinstance(guards, list) or not guards:
            errors.append(f"node {nid!r}: guards must be a nonempty list")
        else:
            for g in guards:
                g_err = _validate_guard(g)
                if g_err is not None:
                    errors.append(f"node {nid!r}: {g_err}")
        if node.get("on_fail") == "DONE":
            errors.append(f"node {nid!r}: failed checks cannot lead directly to DONE")
        if "cwd" in node and not isinstance(node["cwd"], str):
            errors.append(f"node {nid!r}: cwd must be a path")
        timeout = node.get("timeout_sec", 120)
        if type(timeout) not in (float, int) or not 0 < timeout < float("inf"):
            errors.append(f"node {nid!r}: invalid timeout")
    if errors:
        return errors
    start = recipe.get("start") or nodes[0].get("id")
    if not isinstance(start, str) or start not in ids:
        errors.append(f"start node {start!r} not in node ids")
    for node in nodes:
        if not isinstance(node, dict):
            continue
        for edge in ("on_pass", "on_fail"):
            target = node.get(edge)
            if edge in node and (not isinstance(target, str) or (target not in ("DONE", "ESCALATE") and target not in ids)):
                errors.append(f"node {node.get('id')!r}: {edge} target {target!r} unknown")
    return errors


def eval_guard(guard: dict[str, Any], proc: subprocess.CompletedProcess[str], cwd: Path) -> tuple[bool, str]:
    gtype = guard["type"]
    if gtype == "exit_code":
        exp = guard.get("expected", 0)
        if type(exp) is not int:
            return False, f"exit_code expected must be int, got {type(exp).__name__}"
        ok = proc.returncode == exp
        return ok, f"exit_code={proc.returncode} (expected {exp})"
    if gtype == "file_exists":
        rel = guard["path"]
        p = (cwd / rel) if not Path(rel).is_absolute() else Path(rel)
        ok = p.exists()
        return ok, f"file_exists({rel})={ok}"
    if gtype == "stdout_contains":
        needle = guard["text"]
        ok = needle in (proc.stdout or "")
        return ok, f"stdout_contains({needle!r})={ok}"
    if gtype == "stdout_not_contains":
        needle = guard["text"]
        ok = needle not in (proc.stdout or "")
        return ok, f"stdout_not_contains({needle!r})={ok}"
    if gtype == "stdout_regex":
        pat = guard["pattern"]
        ok = re.search(pat, proc.stdout or "") is not None
        return ok, f"stdout_regex({pat!r})={ok}"
    if gtype == "json_field_eq":
        rel = guard.get("path")
        try:
            raw = (cwd / rel).read_text(encoding="utf-8") if rel else (proc.stdout or "")
            obj: Any = json.loads(raw)
            for key in str(guard["field"]).split("."):
                obj = obj[key]
            ok = _json_equal(obj, guard["expected"])
            return ok, f"json_field_eq({guard['field']})={obj!r} (expected {guard['expected']!r})"
        except (OSError, json.JSONDecodeError, KeyError, TypeError, IndexError) as exc:
            return False, f"json_field_eq({guard.get('field')}) error: {exc}"
    if gtype in ("json_schema", "json_keys"):
        rel = guard.get("path")
        try:
            raw = ((cwd / rel).read_text(encoding="utf-8") if rel else (proc.stdout or "")).strip()
            obj = json.loads(raw)
            if not isinstance(obj, dict):
                return False, f"{gtype}: top-level JSON must be an object, got {type(obj).__name__}"
            req = list(guard.get("required_keys") or guard.get("keys") or [])
            missing = [k for k in req if k not in obj]
            if missing:
                return False, f"{gtype}: missing required keys {missing}"
            exact = guard.get("exact_keys")
            if exact is not None:
                extra = sorted(set(obj.keys()) - set(exact))
                req_miss = sorted(set(exact) - set(obj.keys()))
                if extra or req_miss:
                    return False, f"{gtype}: key mismatch missing={req_miss} extra={extra}"
            types_spec = guard.get("types") or {}
            for k, tname in types_spec.items():
                if k not in obj:
                    return False, f"{gtype}: typed key {k!r} missing"
                if not _check_json_type(obj[k], str(tname)):
                    return False, f"{gtype}: key {k!r} expected {tname}, got {type(obj[k]).__name__}"
            equals_spec = guard.get("equals") or {}
            for dotted, expected in equals_spec.items():
                cur_val: Any = obj
                for part in str(dotted).split("."):
                    cur_val = cur_val[part]
                if not _json_equal(cur_val, expected):
                    return False, f"{gtype}: {dotted}={cur_val!r} (expected {expected!r})"
            return True, f"{gtype}: strict JSON object valid ({len(obj)} keys)"
        except (OSError, json.JSONDecodeError, KeyError, TypeError, IndexError) as exc:
            return False, f"{gtype} error: {exc}"
    return False, f"unknown guard type {gtype!r}"


def run_recipe(recipe: dict[str, Any], cwd: Path, max_steps: int = 32) -> dict[str, Any]:
    errs = validate_recipe(recipe)
    if errs:
        name = recipe.get("name", "<invalid>") if isinstance(recipe, dict) else "<invalid>"
        return {
            "schema_version": SCHEMA_VERSION,
            "name": name,
            "status": "INVALID_RECIPE",
            "errors": errs,
            "timestamp_utc": utc_now(),
        }

    node_map = {n["id"]: n for n in recipe["nodes"]}
    cur = recipe.get("start") or recipe["nodes"][0]["id"]
    trace: list[dict[str, Any]] = []
    t0_all = time.monotonic()
    status = "DONE"
    escalated_node: str | None = None
    failure_tail = ""

    for _ in range(max_steps):
        if cur == "DONE":
            status = "DONE"
            break
        if cur == "ESCALATE":
            status = "ESCALATE"
            break
        node = node_map[cur]
        node_cwd = cwd / node["cwd"] if node.get("cwd") else cwd
        cmd = [sys.executable if tok == "{python}" else tok for tok in node["cmd"]]
        timeout_s = float(node.get("timeout_sec", 120))
        t0 = time.monotonic()
        try:
            proc = subprocess.run(
                cmd,
                check=False,
                cwd=str(node_cwd),
                capture_output=True,
                text=True,
                timeout=timeout_s,
                encoding="utf-8",
                errors="replace",
            )
        except (OSError, subprocess.SubprocessError) as exc:
            trace.append({
                "id": cur,
                "cmd": cmd,
                "error": str(exc),
                "guards_passed": False,
                "elapsed_ms": int((time.monotonic() - t0) * 1000),
            })
            status = "ESCALATE"
            escalated_node = cur
            failure_tail = str(exc)
            break

        guards = node.get("guards", [{"type": "exit_code", "expected": 0}])
        if not any(g["type"] == "exit_code" for g in guards):
            guards = [{"type": "exit_code", "expected": 0}, *guards]
        guard_results = []
        all_ok = True
        for g in guards:
            try:
                ok, detail = eval_guard(g, proc, node_cwd)
            except (KeyError, TypeError, ValueError, OSError, re.error) as exc:
                ok, detail = False, f"Invalid check: {exc}"
            guard_results.append({"type": g["type"], "passed": ok, "detail": detail})
            if not ok:
                all_ok = False

        step_rec: dict[str, Any] = {
            "id": cur,
            "exit_code": proc.returncode,
            "guards_passed": all_ok,
            "guards": guard_results,
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        }
        trace.append(step_rec)

        if all_ok:
            cur = node.get("on_pass", "DONE")
        else:
            nxt = node.get("on_fail", "ESCALATE")
            if nxt == "ESCALATE":
                status = "ESCALATE"
                escalated_node = cur
                combined = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
                failure_tail = combined[-1200:]
                break
            cur = nxt
    else:
        status = "ESCALATE"
        escalated_node = cur
        failure_tail = f"Exceeded max_steps={max_steps} (possible cycle)"

    return {
        "schema_version": SCHEMA_VERSION,
        "name": recipe["name"],
        "status": status,
        "fast_path_steps": len(trace),
        "llm_turns_saved_est": max(0, len(trace) - 1),
        "escalated_at": escalated_node,
        "failure_tail": failure_tail if status != "DONE" else "",
        "elapsed_ms": int((time.monotonic() - t0_all) * 1000),
        "timestamp_utc": utc_now(),
        "trace": trace,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Harmonizer Guarded Deterministic Pipeline Runner")
    sub = ap.add_subparsers(dest="action", required=True)
    p_run = sub.add_parser("run", help="Execute a guarded recipe")
    p_run.add_argument("recipe", help="Path to recipe JSON")
    p_run.add_argument("--cwd", default=".", help="Base working directory")
    p_run.add_argument("--json", action="store_true", help="Emit full JSON receipt")
    p_val = sub.add_parser("validate", help="Validate recipe schema")
    p_val.add_argument("recipe", help="Path to recipe JSON")
    args = ap.parse_args(argv)

    recipe_path = Path(args.recipe).resolve()
    recipe = json.loads(recipe_path.read_text(encoding="utf-8"))
    if args.action == "validate":
        errs = validate_recipe(recipe)
        if errs:
            print("INVALID:", "; ".join(errs), file=sys.stderr)
            return 2
        print(f"VALID: {recipe['name']} ({len(recipe['nodes'])} nodes)")
        return 0

    receipt = run_recipe(recipe, Path(args.cwd).resolve())
    if args.json:
        print(json.dumps(receipt, indent=2))
    else:
        print(
            f"[{receipt['status']}] {receipt['name']} | steps={receipt['fast_path_steps']} "
            f"| est_llm_turns_saved={receipt['llm_turns_saved_est']} | {receipt['elapsed_ms']}ms"
        )
        for st in receipt.get("trace", []):
            gsum = ", ".join(f"{g['type']}:{'OK' if g['passed'] else 'FAIL'}" for g in st.get("guards", []))
            print(f"  - {st['id']}: rc={st.get('exit_code')} ({st['elapsed_ms']}ms) [{gsum}]")
        if receipt["status"] != "DONE" and receipt.get("failure_tail"):
            print("--- ESCALATION RECEIPT TAIL ---")
            print(receipt["failure_tail"])
    return 0 if receipt["status"] == "DONE" else 4


if __name__ == "__main__":
    raise SystemExit(main())
