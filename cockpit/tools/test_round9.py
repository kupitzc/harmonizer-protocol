"""Round-9 regression tests: one per reproduction, through the real entry point where one was used."""
from __future__ import annotations

import http.server
import json
import os
import sys
import threading
import time
import urllib.request
from pathlib import Path

import cockpit_hud
import cold_boot
import cross_invoke
import hzm_paths
import pytest
import run_status
import seat_flag
from test_round8 import _adapter, _capture_cloud, _FakeResp, _ws

GHP = "gh" + "p_" + "Q1w2E3r4T5y6U7i8O9p0" + "Zz"

# --- 1. UTF-8 percent-encoded operator names ---------------------------------------------------

OPERATORS = ["Zoë Smith", "José", "山田太郎", "Ann Marie"]


def _pct(text: str) -> str:
    return "".join(c if c.isascii() and c.isalnum() else "".join(f"%{b:02X}" for b in c.encode("utf-8"))
                   for c in text)


def _forms(name: str) -> list[str]:
    home = "D:\\Profiles\\" + name
    return [
        home + "\\notes",
        "D%3A%5CProfiles%5C" + _pct(name),
        ("D%3A%5CProfiles%5C" + _pct(name)).lower(),
        "/mnt/" + _pct(name) + "/x",
        "/mnt/" + name + "/x",
        json.dumps(home),
        json.dumps(home, ensure_ascii=True),
        "/mnt/" + "".join(f"\\x{b:02x}" for b in name.encode("utf-8")) + "/x",
    ]


@pytest.fixture(params=OPERATORS)
def operator(request, monkeypatch: pytest.MonkeyPatch) -> str:
    name = request.param
    monkeypatch.setenv("USERNAME", name)
    monkeypatch.setenv("USER", name)
    monkeypatch.setenv("USERPROFILE", "D:\\Profiles\\" + name)
    monkeypatch.setenv("HOME", "D:\\Profiles\\" + name)
    return name


def _recoverable(text: str, name: str) -> bool:
    folded = hzm_paths.fold_separator_escapes(text)
    words = [w for w in name.split() if len(w) >= 3] or [name]
    return any(w in t for t in (text, folded, folded.lower()) for w in words + [name.lower()])


def test_unicode_operator_forms_are_masked(operator: str) -> None:
    for text in _forms(operator):
        red = hzm_paths.redact_secrets(text)
        assert hzm_paths.has_forbidden_text(text), text
        assert not _recoverable(red, operator), (text, red)
        assert not hzm_paths.has_forbidden_text(red)


def test_unicode_operator_cli_json_and_bus(tmp_path: Path, operator: str, capsys) -> None:
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public"}])
    for i, text in enumerate(_forms(operator)):
        _adapter(ws, tmp_path, f"rep{i}", f"print({text!r})\n")
        cross_invoke.main(["call", "--root", str(ws), "--repo", "pub", "--from", "claude", "--to", f"rep{i}",
                           "--prompt", "p", "--authorized-by", "Colin", "--json"])
        cap = capsys.readouterr()
        assert not _recoverable(cap.out + cap.err, operator), text
        json.loads(cap.out)
    for f in ws.rglob("msg_*.json"):
        assert not _recoverable(f.read_text(encoding="utf-8"), operator), f


def test_unicode_operator_seat_flags(tmp_path: Path, operator: str, capsys) -> None:
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public"}])
    for text in _forms(operator):
        code = seat_flag.main(["--root", str(ws), "plant", "--seat", "claude", "--repo", "pub", "--knows", text, "--json"])
        cap = capsys.readouterr()
        assert code != 0 and not _recoverable(cap.out + cap.err, operator)
    assert not any(_recoverable(f.read_text(encoding="utf-8"), operator) for f in ws.rglob("*.json"))


def test_unicode_operator_hud_endpoints(tmp_path: Path, operator: str, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public"}])
    blob = " | ".join(_forms(operator))
    monkeypatch.setattr(cockpit_hud, "collect_telemetry", lambda root, cache=None: {
        "utc": "t", "workspace_name": "ws", "frontier": [], "rows": [{"subject": blob}],
        "triad": {"dense_summary": blob}, "signal_graph": {"nodes": [{"label": blob}]}})
    monkeypatch.setattr(cockpit_hud.alloc_watch, "write_live_snapshot", lambda root: {"markdown": blob})
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), cockpit_hud.make_handler(ws, "tok", cockpit_hud._CacheBox()))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        for path in ("/api/state", "/api/graph", "/api/triad", "/api/triad?format=text", "/api/alloc.md"):
            with urllib.request.urlopen(base + path, timeout=5) as resp:
                assert not _recoverable(resp.read().decode("utf-8"), operator), path
    finally:
        server.shutdown()


