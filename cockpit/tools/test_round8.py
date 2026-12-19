"""Round-8 regression tests: one per reproduction, through the real entry point where one was used.

Tokens and home paths are built at runtime so no scanner sees a literal secret in this file.
"""
from __future__ import annotations

import ast
import http.server
import io
import json
import threading
import time
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

import alloc_watch
import cockpit_hud
import cold_boot
import cross_invoke
import hzm_paths
import pytest
import run_status
import seat_flag

GHP = "gh" + "p_" + "Q1w2E3r4T5y6U7i8O9p0" + "Zz"
SPACE_HOME = "C:" + "\\Users\\" + "Alice Smith"
PCT_HOME = "C:" + "%5CUsers%5C" + "%41lice"
POSIX_PCT = "/" + "home/" + "%41lice"


def _forms(home: str) -> list[str]:
    raw = home + "\\notes.txt"
    return [raw, json.dumps(raw), json.dumps(json.dumps(raw)), raw.replace("\\", "\\u005c"), raw.replace("\\", "%5C")]


FIXTURES = [*_forms(SPACE_HOME), *_forms(PCT_HOME), POSIX_PCT + "/x", json.dumps(POSIX_PCT + "/x")]


def _recoverable(text: str) -> bool:
    """True if a user name survives, also after decoding percent codes and escapes."""
    decoded = hzm_paths.fold_separator_escapes(text)
    return any(n in t for t in (text, decoded) for n in ("Smith", "Alice", "lice"))


def _ws(tmp_path: Path, projects: list[dict]) -> Path:
    for row in projects:
        (tmp_path / row["path"]).mkdir(parents=True, exist_ok=True)
    (tmp_path / "audit_lane").mkdir(exist_ok=True)
    (tmp_path / "projects.json").write_text(json.dumps({"projects": projects}), encoding="utf-8")
    return tmp_path


def _script(tmp_path: Path, name: str, body: str) -> Path:
    p = tmp_path / f"{name}.py"
    p.write_text(body, encoding="utf-8")
    return p


def _adapter(ws: Path, tmp_path: Path, seat: str, body: str, family: str = "unknown") -> None:
    script = _script(tmp_path, seat, body)
    cross_invoke.register_adapter(ws, cross_invoke.AdapterSpec(
        seat=seat, driver="command", hosting="local", model_family=family, cmd_template=["{python}", str(script)]))


def _status(res: dict) -> dict:
    return json.loads((Path(res["receipt_path"]).parent / "status.json").read_text(encoding="utf-8"))


# --- 1. user names are masked through to the next separator ---------------------------------

@pytest.mark.parametrize("text", FIXTURES)
def test_spaced_and_percent_coded_user_names_are_not_recoverable(text: str) -> None:
    assert hzm_paths.has_forbidden_text(text)
    red = hzm_paths.redact_secrets(text)
    assert not _recoverable(red) and not hzm_paths.has_forbidden_text(red)


