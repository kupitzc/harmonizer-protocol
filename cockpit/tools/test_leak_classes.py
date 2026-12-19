"""Round-4 regression tests: one per reproduction, plus the self-attack cases that went with them.

Tokens and home paths are built at runtime so no scanner sees a literal secret in this file.
"""
from __future__ import annotations

import builtins
import io
import json
from pathlib import Path

import cold_boot
import cross_invoke
import hzm_paths
import pytest
import run_status

GHP = "gh" + "p_" + "Q1w2E3r4T5y6U7i8O9p0" + "Zz"  # 22 chars after the prefix
SKK = "s" + "k-" + "Ab1Cd2Ef3Gh4Ij5Kl6Mn7"
AIZ = "AI" + "za" + "B" * 34
HOME = "C:" + "\\Users\\" + "bobsecret"


def _ws(tmp_path: Path, projects: list[dict]) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    for row in projects:
        (tmp_path / row["path"]).mkdir(parents=True, exist_ok=True)
    (tmp_path / "audit_lane").mkdir(exist_ok=True)
    (tmp_path / "projects.json").write_text(json.dumps({"projects": projects}), encoding="utf-8")
    return tmp_path


# --- Item 5: token boundary (prefix / suffix / underscore / glued) ---------------------------

@pytest.mark.parametrize("text", [
    f"team_{GHP}", f"team{GHP}", f"{GHP}_suffix", f"x-{SKK}", f"xx{SKK}", f"_{AIZ}", f"pre{AIZ}post",
    f"github_pat_{'A1' * 12}", f"[{GHP}]", f"team_{GHP}".upper().replace("GHP_", "ghp_"),
    GHP.replace("_", "\\u005f"), GHP.replace("_", "%5F"),  # escaped underscore
    HOME, HOME.replace("\\", "\\u005c"), HOME.replace("\\", "%5C").replace(":", "%3A"), HOME.replace("\\", "\\\\"),
])
def test_prefixed_and_suffixed_tokens_are_caught_everywhere(text: str) -> None:
    assert hzm_paths.has_forbidden_text(text)
    with pytest.raises(ValueError):
        hzm_paths.check_safe_text([text])
    assert not hzm_paths.has_forbidden_text(hzm_paths.redact_secrets(text))


def test_ordinary_words_containing_sk_dash_are_not_tokens() -> None:
    for text in ("risk-assessment-for-the-quarterly-plan-2026", "desk-booking-calendar-for-team-b",
                 "task-queue-depth-and-latency-metrics"):
        assert not hzm_paths.has_forbidden_text(text)


# --- Item 6: tokens as seat / channel / repo IDs ---------------------------------------------

@pytest.mark.parametrize("value", [f"team_{GHP}".lower(), f"x-{SKK}", SKK, f"{GHP}".lower() + "-x"])
def test_identifier_cleaners_refuse_tokens_without_echoing_them(value: str) -> None:
    for fn in (hzm_paths.clean_seat, hzm_paths.clean_channel, hzm_paths.clean_repo_id, hzm_paths.clean_slug):
        with pytest.raises(ValueError) as exc:
            fn(value)
        assert value not in str(exc.value) and value.lower() not in str(exc.value)


def test_mixed_case_token_seat_is_refused_before_lowercasing() -> None:
    # "AIza..." lowercases to "aiza...", which no pattern matches: the typed value is checked too.
    with pytest.raises(ValueError):
        hzm_paths.clean_seat(AIZ[:40])


def test_registry_refuses_token_shaped_project_ids(tmp_path: Path) -> None:
    ws = _ws(tmp_path, [{"id": f"team_{GHP}".lower(), "path": "p", "visibility": "public"}])
    with pytest.raises(ValueError):
        hzm_paths.load_projects_index(ws)