def test_unicode_operator_never_reaches_a_cloud_request(tmp_path: Path, operator: str,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public"}])
    sent = _capture_cloud(monkeypatch, ws)
    for text in _forms(operator):
        with pytest.raises(ValueError):
            cross_invoke.invoke_seat(ws, from_seat="claude", to_seat="cloudy", repo_arg="pub",
                                     prompt=f"look at {text}", authorized_by="Colin")
    assert not any(_recoverable(b.decode("utf-8", "replace"), operator) for b in sent)


# --- 2. one packet-level disclosure filter -------------------------------------------------------

def _agents(ws: Path, *dirs: str) -> None:
    for d in dirs:
        (ws / d).mkdir(parents=True, exist_ok=True)
        (ws / d / "AGENTS.md").write_text("# Rules\n\nFollow them.\n", encoding="utf-8")


def test_hierarchy_stops_above_a_restricted_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public"},
                        {"id": "kid", "path": "pub/kidsecret", "visibility": "zone_only"}])
    _agents(ws, ".", "pub", "pub/kidsecret")
    sent = _capture_cloud(monkeypatch, ws)
    res = cross_invoke.invoke_seat(ws, from_seat="claude", to_seat="cloudy", repo_arg="pub", prompt="p",
                                   authorized_by="Colin", cwd_override=ws / "pub" / "kidsecret")
    assert res["status"] == "COMPLETED" and sent
    assert all(b"kidsecret" not in body for body in sent)
    pkt = cold_boot.build_cold_boot_packet(ws, repo_arg="pub", cwd=ws / "pub" / "kidsecret", include_pickup=False,
                                           rel_paths=True, for_envelope=True)
    assert [c["dir_rel"] for c in pkt["agents_chain"]] == [".", "pub"]


_MIXED = [{"id": "privp", "path": "privdir", "visibility": "private", "status": "active"},
          {"id": "zonep", "path": "zonedir", "visibility": "zone_only", "status": "active"},
          {"id": "pubp", "path": "pubdir", "visibility": "public", "status": "active"}]


@pytest.mark.parametrize("as_json", [True, False])
def test_unregistered_boot_lists_no_restricted_project(tmp_path: Path, as_json: bool, capsys) -> None:
    ws = _ws(tmp_path, _MIXED)
    (ws / "loose").mkdir()
    code = cold_boot.main(["--root", str(ws), "--path", str(ws / "loose"), "--rel-paths", "--no-pickup",
                           *(["--json"] if as_json else [])])
    out = capsys.readouterr().out
    assert code == 0
    for word in ("privp", "privdir", "zonep", "zonedir"):
        assert word not in out, word


def test_workspace_map_is_for_the_operator_only(tmp_path: Path) -> None:
    ws = _ws(tmp_path, _MIXED)
    operator_map = cold_boot.build_cold_boot_packet(ws, include_pickup=False, rel_paths=True)
    assert {p["id"] for p in operator_map["active_projects"]} >= {"privp", "zonep", "pubp"}
    envelope = cold_boot.build_cold_boot_packet(ws, repo_arg="_global", include_pickup=False, rel_paths=True,
                                                for_envelope=True)
    text = json.dumps(envelope)
    assert "privp" not in text and "zonep" not in text and "privdir" not in text


def test_unregistered_subdirectory_of_a_public_checkout(tmp_path: Path) -> None:
    """Inside a public checkout an unregistered folder inherits public (the index's rule), so its
    ordinary children are listed; a registered restricted child is not."""
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public"},
                        {"id": "hid", "path": "pub/sub/hidden", "visibility": "zone_only"}])
    (ws / "pub" / "sub" / "ordinary").mkdir(parents=True)
    pkt = cold_boot.build_cold_boot_packet(ws, repo_arg="pub", cwd=ws / "pub" / "sub", include_pickup=False,
                                           rel_paths=True, for_envelope=True)
    assert "hidden" not in json.dumps(pkt)
    unreg = cold_boot.build_cold_boot_packet(ws, repo_arg="pub/sub", cwd=ws / "pub" / "sub", include_pickup=False,
                                             rel_paths=True, for_envelope=True)
    assert "hidden" not in json.dumps(unreg)
    assert "ordinary/" in unreg["core_dirs"]["project"]


# --- 3. doc brief byte cut -----------------------------------------------------------------------

def test_token_across_the_doc_brief_byte_cut_exposes_nothing(tmp_path: Path, capsys) -> None:
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public"}])
    head = "# Rules\n"
    pad = ""
    while len((head + pad).encode("utf-8")) < 8192 - 24:
        pad += "<!-- padding line -->\n"
    body = head + pad + "x" * (8192 - 23 - len((head + pad).encode("utf-8"))) + GHP + " more\n"
    (ws / "pub" / "AGENTS.md").write_text(body, encoding="utf-8")
    pkt = cold_boot.build_cold_boot_packet(ws, repo_arg="pub", include_pickup=False)
    text = json.dumps(pkt)
    assert GHP[:10] not in text
    for flags in (["--json"], []):
        cold_boot.main(["--root", str(ws), "--repo", "pub", "--no-pickup", "--full", *flags])
        assert GHP[:10] not in capsys.readouterr().out


def test_doc_brief_slice_is_not_allowlisted() -> None:
    import test_round8
    assert ("cold_boot.py", "raw[:8192]") not in test_round8._SLICE_ALLOWLIST