def test_runtime_user_name_with_a_space_is_masked_in_every_form(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("USERNAME", "Alice Smith")
    monkeypatch.setenv("USERPROFILE", "D:\\Profiles\\Alice Smith")
    monkeypatch.setenv("HOME", "D:\\Profiles\\Alice Smith")
    for text in ("D:\\Profiles\\Alice Smith\\x", "D:%5CProfiles%5C%41lice%20Smith", "/mnt/Alice Smith/x",
                 "/mnt/%41lice%20Smith/x", json.dumps("D:\\Profiles\\Alice Smith")):
        red = hzm_paths.redact_secrets(text)
        assert not _recoverable(red), (text, red)


def test_final_check_never_accepts_a_partial_mask() -> None:
    for text in FIXTURES:
        assert not hzm_paths.has_forbidden_text(hzm_paths.redact_secrets(text))


@pytest.mark.parametrize("text", FIXTURES)
def test_bus_reply_never_carries_a_recoverable_user_name(tmp_path: Path, text: str) -> None:
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public"}])
    _adapter(ws, tmp_path, "rep", f"print({text!r})\n")
    res = cross_invoke.invoke_seat(ws, from_seat="claude", to_seat="rep", repo_arg="pub", prompt="p",
                                   authorized_by="Colin")
    assert res["status"] == "COMPLETED"
    for f in ws.rglob("msg_*.json"):
        assert not _recoverable(f.read_text(encoding="utf-8")), f


@pytest.mark.parametrize("text", FIXTURES[:5] + [GHP.replace("_", "\\u005f")])
@pytest.mark.parametrize("as_json", [True, False])
def test_cli_output_is_valid_and_masked(tmp_path: Path, text: str, as_json: bool, capsys) -> None:
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public"}])
    _adapter(ws, tmp_path, "rep", f"print({text!r})\n")
    code = cross_invoke.main(["call", "--root", str(ws), "--repo", "pub", "--from", "claude", "--to", "rep",
                              "--prompt", "p", "--authorized-by", "Colin", *(["--json"] if as_json else [])])
    cap = capsys.readouterr()
    assert not _recoverable(cap.out + cap.err) and GHP not in cap.out + cap.err
    if as_json:
        assert json.loads(cap.out)["status"] == "COMPLETED" and code == 0


@pytest.mark.parametrize("blob", FIXTURES)
def test_hud_responses_never_carry_a_recoverable_user_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                           blob: str) -> None:
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public"}])
    monkeypatch.setattr(cockpit_hud, "collect_telemetry", lambda root, cache=None: {
        "utc": "t", "workspace_name": "ws", "frontier": [], "rows": [{"subject": blob}],
        "triad": {"dense_summary": blob}, "signal_graph": {}})
    monkeypatch.setattr(cockpit_hud.alloc_watch, "write_live_snapshot", lambda root: {"markdown": blob})
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), cockpit_hud.make_handler(ws, "tok", cockpit_hud._CacheBox()))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        for path in ("/api/state", "/api/triad?format=text", "/api/triad", "/api/alloc.md"):
            with urllib.request.urlopen(base + path, timeout=5) as resp:
                body = resp.read().decode("utf-8")
                assert not _recoverable(body), path
                if path in ("/api/state", "/api/triad"):
                    json.loads(body)
    finally:
        server.shutdown()


def test_redaction_masks_original_spans_and_keeps_json_valid() -> None:
    doc = {"r": "tok " + GHP.replace("_", "\\u005f"), "cwd": "D:\\work\\new\\tab\\x"}
    masked = hzm_paths.redact_secrets(json.dumps(doc))
    back = json.loads(masked)
    assert back["cwd"] == doc["cwd"] and GHP not in masked


def test_redacting_stream_never_breaks_serialized_json() -> None:
    sink = io.StringIO()
    stream = hzm_paths.RedactingStream(sink)
    stream.write(json.dumps({"a": GHP.replace("_", "\\u005f"), "p": "D:\\x\\new"}, indent=2))
    assert GHP not in sink.getvalue() and json.loads(sink.getvalue())["p"] == "D:\\x\\new"


# --- 2. public fact by path, default deny ---------------------------------------------------

class _FakeResp:
    def __init__(self, payload: dict) -> None:
        self._raw = json.dumps(payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self) -> bytes:
        return self._raw


def _capture_cloud(monkeypatch: pytest.MonkeyPatch, ws: Path) -> list[bytes]:
    sent: list[bytes] = []

    def _open(req, *a, **k):
        sent.append(req.data)
        return _FakeResp({"choices": [{"message": {"content": "ok"}}]})

    monkeypatch.setattr(cross_invoke, "_http_open", _open)
    cross_invoke.register_adapter(ws, cross_invoke.AdapterSpec(
        seat="cloudy", driver="openai_compat_api", hosting="cloud", model="m", model_family="openai",
        base_url="https://example.invalid/v1"))
    return sent