def test_token_as_caller_seat_is_refused_before_any_run_or_message_id(tmp_path: Path) -> None:
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public"}])
    bad = f"team_{GHP}".lower()
    with pytest.raises(ValueError):
        cross_invoke.invoke_seat(ws, from_seat=bad, to_seat="mira", repo_arg="pub", prompt="go",
                                 authorized_by="colin", dry_run=True, ignore_alloc=True)
    with pytest.raises(ValueError):
        cross_invoke.invoke_seat(ws, from_seat="neon", to_seat="mira", repo_arg="pub", prompt="go",
                                 authorized_by="colin", channel=f"room--{SKK}".lower(), dry_run=True,
                                 ignore_alloc=True)
    runs = hzm_paths.runs_dir(ws)
    assert not runs.exists() or not any(runs.iterdir())
    assert all(GHP.lower() not in p.name.lower() for p in ws.rglob("*"))


def test_derived_repo_id_from_a_token_named_directory_is_refused(tmp_path: Path) -> None:
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public"}])
    (ws / f"team_{GHP}").mkdir()
    with pytest.raises(ValueError) as exc:
        cross_invoke._resolve_repo_cached(ws, f"team_{GHP}", hzm_paths.load_projects_index(ws))
    assert GHP not in str(exc.value)


def test_legacy_run_dir_with_a_token_in_its_name_is_withheld(tmp_path: Path) -> None:
    runs = hzm_paths.runs_dir(tmp_path)
    bad = runs / f"run_20261218T000000Z_team_{GHP.lower()}_to_mira_aaaaaaaa"
    bad.mkdir(parents=True)
    (bad / "status.json").write_text(json.dumps({"state": "working", "from_seat": f"team_{GHP}",
                                                 "timeout_sec": 30}), encoding="utf-8")
    rows = run_status.list_runs(tmp_path)
    blob = json.dumps(rows)
    assert GHP.lower() not in blob.lower() and rows[0]["run_id"].startswith("<withheld:")
    assert "from_seat" not in rows[0] or rows[0]["from_seat"] is None
    with pytest.raises(ValueError) as exc:
        run_status.read_status(tmp_path, bad.name)
    assert GHP.lower() not in str(exc.value).lower()


# --- Item 7: terminal states are final ---------------------------------------------------------

def test_late_heartbeat_cannot_overwrite_done(tmp_path: Path) -> None:
    tracker = run_status.RunTracker(tmp_path, {"run_id": "run_20261218T000000Z_neon_to_mira_aaaaaaaa"})
    tracker.set("started")
    tracker.set("done", receipt_status="COMPLETED")
    tracker.set("working", heartbeats=9, output_bytes=5)  # the delayed scan from the heartbeat thread
    doc = json.loads((tmp_path / "status.json").read_text(encoding="utf-8"))
    assert doc["state"] == "done" and doc.get("heartbeats") == 0
    tracker.set(reply_msg_id="m_1")  # field-only updates after terminal are still allowed
    assert json.loads((tmp_path / "status.json").read_text(encoding="utf-8"))["reply_msg_id"] == "m_1"


def test_write_status_itself_refuses_terminal_to_active(tmp_path: Path) -> None:
    path = tmp_path / "status.json"
    assert run_status.write_status(path, {"state": "timeout"})
    assert not run_status.write_status(path, {"state": "working"})  # e.g. a second writer process
    assert json.loads(path.read_text(encoding="utf-8"))["state"] == "timeout"


# --- Item 8: typed / enum-checked keys; a bad key drops alone --------------------------------

def test_malformed_values_drop_only_their_key() -> None:
    doc = run_status.sanitize_status({
        "schema_version": run_status.STATUS_SCHEMA, "state": "working", "timeout_sec": "abc",
        "error_kind": f"see {HOME}", "output_bytes": -5, "elapsed_sec": float("nan"), "pid": True,
        "heartbeat_utc": "yesterday", "driver": "command", "from_seat": "neon", "role": "Worker Bee",
        "exit_code": -1, "contained": "yes", "cleanup": {"ok": True, "scope": "rm -rf"},
        "history": [{"state": "started", "utc": "2026-12-18T00:00:00Z"}, {"state": "pwned", "utc": "x"}],
    })
    assert doc["state"] == "working" and doc["driver"] == "command" and doc["from_seat"] == "neon"
    assert doc["exit_code"] == -1
    for gone in ("timeout_sec", "error_kind", "output_bytes", "elapsed_sec", "pid", "heartbeat_utc", "role",
                 "contained"):
        assert gone not in doc, gone
    assert doc["cleanup"] == {"ok": True}
    assert doc["history"] == [{"state": "started", "utc": "2026-12-18T00:00:00Z"}]
    assert "withheld" not in doc


