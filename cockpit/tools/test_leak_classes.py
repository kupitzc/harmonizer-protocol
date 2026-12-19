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


def test_registry_drops_a_token_shaped_project_id_without_naming_it(tmp_path: Path) -> None:
    ws = _ws(tmp_path, [{"id": f"team_{GHP}".lower(), "path": "p", "visibility": "public"},
                        {"id": "ok", "path": "ok", "visibility": "public"}])
    snap = hzm_paths.load_projects_index(ws)
    assert list(snap) == ["ok"] and snap.withheld_count == 1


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


# --- Registry robustness (live regression: a legitimate local-only "local-private" row) -------

# Same shape as a real workspace registry (generic names): public and private rows plus two
# local-only rows, one of them with an ID that matches the reserved local_private pattern.
_REAL_SHAPE = [
    *({"id": f"pub-{i}", "path": f"projects/pub-{i}", "visibility": "public", "status": "active"} for i in range(6)),
    *({"id": f"priv-{i}", "path": f"projects/priv-{i}", "visibility": "private", "status": "active"} for i in range(8)),
    {"id": "local-private", "path": "local_private", "visibility": "local-only", "status": "active"},
    {"id": "case-files", "path": "case_files", "visibility": "local-only", "status": "active"},
]


def test_real_registry_shape_parses_and_local_only_reserved_id_resolves_locally(tmp_path: Path) -> None:
    import seat_flag

    ws = _ws(tmp_path, [dict(r) for r in _REAL_SHAPE])
    snap = hzm_paths.load_projects_index(ws)
    assert len(snap) == len(_REAL_SHAPE) and snap.withheld_count == 0
    assert snap["local-private"]["visibility"] == "local_only"
    assert hzm_paths.resolve_repo(ws, "local-private")[2] == "local_only"
    assert len(seat_flag.load_projects_index(ws)) == len(_REAL_SHAPE)
    assert seat_flag.resolve_repo(ws, "local-private")[0] == "local-private"
    rid = cross_invoke._resolve_repo_cached(ws, "local-private", snap)[0]
    assert rid == "local-private" and hzm_paths.outbound_repo_id(rid).startswith("<withheld:")


def test_reserved_id_on_a_non_local_project_is_dropped_but_the_registry_survives(tmp_path: Path) -> None:
    ws = _ws(tmp_path, [{"id": "local-private", "path": "lp", "visibility": "public"},
                        {"id": "fine", "path": "fine", "visibility": "public"}])
    snap = hzm_paths.load_projects_index(ws)
    assert list(snap) == ["fine"] and snap.withheld_count == 1


def test_reserved_id_inside_a_local_only_parent_is_kept_as_local_only(tmp_path: Path) -> None:
    ws = _ws(tmp_path, [{"id": "vault", "path": "vault", "visibility": "local_only"},
                        {"id": "local-private", "path": "vault/inner", "visibility": "public"}])
    snap = hzm_paths.load_projects_index(ws)
    assert "local-private" in snap
    assert hzm_paths.resolve_repo(ws, "local-private")[2] == "local_only"


def test_duplicate_ids_drop_every_row_and_cannot_widen_visibility(tmp_path: Path) -> None:
    ws = _ws(tmp_path, [{"id": "twin", "path": "secret", "visibility": "local_only"},
                        {"id": "twin", "path": "open", "visibility": "public"},
                        {"id": "fine", "path": "fine", "visibility": "public"}])
    snap = hzm_paths.load_projects_index(ws)
    assert list(snap) == ["fine"] and snap.blocked_ids == {"twin"}
    with pytest.raises(ValueError, match="Ambiguous"):
        hzm_paths.resolve_repo(ws, "twin")
    with pytest.raises(ValueError, match="Ambiguous"):
        cross_invoke._resolve_repo_cached(ws, "twin", snap)
    # The dropped local-only row still makes its path local-only.
    assert hzm_paths.resolve_repo(ws, "secret")[2] == "local_only"
    assert hzm_paths.is_local_only_path(ws / "secret" / "x", snap)