@pytest.mark.parametrize("rows,target", [
    ([{"id": "pub", "path": "pub", "visibility": "public"},
      {"id": "kid", "path": "pub/subdir/kidsecret", "visibility": "zone_only"}], "pub/subdir"),
    ([{"id": "Bad Id!", "path": "pubx", "visibility": "public"},
      {"id": "kid2", "path": "pubx/kidsecret", "visibility": "zone_only"}], "pubx"),
])
def test_path_based_call_keeps_the_public_fact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                               rows: list[dict], target: str) -> None:
    ws = _ws(tmp_path, rows)
    sent = _capture_cloud(monkeypatch, ws)
    res = cross_invoke.invoke_seat(ws, from_seat="claude", to_seat="cloudy", repo_arg=target,
                                   prompt="p", authorized_by="Colin")
    assert res["status"] == "COMPLETED" and sent
    assert all(b"kidsecret" not in body for body in sent)


def test_unregistered_target_without_public_parent_lists_nothing_restricted(tmp_path: Path) -> None:
    ws = _ws(tmp_path, [{"id": "kid", "path": "loose/kidsecret", "visibility": "zone_only"},
                        {"id": "priv", "path": "privsib", "visibility": "private"}])
    pkt = cold_boot.build_cold_boot_packet(ws, repo_arg=None, cwd=ws / "loose", include_pickup=False,
                                           terse=True, rel_paths=True)
    text = json.dumps(pkt.get("core_dirs"))
    assert "kidsecret" not in text and "privsib" not in text


# --- 3. clipping happens after redaction; errors are fixed templates ------------------------

@pytest.mark.parametrize("fail", [False, True])
def test_long_reply_with_a_token_exposes_no_fragment(tmp_path: Path, fail: bool, capsys) -> None:
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public"}])
    body = "x" * 1977 + GHP
    _adapter(ws, tmp_path, "rep", f"import sys; print({body!r}); sys.exit({1 if fail else 0})\n")
    cross_invoke.main(["call", "--root", str(ws), "--repo", "pub", "--from", "claude", "--to", "rep",
                       "--prompt", "p", "--authorized-by", "Colin"])
    cap = capsys.readouterr()
    assert GHP[:8] not in cap.out + cap.err


def test_alloc_note_with_a_token_exposes_no_fragment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public"}])
    # Short enough not to be clipped: it must still be redacted (round 8 found it went out raw).
    alloc_watch.set_anchor(ws, platform="anthropic", remaining_pct=50.0, reset_utc="", note="y" * 54 + GHP,
                           source="manual")
    monkeypatch.setattr(seat_flag, "_resolve_seat_platform", lambda root, seat, aw: "anthropic")
    line, _ = seat_flag._packet_alloc_summary(ws, "claude", now=datetime.now(UTC))
    assert line is not None and GHP[:8] not in line