def test_malformed_timeout_does_not_hide_live_calls_in_the_hud(tmp_path: Path) -> None:
    import cockpit_hud

    runs = hzm_paths.runs_dir(tmp_path)
    good = runs / "run_20261218T000001Z_neon_to_mira_aaaaaaaa"
    bad = runs / "run_20261218T000002Z_neon_to_mira_bbbbbbbb"
    for d, timeout in ((good, 600), (bad, "soon")):
        d.mkdir(parents=True)
        (d / "status.json").write_text(json.dumps({
            "state": "working", "timeout_sec": timeout, "started_utc": hzm_paths.utc_now_str(),
            "heartbeat_utc": hzm_paths.utc_now_str()}), encoding="utf-8")
    calls = cockpit_hud._scan_live_calls(tmp_path)
    assert {c["run_id"] for c in calls} == {good.name, bad.name}
    assert next(c for c in calls if c["run_id"] == bad.name)["timeout_sec"] is None


@pytest.mark.parametrize("payload", ["[]", "null", "{\"state\": 5}", "{\"history\": \"x\"}", "not json",
                                     "{\"adapter\": \"str\", \"timeout_sec\": {}}"])
def test_malformed_status_files_never_break_listing(tmp_path: Path, payload: str) -> None:
    d = hzm_paths.runs_dir(tmp_path) / "run_20261218T000000Z_neon_to_mira_cccccccc"
    d.mkdir(parents=True)
    (d / "status.json").write_text(payload, encoding="utf-8")
    (d / "request.json").write_text(payload, encoding="utf-8")
    rows = run_status.list_runs(tmp_path)
    assert len(rows) == 1 and rows[0]["state"] in run_status.SUMMARY_STATES


# --- Item 9: one redaction choke point for bus bodies ------------------------------------------

def _escaped_path_script(tmp_path: Path) -> Path:
    p = tmp_path / "mock_escaped_ok.py"
    p.write_text(
        "import json, sys\nsys.stdin.read()\n"
        f"print(json.dumps({{'result': json.dumps({{'cwd': {HOME + chr(92) + 'proj'!r}, 'k': {GHP!r}}})}}))\n",
        encoding="utf-8", newline="\n")
    return p


@pytest.mark.parametrize("repo", ["pub", "priv"])
def test_successful_reply_with_escaped_home_path_is_redacted_on_the_bus(tmp_path: Path, repo: str) -> None:
    ws = _ws(tmp_path / "ws", [{"id": "pub", "path": "pub", "visibility": "public"},
                               {"id": "priv", "path": "priv", "visibility": "private"}])
    cross_invoke.register_adapter(ws, cross_invoke.AdapterSpec(
        seat="esc", driver="command", hosting="local", cmd_template=["{python}", str(_escaped_path_script(tmp_path))]))
    res = cross_invoke.invoke_seat(ws, from_seat="neon", to_seat="esc", repo_arg=repo, prompt="go",
                                   authorized_by="colin", timeout_sec=30, ignore_alloc=True)
    assert res["status"] == "COMPLETED"
    assert res["reply_msg_id"], res.get("bus_error")
    bus_files = [p for p in ws.rglob("*") if p.is_file() and "channels" in p.parts]
    assert bus_files
    blob = "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in bus_files)
    assert "bobsecret" not in blob and GHP not in blob


# --- Items 2, 3, 4: cold boot outbound names and visibility ------------------------------------