# --- 4. a real contained driver is stopped before the run settles --------------------------------

def _alive(pid: int) -> bool:
    if os.name == "nt":
        import ctypes
        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = ctypes.c_ulong()
        ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        ctypes.windll.kernel32.CloseHandle(handle)
        return code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


_DRIVER = """
import os, subprocess, sys, time
kid = subprocess.Popen([sys.executable, "-c", "import time\\nwhile True: time.sleep(0.2)"])
open(sys.argv[1], "w").write(str(kid.pid))
while True:
    time.sleep(0.2)
"""


@pytest.mark.parametrize("stage,exc", [
    ("started_set", RuntimeError), ("started_note", RuntimeError), ("started_note", KeyboardInterrupt),
    ("heartbeat", RuntimeError), ("heartbeat", KeyboardInterrupt),
])
def test_setup_failure_stops_the_contained_driver(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                  stage: str, exc: type[BaseException]) -> None:
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public"}])
    kid_file = tmp_path / "kid.pid"
    script = tmp_path / "driver.py"
    script.write_text(_DRIVER, encoding="utf-8")
    cross_invoke.register_adapter(ws, cross_invoke.AdapterSpec(
        seat="sleeper", driver="command", hosting="local", model_family="unknown",
        cmd_template=[sys.executable, str(script), str(kid_file)]))
    pids: list[int] = []
    real_start = cross_invoke._start_contained

    def _start(*a, **k):
        proc, group = real_start(*a, **k)
        pids.append(proc.pid)
        return proc, group

    def _boom(*a, **k):
        deadline = time.monotonic() + 15
        while not kid_file.is_file() and time.monotonic() < deadline:
            time.sleep(0.1)  # let the driver start its own child first
        raise exc("injected")

    monkeypatch.setattr(cross_invoke, "_start_contained", _start)
    if stage == "started_set":
        real_set = run_status.RunTracker.set

        def _set(self, state=None, **fields):
            if state == "started" and "pid" in fields:
                _boom()
            return real_set(self, state, **fields)

        monkeypatch.setattr(run_status.RunTracker, "set", _set)
    elif stage == "started_note":
        monkeypatch.setattr(cross_invoke, "_post_started_note", _boom)
    else:
        monkeypatch.setattr(run_status.RunTracker, "start_heartbeat", _boom)
    with pytest.raises(exc):
        cross_invoke.invoke_seat(ws, from_seat="claude", to_seat="sleeper", repo_arg="pub", prompt="p",
                                 authorized_by="Colin", timeout_sec=60)
    assert pids and not _alive(pids[0])
    if kid_file.is_file():
        assert not _alive(int(kid_file.read_text()))
    receipts = list(ws.rglob("receipt.json"))
    assert len(receipts) == 1
    status = json.loads((receipts[0].parent / "status.json").read_text(encoding="utf-8"))
    assert status["state"] in run_status.TERMINAL_STATES


# --- 5. Antigravity needs a handle for an async dispatch -----------------------------------------

@pytest.mark.parametrize("payload", [{}, None, {"conversation": {"id": 5}}, {"error": {"message": "x"}},
                                     {"conversation": {"id": ""}}, {"conversation": "c1"}])
def test_antigravity_without_a_conversation_id_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, payload) -> None:
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public"}])
    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", "127.0.0.1:1")
    monkeypatch.setenv("ANTIGRAVITY_CSRF_TOKEN", "x")

    class _Resp(_FakeResp):
        def __init__(self) -> None:
            self._raw = json.dumps(payload).encode("utf-8")

    monkeypatch.setattr(cross_invoke, "_http_open", lambda req, *a, **k: _Resp())
    cross_invoke.register_adapter(ws, cross_invoke.AdapterSpec(seat="agy", driver="agy_service", hosting="local"))
    res = cross_invoke.invoke_seat(ws, from_seat="claude", to_seat="agy", repo_arg="pub", prompt="p",
                                   authorized_by="Colin")
    assert res["status"] == "FAILED"
    status = json.loads((Path(res["receipt_path"]).parent / "status.json").read_text(encoding="utf-8"))
    assert status["state"] == "failed" and status.get("error_kind") == "driver_error"


def test_antigravity_with_a_conversation_id_dispatches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public"}])
    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", "127.0.0.1:1")
    monkeypatch.setenv("ANTIGRAVITY_CSRF_TOKEN", "x")
    monkeypatch.setattr(cross_invoke, "_http_open",
                        lambda req, *a, **k: _FakeResp({"conversation": {"id": "conv-1", "state": {"runState": "RUNNING"}}}))
    cross_invoke.register_adapter(ws, cross_invoke.AdapterSpec(seat="agy", driver="agy_service", hosting="local"))
    res = cross_invoke.invoke_seat(ws, from_seat="claude", to_seat="agy", repo_arg="pub", prompt="p",
                                   authorized_by="Colin")
    assert res["status"] == "DISPATCHED_ASYNC"