# Reviewed in round 9 with one question: can untrusted text cross this cut unredacted? Every entry is
# one of: a slice of a LIST (its items are sanitized where they are rendered); a hash or uuid hex; a
# parser offset or fixed prefix/suffix strip whose result is used whole or only compared; a slice of
# text that was already redacted (redact_clip internals, _bus_safe, note after redact_secrets); or
# redaction/decoding internals that never reach output. Byte cuts of file text and slices of raw
# stored text are not allowed (the doc-brief byte cut and the alloc reset-time slice were removed).
_SLICE_ALLOWLIST = {
    ("alloc_watch.py", "entry['settled_run_ids'][-MAX_SETTLED_HISTORY:]"), ("alloc_watch.py", "uuid.uuid4().hex[:12]"), ("cockpit_hud.py", "(a3.get('comms') or [])[:6]"),
    ("cockpit_hud.py", "(a3.get('freezes') or [])[:6]"), ("cockpit_hud.py", "(a3.get('plans') or [])[:8]"),
    ("cockpit_hud.py", "(campaigns.get('board_items') or [])[:20]"), ("cockpit_hud.py", "(data.get('scopes') or [])[:4]"),
    ("cockpit_hud.py", "(h1.get('items') or [])[:12]"), ("cockpit_hud.py", "(h2.get('items') or [])[:12]"),
    ("cockpit_hud.py", "board_items[:60]"), ("cockpit_hud.py", "cname[4:]"), ("cockpit_hud.py", "first.split()[1:]"),
    ("cockpit_hud.py", "flags[:28]"),
    ("cockpit_hud.py", "hzm_paths.outbound_repo_id(str(raw.get('repo_id') or raw.get('repo') or ''))[:32]"),
    ("cockpit_hud.py", "instance_id[:8]"), ("cockpit_hud.py", "keep[:8]"), ("cockpit_hud.py", "parts[0][:-1]"),
    ("cockpit_hud.py", "recent_files[:12]"), ("cockpit_hud.py", "rest[1:]"),
    ("cockpit_hud.py", "sorted(boundaries.values(), key=lambda b: (-b['activity'], -b['active_count'], b['slug']))[:6]"),
    ("cockpit_hud.py", "sorted(by_seat.values(), key=lambda x: (x.get('phase') != 'active', -x['_score'], x.get('seat', '')))[:7]"),
    ("cockpit_hud.py", "sorted(pair_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:8]"),
    ("cockpit_hud.py", "text[1:end_quote]"), ("cockpit_hud.py", "text[end_quote + 1:]"), ("cockpit_hud.py", "val[1:end]"),
    ("cockpit_hud.py", "val[end + 1:]"), ("cold_boot.py", "(active_leases or [])[:6]"),
    ("cold_boot.py", "(ls.get('scopes') or [])[:3]"), ("cold_boot.py", "active_projs[:12]"),
    ("cold_boot.py", "delta['active_seats'][:4]"), ("cold_boot.py", "delta['blocked_seats'][:3]"),
    ("cold_boot.py", "delta['freezes'][:4]"), ("cold_boot.py", "hashlib.sha256(raw).hexdigest()[:12]"),
    ("cold_boot.py", "proj_dirs[:max_entries]"), ("cold_boot.py", "sub_cats[:8]"),
    ("cold_boot.py", "ws_dirs[:max_entries]"),
    ("cold_boot.py", "parts[:i + 1]"),  # path-part tuple, used to walk ancestor directories
    ("cross_invoke.py", "_bus_safe(f'Started: {subject}', vis)[:200]"),  # redacted first, then clipped
    ("cross_invoke.py", "p_dirs[:10]"), ("cross_invoke.py", "uuid.uuid4().hex[:8]"),
    ("hzm_paths.py", "hashlib.sha256(repo_id.encode('utf-8')).hexdigest()[:12]"),
    ("hzm_paths.py", "hashlib.sha256(str(candidate).encode('utf-8')).hexdigest()[:12]"),
    ("hzm_paths.py", "name[:48]"),
    ("hzm_paths.py", "out[pos:]"), ("hzm_paths.py", "out[pos:start]"),
    ("hzm_paths.py", "codes[i:i + n]"),  # byte-code list being decoded, never output
    ("hzm_paths.py", "parts[0][:-1]"), ("hzm_paths.py", "parts[1:]"), ("hzm_paths.py", "red[-limit:]"),
    ("hzm_paths.py", "red[:limit]"), ("hzm_paths.py", "spans[pos:]"), ("hzm_paths.py", "spans[pos:m.start()]"),
    ("hzm_paths.py", "text[pos:]"), ("hzm_paths.py", "text[pos:m.start()]"),
    ("project_guide.py", "str(resolved)[4:]"), ("project_guide.py", "url[:-4]"),
    ("run_status.py", "_run_dirs(root)[:limit]"),
    ("run_status.py", "hashlib.sha256(name.encode('utf-8', 'replace')).hexdigest()[:12]"),
    ("run_status.py", "hist[:64]"), ("run_status.py", "list_active_runs(root)[:limit]"),
    ("seat_bus.py", "ch.split('--')[1:]"), ("seat_bus.py", "g_res['messages'][-5:]"),
    ("seat_bus.py", "g_res['messages'][:-5]"), ("seat_bus.py", "matched[-limit:]"),
    ("seat_bus.py", "res['messages'][-cap:]"), ("seat_bus.py", "res['messages'][:-cap]"),
    ("seat_bus.py", "uuid.uuid4().hex[:8]"), ("seat_flag.py", "(core.get('unread_messages') or [])[:2]"),
    ("seat_flag.py", "eligible[:limit]"), ("seat_flag.py", "hashlib.sha256(delta_path.read_bytes()).hexdigest()[:12]"),
    ("seat_flag.py", "lines[:limit]"), ("seat_flag.py", "my_items[:limit]"), ("seat_flag.py", "raw_results[:top_k]"),
    ("seat_flag.py", "s[3:]"),
    ("seat_flag.py", "note[:77]"),  # clipped after redact_secrets on the line above
}