def test_public_dir_named_like_a_token_is_not_in_core_dirs(tmp_path: Path) -> None:
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public", "status": "active"}])
    (ws / "pub" / f"team_{GHP}").mkdir()
    (ws / "pub" / "pkg").mkdir()
    (ws / f"x{GHP}").mkdir()
    pkt = cold_boot.build_cold_boot_packet(ws, repo_arg="pub", include_pickup=False, rel_paths=True)
    blob = json.dumps(pkt)
    assert GHP not in blob and "pkg/" in pkt["core_dirs"]["project"]


def test_public_child_inside_local_only_parent_uses_effective_visibility(tmp_path: Path) -> None:
    ws = _ws(tmp_path, [
        {"id": "scratch", "path": "scratch", "visibility": "local_only", "status": "active"},
        {"id": "inner-pub", "path": "scratch/inner", "visibility": "public", "status": "active"},
        {"id": "ok-pub", "path": "okpub", "visibility": "public", "status": "active"},
    ])
    pkt = cold_boot.build_cold_boot_packet(ws, repo_arg="_global", include_pickup=False, rel_paths=True)
    ids = [p["id"] for p in pkt["active_projects"]]
    assert ids == ["ok-pub"]
    target = cold_boot.build_cold_boot_packet(ws, repo_arg="inner-pub", include_pickup=False, rel_paths=False)
    assert target["project"]["visibility"] == "local_only"


def test_non_enum_visibility_never_reaches_the_active_list(tmp_path: Path) -> None:
    ws = _ws(tmp_path, [
        {"id": "weird", "path": "weird", "visibility": HOME, "status": "active"},
        {"id": "weird2", "path": "weird2", "visibility": "Public!", "status": "active"},
        {"id": "weird3", "path": "weird3", "visibility": 7, "status": "active"},
        {"id": "fine", "path": "fine", "visibility": "public", "status": "active"},
    ])
    snap = hzm_paths.load_projects_index(ws)
    assert snap["weird"]["visibility"] == "local_only" and snap["weird"]["visibility_invalid"]
    for rel in (False, True):
        pkt = cold_boot.build_cold_boot_packet(ws, repo_arg="_global", include_pickup=False, rel_paths=rel)
        assert [p["id"] for p in pkt["active_projects"]] == ["fine"]
        assert "bobsecret" not in json.dumps(pkt["active_projects"])
    # A child of an invalid-visibility project inherits "most restrictive".
    assert hzm_paths.is_local_only_path(ws / "weird" / "sub", snap)


# --- Item 1: one registry read on every boot path, pickup included ----------------------------

@pytest.mark.parametrize(("repo", "seat", "rel"), [("pub", "neon", True), ("pub", "neon", False),
                                                   ("_global", "neon", True), (None, "neon", False),
                                                   ("priv", None, True), ("nope", "neon", True)])
def test_registry_is_read_once_on_every_boot_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                  repo: str | None, seat: str | None, rel: bool) -> None:
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public", "status": "active"},
                        {"id": "priv", "path": "priv", "visibility": "private", "status": "active"}])
    reads: list[str] = []
    depth = [0]  # read_text -> Path.open -> io.open is one read: count only the outermost call
    real_read_text, real_read_bytes, real_open = Path.read_text, Path.read_bytes, builtins.open
    real_path_open = Path.open

    def _wrap(real):
        def inner(target, *a, **k):
            if depth[0] == 0 and str(target).endswith("projects.json"):
                reads.append(str(target))
            depth[0] += 1
            try:
                return real(target, *a, **k)
            finally:
                depth[0] -= 1
        return inner

    read_text, read_bytes, path_open, b_open = (_wrap(real_read_text), _wrap(real_read_bytes),
                                                _wrap(real_path_open), _wrap(real_open))
    monkeypatch.setattr(Path, "read_text", read_text)
    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    monkeypatch.setattr(Path, "open", path_open)
    monkeypatch.setattr(builtins, "open", b_open)
    monkeypatch.setattr(io, "open", b_open)
    cold_boot.build_cold_boot_packet(ws, repo_arg=repo, cwd=ws / "pub", seat=seat, include_pickup=True,
                                     rel_paths=rel)
    assert len(reads) == 1, reads