def test_local_only_reserved_id_never_appears_outbound(tmp_path: Path) -> None:
    import cockpit_hud
    import seat_bus

    ws = _ws(tmp_path, [dict(r) for r in _REAL_SHAPE])
    # Bus record (local-only store) carries the withheld form.
    sent = seat_bus.send_message(ws, repo_arg="local-private", from_seat="neon", to_seats=["mira"],
                                 subject="hi", body="hello", allow_local_paths=True)
    assert sent["message"]["repo_id"].startswith("<withheld:")
    # Status file and run listing drop it.
    d = hzm_paths.runs_dir(ws) / "run_20261218T000000Z_neon_to_mira_aaaaaaaa"
    d.mkdir(parents=True)
    run_status.write_status(d / "status.json", {"state": "working", "repo_id": "local-private"})
    # Cold boot rel-path envelope for the global workspace and for the project itself.
    pkts = [cold_boot.build_cold_boot_packet(ws, repo_arg=r, seat="neon", include_pickup=True, rel_paths=True)
            for r in ("_global", "local-private")]
    hud = cockpit_hud._scan_live_calls(ws)
    for blob in (json.dumps(run_status.list_runs(ws)), (d / "status.json").read_text(encoding="utf-8"),
                 *(json.dumps(p) for p in pkts), json.dumps(hud)):
        assert "local-private" not in blob and "local_private" not in blob


# === Round 5 ===================================================================================

def _cloud_peer(ws: Path, tmp_path: Path, seat: str = "cloudy") -> None:
    script = tmp_path / f"mock_{seat}.py"
    script.write_text("import sys\nsys.stdin.read()\nprint('{\"result\": \"ok\"}')\n", encoding="utf-8")
    cross_invoke.register_adapter(ws, cross_invoke.AdapterSpec(
        seat=seat, driver="command", hosting="cloud", model_family="openai",
        cmd_template=["{python}", str(script)], enforceable_read_only=True))


def _pub_with_restricted_child(tmp_path: Path, child_rows: list[dict]) -> Path:
    ws = _ws(tmp_path / "ws", [{"id": "pub", "path": "pub", "visibility": "public", "status": "active"}])
    (ws / "pub" / "pkg").mkdir()
    (ws / "pub" / "secretchild").mkdir()
    rows = json.loads((ws / "projects.json").read_text(encoding="utf-8"))["projects"] + child_rows
    (ws / "projects.json").write_text(json.dumps({"projects": rows}), encoding="utf-8")
    return ws


# A1: a local-only child whose ID is malformed still restricts its path.
def test_malformed_id_local_only_child_stays_hidden_and_local(tmp_path: Path) -> None:
    ws = _pub_with_restricted_child(tmp_path, [{"id": "Bad ID!", "path": "pub/secretchild",
                                                "visibility": "local_only"}])
    snap = hzm_paths.load_projects_index(ws)
    assert snap.withheld_count == 1
    pkt = cold_boot.build_cold_boot_packet(ws, repo_arg="pub", include_pickup=False, rel_paths=True)
    assert "secretchild/" not in pkt["core_dirs"]["project"] and "pkg/" in pkt["core_dirs"]["project"]
    assert hzm_paths.resolve_repo(ws, "pub/secretchild")[2] == "local_only"
    _cloud_peer(ws, tmp_path)
    with pytest.raises(cross_invoke.PolicyRefusalError):
        cross_invoke.invoke_seat(ws, from_seat="neon", to_seat="cloudy", repo_arg="pub/secretchild",
                                 prompt="go", authorized_by="colin", dry_run=True, ignore_alloc=True)