def test_every_slice_in_the_tools_is_reviewed() -> None:
    """A new bare slice fails this test: shorten untrusted text with redact_clip, or add a reviewed
    slice (a list, a hash, a parser offset or code-owned text) to the allowlist."""
    found = set()
    here = Path(cross_invoke.__file__).parent
    for name in ("cross_invoke.py", "seat_flag.py", "seat_bus.py", "cockpit_hud.py", "cold_boot.py",
                 "run_status.py", "hzm_paths.py", "alloc_watch.py", "project_guide.py"):
        tree = ast.parse((here / name).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Slice) and node.slice.step is None
                    and (node.slice.lower or node.slice.upper)):
                found.add((name, ast.unparse(node)))
            if isinstance(node, ast.Call) and ast.unparse(node.func).endswith("shorten"):
                found.add((name, "textwrap.shorten"))
    assert not (found - _SLICE_ALLOWLIST), sorted(found - _SLICE_ALLOWLIST)


def test_driver_launch_oserror_is_a_fixed_template(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public"}])
    _adapter(ws, tmp_path, "rep", "print('ok')\n")

    def _boom(*a, **k):
        raise OSError(f"cannot start {SPACE_HOME}\\bin {GHP}")

    monkeypatch.setattr(cross_invoke, "_start_contained", _boom)
    for extra in (["--json"], []):
        cross_invoke.main(["call", "--root", str(ws), "--repo", "pub", "--from", "claude", "--to", "rep",
                           "--prompt", "p", "--authorized-by", "Colin", *extra])
        cap = capsys.readouterr()
        assert not _recoverable(cap.out + cap.err) and GHP not in cap.out + cap.err
    for f in ws.rglob("msg_*.json"):
        text = f.read_text(encoding="utf-8")
        assert GHP not in text and "cannot start" not in text


def test_boot_context_error_text_is_not_echoed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public"}])

    def _boom(*a, **k):
        raise ValueError(f"bad {GHP}")

    monkeypatch.setattr(cold_boot, "build_cold_boot_packet", _boom)
    cross_invoke._build_cold_boot_context_lines(ws, repo_id="pub", cwd=ws / "pub", prompt="p", session_id=None,
                                                vis="public", projects=hzm_paths.load_projects_index(ws))
    assert GHP not in capsys.readouterr().err


# --- 4. owned_files ----------------------------------------------------------------------------

def test_explicit_empty_owned_files_is_refused_through_the_api(tmp_path: Path) -> None:
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public"}])
    with pytest.raises(ValueError):
        cross_invoke.invoke_seat(ws, from_seat="claude", to_seat="mira", repo_arg="pub", prompt="p",
                                 mode="workspace-write", owned_files=[], dry_run=True)


# --- 5. any exception from launch to receipt settles the run ----------------------------------

def test_lone_surrogate_in_result_still_settles_with_a_receipt(tmp_path: Path) -> None:
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public"}])
    _adapter(ws, tmp_path, "sur", "print('{\"result\": \"a\\\\ud800b\"}')\n")
    res = cross_invoke.invoke_seat(ws, from_seat="claude", to_seat="sur", repo_arg="pub", prompt="p",
                                   authorized_by="Colin")
    assert _status(res)["state"] in run_status.TERMINAL_STATES
    assert Path(res["receipt_path"]).is_file()


def test_antigravity_string_state_settles_with_a_receipt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public"}])
    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", "127.0.0.1:1")
    monkeypatch.setenv("ANTIGRAVITY_CSRF_TOKEN", "x")
    monkeypatch.setattr(cross_invoke, "_http_open",
                        lambda req, *a, **k: _FakeResp({"conversation": {"id": "c1", "state": "RUNNING"}}))
    cross_invoke.register_adapter(ws, cross_invoke.AdapterSpec(seat="agy", driver="agy_service", hosting="local"))
    res = cross_invoke.invoke_seat(ws, from_seat="claude", to_seat="agy", repo_arg="pub", prompt="p",
                                   authorized_by="Colin")
    assert _status(res)["state"] in run_status.TERMINAL_STATES
    assert Path(res["receipt_path"]).is_file()


@pytest.mark.parametrize("stage", ["started_note", "heartbeat", "launch", "parse", "settle", "receipt_build"])
def test_exception_at_each_stage_still_settles(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str) -> None:
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public"}])
    _adapter(ws, tmp_path, "okseat", "print('ok')\n", family="openai")
    fired: list[str] = []

    def _boom(*a, **k):
        fired.append(stage)
        raise RuntimeError("injected")

    target = {
        "started_note": (cross_invoke, "_post_started_note"),
        "heartbeat": (run_status.RunTracker, "start_heartbeat"),
        "launch": (cross_invoke, "_start_contained"),
        "parse": (cross_invoke, "parse_driver_output"),
        "settle": (cross_invoke.alloc_watch, "settle_run"),
        "receipt_build": (cross_invoke, "_finalize_receipt"),
    }[stage]
    monkeypatch.setattr(*target, _boom)
    try:
        cross_invoke.invoke_seat(ws, from_seat="claude", to_seat="okseat", repo_arg="pub", prompt="p",
                                 authorized_by="Colin")
    except RuntimeError:
        assert stage in ("started_note", "heartbeat")  # re-raised only after the run settled
    assert fired, "the injection never fired"
    receipts = list(ws.rglob("receipt.json"))
    assert len(receipts) == 1
    st = json.loads((receipts[0].parent / "status.json").read_text(encoding="utf-8"))
    assert st["state"] in run_status.TERMINAL_STATES, (stage, st)


# --- 6. robustness -------------------------------------------------------------------------------

def test_ten_thousand_backslashes_match_quickly() -> None:
    text = "\\" * 10000
    hzm_paths.has_forbidden_text("warm up")  # compile the patterns outside the timed calls
    for call in (lambda: hzm_paths.has_forbidden_text(text),
                 lambda: hzm_paths.has_forbidden_text(text + "Users\\x"),
                 lambda: hzm_paths.redact_secrets("C:" + text + "Users" + text + "bob")):
        t0 = time.perf_counter()
        call()
        assert (time.perf_counter() - t0) < 0.05  # each call, as the docs say


def test_hud_survives_a_structurally_invalid_registry(tmp_path: Path) -> None:
    (tmp_path / "audit_lane").mkdir()
    (tmp_path / "projects.json").write_text(json.dumps({"projects": "not-a-list"}), encoding="utf-8")
    snap = cockpit_hud._OnceSnapshot(tmp_path)
    assert snap.get() == {}
