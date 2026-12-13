#!/usr/bin/env python3
"""Exercise a handoff in an isolated, disposable workspace with synthetic records."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import uuid


def verify(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def handoff(work: Path) -> None:
    tools = Path(__file__).resolve().parent
    env = {k: v for k, v in os.environ.items() if not k.startswith(("HZM_", "GIT_", "PYTHON"))}
    env.update(HZM_ROOT=str(work), PYTHONUTF8="1")
    project = work / "manual"
    for folder in ("manual/vault", "manual/.human-ai-cockpit", "web", "unassigned"):
        (work / folder).mkdir(parents=True)
    projects = [
        {"id": "manual", "path": "manual", "visibility": "private", "matrix_coords": "index.md"},
        {"id": "vault", "path": "manual/vault", "visibility": "local-only"},
        {"id": "web", "path": "web", "visibility": "public"},
        {"id": "unassigned", "path": "unassigned"},
    ]
    (work / "projects.json").write_text(json.dumps({"projects": projects}), encoding="utf-8")
    (project / "README.md").write_text("Read the shared brief.", encoding="utf-8")
    (project / "brief.md").write_text("Check the release date.", encoding="utf-8")
    for folder in (project / "vault", project / ".human-ai-cockpit", work / "unassigned", work):
        (folder / "hidden-example.md").write_text("Synthetic", encoding="utf-8")
    (project / "index.md").write_text(
        "| R1·T1 | Launch | draft | 0 | 0 | day.html | manual/brief.md |\n"
        "| R2·T1 | Recap | draft | 0 | 0 | recap.html | manual/brief.md |\n", encoding="utf-8")
    writer = "writer-" + uuid.uuid4().hex[:8]
    reader = "reviewer-" + uuid.uuid4().hex[:8]

    def run(name: str, *args: str, code: int = 0) -> str:
        proc = subprocess.run([sys.executable, "-B", str(tools / (name + ".py")), *args],
                              cwd=work, env=env, capture_output=True, encoding="utf-8", timeout=20)
        verify(proc.returncode == code, f"{name} {args} returned {proc.returncode}: {proc.stderr} {proc.stdout}")
        return proc.stdout

    def seat(who: str, action: str, *args: str, repo: str = "manual", code: int = 0) -> dict:
        return json.loads(run("seat_flag", action, "--seat", who, "--repo", repo, *args, "--json", code=code))

    def reserve(who: str, action: str, scope: str, code: int = 0) -> dict:
        return json.loads(run("matrix_freeze", action, "--seat", who, "--scope", scope, "--json", code=code))

    listing = run("where", "projects")
    verify("manual" in listing and "vault" not in listing and "unassigned" not in listing, "Discovery filter failed")
    verify("brief.md" in run("where", "find", "brief", "--project", "manual"), "Brief missing")
    verify("hidden-example" not in (work / ".cache/dir_index.json").read_text(encoding="utf-8"), "Index leak")
    first = seat(writer, "pickup", "--brief")
    verify(first["your_last_flag"] is None and first["entry_points"] == ["README.md"], "Unexpected first pickup")
    active = seat(writer, "start", "--task", "Check the date")["flag"]
    reserve(writer, "freeze", "R1.T1")
    verify(seat(reader, "pickup", "--brief")["active_matrix_freezes"][0]["seat"] == writer, "Lease invisible")
    verify(reserve(reader, "freeze", "R2.T1", code=4)["status"] == "CONFLICT", "Alias missed")
    reserve(reader, "check", "FILE:manual/brief.md", code=4)
    seat(writer, "stop", "--run-id", "stale", "--knows", "Wrong run", code=1)
    reserve(writer, "thaw", "R1.T1")
    result = seat(writer, "stop", "--run-id", active["run_id"], "--knows", "Date still open",
                  "--blocked", "--open", "Owner to confirm release date")["flag"]
    verify(result["phase"] == "blocked", "Blocker lost")
    pickup = seat(reader, "pickup", "--brief")
    verify(pickup["other_seat_flags"][writer]["open_threads"] == result["open_threads"], "Handoff incomplete")
    review = seat(reader, "start", "--task", "Check source links only")["flag"]
    reserve(reader, "freeze", "R2.T1")
    reserve(reader, "thaw", "R2.T1")
    final = seat(reader, "stop", "--run-id", review["run_id"], "--knows", "Shared source identified",
                 "--checks", "Both coordinates map to the same brief")["flag"]
    verify(final["phase"] == "stopped" and not seat(writer, "pickup")["active_matrix_freezes"], "Run left open")
    for alias in ("web", "unassigned"):
        opening = seat(reader, "start", "--task", "Inspect release status", repo=alias)["flag"]
        closing = seat(reader, "stop", "--run-id", opening["run_id"], "--knows", "Release still on hold", repo=alias)
        verify(closing["flag"]["placement"] == "zone_private" and not (work / alias / ".hzm").exists(),
               "Private flag landed in a public or unclassified project")
    recipe = {"schema_version": "harmonizer.guarded_run.v1", "name": "check-example",
              "nodes": [{"id": "check", "cmd": ["{python}", "-I", "-c", "print('ready')"],
                         "guards": [{"type": "stdout_contains", "text": "ready"}]}]}
    recipe_file = work / "check.json"
    for expected, code in [("DONE", 0), ("ESCALATE", 4)]:
        recipe_file.write_text(json.dumps(recipe), encoding="utf-8")
        run("guarded_run", "validate", str(recipe_file))
        receipt = json.loads(run("guarded_run", "run", str(recipe_file), "--json", code=code))
        verify(receipt["status"] == expected, "Incorrect guard verdict")
        recipe["nodes"][0]["cmd"][-1] = "print('ready'); raise SystemExit(1)"


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="cockpit-example-") as path:
        handoff(Path(path).resolve())
    print("PASS  Registry filtered. Public and unclassified flags stayed private.")
    print("PASS  Shared source conflict detected. Wrong run refused. Reservations released.")
    print("PASS  Blocker handed off. Reviewer stopped. Guards completed and escalated as expected.")


if __name__ == "__main__":
    main()