# A2 + A3: a duplicated ID over a local-only child, and a public alias at the same path.
def test_duplicate_id_and_public_alias_cannot_widen_a_restricted_path(tmp_path: Path) -> None:
    ws = _pub_with_restricted_child(tmp_path, [
        {"id": "twin", "path": "pub/secretchild", "visibility": "local_only"},
        {"id": "twin", "path": "elsewhere", "visibility": "public"},
        {"id": "alias", "path": "pub/secretchild", "visibility": "public"},
    ])
    snap = hzm_paths.load_projects_index(ws)
    assert "twin" not in snap and snap["alias"]["visibility"] == "local_only"
    assert hzm_paths.resolve_repo(ws, "alias")[2] == "local_only"
    pkt = cold_boot.build_cold_boot_packet(ws, repo_arg="pub", include_pickup=False, rel_paths=True)
    assert "secretchild/" not in json.dumps(pkt)


# A4: a dropped local-only parent with a private child: every resolver and placement agrees.
def test_dropped_local_only_parent_governs_private_child_everywhere(tmp_path: Path) -> None:
    import seat_flag

    ws = _ws(tmp_path / "ws", [
        {"id": "Not Valid", "path": "vault", "visibility": "local_only"},
        {"id": "child", "path": "vault/child", "visibility": "private"},
    ])
    canon = hzm_paths.resolve_repo(ws, "child")
    flags = seat_flag.resolve_repo(ws, "child")
    assert canon[2] == flags[2] == "local_only"
    assert hzm_paths.hzm_state_dir(ws, *canon)[1] == seat_flag.hzm_state_dir(ws, *flags)[1] == "zone_private"


# A5: the cold-boot projection keeps the typed snapshot and its restrictions.
def test_effective_snapshot_keeps_the_typed_index(tmp_path: Path) -> None:
    ws = _pub_with_restricted_child(tmp_path, [{"id": "Bad ID!", "path": "pub/secretchild",
                                                "visibility": "local_only"}])
    snap = cold_boot.effective_snapshot(hzm_paths.load_projects_index(ws))
    assert isinstance(snap, hzm_paths.ProjectIndex)
    assert snap.effective_visibility(ws / "pub" / "secretchild") == "local_only"


# B1-B4: identifiers checked in their original form; refusals never echo the value.
@pytest.mark.parametrize("field", ["swarm_id", "authorized_by", "owned_files", "parent_run_id", "session_id"])
def test_call_refuses_forbidden_original_values_without_echo(tmp_path: Path, field: str) -> None:
    ws = _ws(tmp_path / "ws", [{"id": "pub", "path": "pub", "visibility": "public"}])
    _cloud_peer(ws, tmp_path)
    bad = {"swarm_id": f"s-{GHP}", "authorized_by": GHP, "owned_files": [HOME + "\\x.py"],
           "parent_run_id": f"run_{GHP}", "session_id": GHP}[field]
    with pytest.raises(ValueError) as exc:
        cross_invoke.invoke_seat(ws, from_seat="neon", to_seat="cloudy", repo_arg="pub", prompt="go",
                                 channel="room--ok", post_to_bus=False, dry_run=True, ignore_alloc=True,
                                 **({"authorized_by": "colin"} if field != "authorized_by" else {}),
                                 **{field: bad})
    msg = str(exc.value)
    assert GHP not in msg and "bobsecret" not in msg
    assert field in msg or "pattern" in msg


def test_authorized_by_from_environment_is_checked_too(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = _ws(tmp_path / "ws", [{"id": "pub", "path": "pub", "visibility": "public"}])
    monkeypatch.setenv("HZM_AUTHORIZED_BY", GHP)
    with pytest.raises(ValueError):
        cross_invoke.invoke_seat(ws, from_seat="neon", to_seat="mira", repo_arg="pub", prompt="go",
                                 dry_run=True, ignore_alloc=True)


def test_owned_files_must_be_repository_relative(tmp_path: Path) -> None:
    ws = _ws(tmp_path / "ws", [{"id": "pub", "path": "pub", "visibility": "public"}])
    with pytest.raises(ValueError, match="repository-relative"):
        cross_invoke.invoke_seat(ws, from_seat="neon", to_seat="mira", repo_arg="pub", prompt="go",
                                 owned_files=["D:/elsewhere/x.py"], dry_run=True, ignore_alloc=True)


def test_unregistered_token_shaped_project_is_not_echoed(tmp_path: Path) -> None:
    ws = _ws(tmp_path / "ws", [{"id": "pub", "path": "pub", "visibility": "public"}])
    for arg in (f"Team{GHP}", f"x{AIZ}"):
        with pytest.raises(ValueError) as exc:
            cross_invoke.invoke_seat(ws, from_seat="neon", to_seat="mira", repo_arg=arg, prompt="go",
                                     dry_run=True, ignore_alloc=True)
        assert GHP not in str(exc.value) and AIZ not in str(exc.value)
        with pytest.raises(ValueError) as exc2:
            hzm_paths.resolve_repo(ws, arg)
        assert arg not in str(exc2.value)


# B5: a mixed-case key as a registry ID is checked before lowercasing.
def test_registry_checks_the_original_id_before_lowercasing(tmp_path: Path) -> None:
    ws = _ws(tmp_path, [{"id": AIZ[:40], "path": "p", "visibility": "local_only"},
                        {"id": "ok", "path": "ok", "visibility": "public"}])
    snap = hzm_paths.load_projects_index(ws)
    assert list(snap) == ["ok"] and snap.withheld_count == 1


# B6: seat_flag has no separate patterns; a prefixed token as a seat name never reaches a filename.
def test_seat_flag_uses_the_shared_patterns(tmp_path: Path) -> None:
    import seat_flag

    assert not hasattr(seat_flag, "FORBIDDEN_PATTERNS")
    with pytest.raises(ValueError) as exc:
        seat_flag._seat(f"team_{GHP}".lower())
    assert GHP.lower() not in str(exc.value).lower()
    with pytest.raises(ValueError):
        seat_flag._check_safe_text([json.dumps({"note": "-I/home/bob/include"})])


# B7: parent_run_id carrying a token never reaches a bus record.
def test_bus_refuses_token_in_parent_run_id(tmp_path: Path) -> None:
    import seat_bus

    ws = _ws(tmp_path / "ws", [{"id": "pub", "path": "pub", "visibility": "public"}])
    with pytest.raises(ValueError) as exc:
        seat_bus.send_message(ws, repo_arg="pub", from_seat="neon", to_seats=["mira"], subject="s", body="b",
                              parent_run_id=f"run_{GHP}")
    assert GHP not in str(exc.value)
    assert not [p for p in ws.rglob("*.json") if "channels" in p.parts]


# C1-C3: glued lowercase sk-, nested JSON escapes, a home path glued to a flag.
def test_redaction_handles_glued_nested_and_flag_attached_values(tmp_path: Path) -> None:
    import seat_bus

    sk_glued = "team" + "s" + "k-" + "abcdefghij0123456789xyz"
    nested = json.dumps(json.dumps({"k": GHP.replace("_", "\\u005f")}))
    flag_path = "-I/home/bobsecret/include"
    for text in (sk_glued, nested, flag_path):
        assert hzm_paths.has_forbidden_text(text), text
        assert not hzm_paths.has_forbidden_text(cross_invoke._bus_safe(text, "public"))
    ws = _ws(tmp_path / "ws", [{"id": "pub", "path": "pub", "visibility": "public"}])
    for text in (sk_glued, nested, flag_path):
        with pytest.raises(ValueError):
            seat_bus.send_message(ws, repo_arg="pub", from_seat="neon", to_seats=["mira"], subject="s", body=text)


# D: the bus uses the caller's resolution and ties the local-path permission to it.
def test_bus_uses_the_callers_resolution_and_never_re_resolves(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import seat_bus

    ws = _ws(tmp_path / "ws", [{"id": "lp", "path": "lp", "visibility": "local_only"},
                               {"id": "pub", "path": "pub", "visibility": "public"}])
    resolved = hzm_paths.resolve_repo(ws, "lp")
    monkeypatch.setattr(seat_bus, "resolve_repo",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not re-resolve")))
    sent = seat_bus.send_message(ws, repo_arg="pub", from_seat="neon", to_seats=["mira"], subject="s",
                                 body=f"see {HOME}\\file", allow_local_paths=True, resolved=resolved)
    assert sent["message"]["placement"] != "in_repo"
    # A non-local resolution never gets the local-path permission, whatever the caller asks.
    with pytest.raises(ValueError):
        seat_bus.send_message(ws, repo_arg="lp", from_seat="neon", to_seats=["mira"], subject="s",
                              body=f"see {HOME}\\file", allow_local_paths=True,
                              resolved=hzm_paths.resolve_repo(ws, "pub"))


# E: locked, terminal-final writes.
def test_terminal_status_never_changes_state_even_under_interleaving(tmp_path: Path) -> None:
    import threading

    path = tmp_path / "status.json"
    assert run_status.write_status(path, {"state": "working"})
    assert run_status.write_status(path, {"state": "done"})
    assert not run_status.write_status(path, {"state": "working"})
    assert not run_status.write_status(path, {"state": "failed"})  # terminal -> other terminal
    assert run_status.write_status(path, {"state": "done", "reply_msg_id": "m_1"})

    path2 = tmp_path / "status2.json"
    run_status.write_status(path2, {"state": "working"})
    stop = threading.Event()

    def beat() -> None:
        while not stop.is_set():
            run_status.write_status(path2, {"state": "working"})

    threads = [threading.Thread(target=beat) for _ in range(3)]
    for t in threads:
        t.start()
    run_status.write_status(path2, {"state": "timeout"})
    stop.set()
    for t in threads:
        t.join()
    assert json.loads(path2.read_text(encoding="utf-8"))["state"] == "timeout"


# F: numeric overflow drops the key; reads never raise.
def test_huge_numbers_drop_their_key_and_reads_survive(tmp_path: Path) -> None:
    doc = run_status.sanitize_status({"state": "working", "elapsed_sec": 10**350, "heartbeat_sec": -1,
                                      "timeout_sec": 10**30, "pid": 7})
    assert doc == {"state": "working", "pid": 7}
    d = hzm_paths.runs_dir(tmp_path) / "run_20261218T000000Z_neon_to_mira_aaaaaaaa"
    d.mkdir(parents=True)
    (d / "status.json").write_text('{"state": "working", "elapsed_sec": 1' + "0" * 350 + "}", encoding="utf-8")
    row, status = run_status.read_status(tmp_path, d.name)
    assert row["state"] in run_status.SUMMARY_STATES and "elapsed_sec" not in (status or {})


# G: a reserved local-only project's ID never leaks through delta_doc, terse or Markdown output.
def test_reserved_local_only_id_never_leaks_through_the_boot_packet(tmp_path: Path) -> None:
    ws = _ws(tmp_path / "ws", [{"id": "local-private", "path": "local_private", "visibility": "local-only",
                                "status": "active"}])
    state, _ = hzm_paths.hzm_state_dir(ws, *hzm_paths.resolve_repo(ws, "local-private"))
    state.mkdir(parents=True, exist_ok=True)
    (state / "PROJECT_DELTA.md").write_text("# delta\n", encoding="utf-8")
    pkt = cold_boot.build_cold_boot_packet(ws, repo_arg="local-private", seat="neon", include_pickup=True,
                                           rel_paths=True)
    for blob in (json.dumps(pkt), pkt["terse_block"], pkt["markdown"]):
        assert "local-private" not in blob and "local_private" not in blob
