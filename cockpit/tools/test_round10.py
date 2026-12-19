"""Round-10 regression tests: one per reproduction, through the real entry point where one was used."""
from __future__ import annotations

import ast
import json
import sys
import threading
import time
from pathlib import Path

import cold_boot
import cross_invoke
import hzm_paths
import pytest
import run_status
from test_round8 import _adapter, _capture_cloud, _ws
from test_round9 import _DRIVER, _alive

# --- 1. disclosure: the most restrictive row on the whole chain decides --------------------------


def _agents(ws: Path, *dirs: str) -> None:
    for d in dirs:
        (ws / d).mkdir(parents=True, exist_ok=True)
        (ws / d / "AGENTS.md").write_text("# Rules\n\nFollow them.\n", encoding="utf-8")


@pytest.mark.parametrize("inner_id", ["inner", "Bad Inner!"])
def test_public_row_below_a_restricted_row_never_reopens_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                            inner_id: str) -> None:
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public"},
                        {"id": "mid", "path": "pub/restricted", "visibility": "zone_only"},
                        {"id": inner_id, "path": "pub/restricted/inner", "visibility": "public"}])
    _agents(ws, "pub/restricted/inner")  # the only AGENTS.md below the root
    sent = _capture_cloud(monkeypatch, ws)
    res = cross_invoke.invoke_seat(ws, from_seat="claude", to_seat="cloudy", repo_arg="pub", prompt="p",
                                   authorized_by="Colin", cwd_override=ws / "pub" / "restricted" / "inner")
    assert res["status"] == "COMPLETED" and sent
    for body in sent:
        assert b"inner" not in body and b"restricted" not in body
    for repo in ("pub", "pub/restricted/inner"):
        pkt = cold_boot.build_cold_boot_packet(ws, repo_arg=repo, cwd=ws / "pub" / "restricted" / "inner",
                                               include_pickup=False, rel_paths=True, for_envelope=True)
        text = json.dumps(pkt)
        assert "restricted" not in text  # every path to inner runs through pub/restricted
        assert pkt["agents_chain"] == [] or all("inner" not in str(c.get("dir_rel")) for c in pkt["agents_chain"])


@pytest.mark.parametrize("vis", ["zone_only", "local_only"])
@pytest.mark.parametrize("rel", [True, False])
def test_hidden_inferred_project_is_never_named(tmp_path: Path, vis: str, rel: bool, capsys) -> None:
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public"},
                        {"id": "kidproj", "path": "pub/kiddir", "visibility": vis}])
    _agents(ws, "pub/kiddir")
    pkt = cold_boot.build_cold_boot_packet(ws, cwd=ws / "pub" / "kiddir", include_pickup=False, rel_paths=rel)
    text = json.dumps(pkt)
    assert "kidproj" not in text and "kiddir" not in text
    assert "<ID>" in pkt["commands"]["boot"]
    assert pkt["project"]["has_project_agents_md"] is False and pkt["agents_chain"] == []
    for flags in (["--json"], [], ["--full"]):
        cold_boot.main(["--root", str(ws), "--path", str(ws / "pub" / "kiddir"), "--no-pickup",
                        *(["--rel-paths"] if rel else []), *flags])
        out = capsys.readouterr().out
        assert "kidproj" not in out and "kiddir" not in out


def test_flags_come_from_the_filtered_chain(tmp_path: Path) -> None:
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public"},
                        {"id": "kid", "path": "pub/kid", "visibility": "zone_only"}])
    _agents(ws, "pub/kid")
    pkt = cold_boot.build_cold_boot_packet(ws, repo_arg="pub", cwd=ws / "pub" / "kid", include_pickup=False,
                                           rel_paths=True, for_envelope=True)
    assert pkt["agents_chain"] == [] and pkt["project"]["has_project_agents_md"] is False


# --- 2. thread-start failures: independent cleanup, original exception kept ---------------------

@pytest.mark.parametrize("which", ["heartbeat", "writer"])
@pytest.mark.parametrize("exc", [RuntimeError, KeyboardInterrupt])
def test_thread_start_failure_keeps_the_original_and_cleans_up(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                               which: str, exc: type[BaseException]) -> None:
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public"}])
    kid_file = tmp_path / "kid.pid"
    script = tmp_path / "driver.py"
    script.write_text(_DRIVER, encoding="utf-8")
    cross_invoke.register_adapter(ws, cross_invoke.AdapterSpec(
        seat="sleeper", driver="command", hosting="local", model_family="unknown",
        cmd_template=[sys.executable, str(script), str(kid_file)]))
    procs: list = []
    real_start_contained = cross_invoke._start_contained

    def _start(*a, **k):
        proc, group = real_start_contained(*a, **k)
        procs.append(proc)
        return proc, group

    real_thread_start = threading.Thread.start

    def _thread_start(self):
        hit = (self.name == "hzm-call-heartbeat") if which == "heartbeat" else (
            getattr(self, "_target", None) is cross_invoke._feed_stdin)
        if hit:
            deadline = time.monotonic() + 15
            while not kid_file.is_file() and time.monotonic() < deadline:
                time.sleep(0.1)
            raise exc("injected")
        return real_thread_start(self)

    monkeypatch.setattr(cross_invoke, "_start_contained", _start)
    monkeypatch.setattr(threading.Thread, "start", _thread_start)
    with pytest.raises(exc, match="injected"):
        cross_invoke.invoke_seat(ws, from_seat="claude", to_seat="sleeper", repo_arg="pub", prompt="p",
                                 authorized_by="Colin", timeout_sec=60)
    monkeypatch.setattr(threading.Thread, "start", real_thread_start)
    assert procs and not _alive(procs[0].pid)
    if kid_file.is_file():
        assert not _alive(int(kid_file.read_text()))
    if procs[0].stdin is not None:
        assert procs[0].stdin.closed
    receipts = list(ws.rglob("receipt.json"))
    assert len(receipts) == 1
    receipt = json.loads(receipts[0].read_text(encoding="utf-8"))
    assert receipt["cleanup"] and receipt["cleanup"]["ok"] is True  # kill/verify evidence kept
    assert not receipt.get("cleanup_errors")
    status = json.loads((receipts[0].parent / "status.json").read_text(encoding="utf-8"))
    assert status["state"] == "failed"
    assert status["error_kind"] == ("interrupted" if exc is KeyboardInterrupt else "driver_error")


def test_stop_heartbeat_never_joins_an_unstarted_thread(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tracker = run_status.RunTracker(tmp_path, {"run_id": "r1"})

    def _fail(self):
        raise RuntimeError("no threads")

    monkeypatch.setattr(threading.Thread, "start", _fail)
    with pytest.raises(RuntimeError):
        tracker.start_heartbeat([])
    tracker.stop_heartbeat()  # must not raise "cannot join thread before it is started"


def test_cleanup_steps_are_independent() -> None:
    ran: list[str] = []

    def _bad():
        ran.append("bad")
        raise KeyboardInterrupt

    errors = cross_invoke._run_cleanup_steps([("a", _bad), ("b", lambda: ran.append("b"))])
    assert ran == ["bad", "b"] and errors == ["a: KeyboardInterrupt"]


# --- 3. one gate for every async transition ------------------------------------------------------

@pytest.mark.parametrize("payload", [{"async": True}, {"async": True, "conversation_id": 5},
                                     {"async": True, "conversation_id": "bad id"}, {"async": True, "handle": ""}])
def test_handleless_async_is_failed_for_cli_adapters(tmp_path: Path, payload: dict) -> None:
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public"}])
    _adapter(ws, tmp_path, "asy", f"import json; print(json.dumps({payload!r}))\n")
    res = cross_invoke.invoke_seat(ws, from_seat="claude", to_seat="asy", repo_arg="pub", prompt="p",
                                   authorized_by="Colin")
    assert res["status"] == "FAILED"
    status = json.loads((Path(res["receipt_path"]).parent / "status.json").read_text(encoding="utf-8"))
    assert status["error_kind"] == "driver_error"
    _reply, handle, _meta = cross_invoke.parse_driver_output("agy_cli", json.dumps(payload), tmp_path / "none.txt")
    with pytest.raises(hzm_paths.OperationRefusedError):
        cross_invoke._dispatched_async_status(handle)


def test_async_with_a_valid_handle_dispatches(tmp_path: Path) -> None:
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public"}])
    _adapter(ws, tmp_path, "asy", "import json; print(json.dumps({'async': True, 'conversation_id': 'conv-7'}))\n")
    res = cross_invoke.invoke_seat(ws, from_seat="claude", to_seat="asy", repo_arg="pub", prompt="p",
                                   authorized_by="Colin")
    assert res["status"] == "DISPATCHED_ASYNC"


def test_dispatched_async_is_produced_in_one_place_only() -> None:
    tree = ast.parse(Path(cross_invoke.__file__).read_text(encoding="utf-8"))
    compared: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Compare):
            for sub in ast.walk(node):
                compared.add(id(sub))
    gate = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "_dispatched_async_status")
    in_gate = {id(sub) for sub in ast.walk(gate)}
    producers = [n for n in ast.walk(tree) if isinstance(n, ast.Constant) and n.value == "DISPATCHED_ASYNC"
                 and id(n) not in compared]
    assert len(producers) == 1 and id(producers[0]) in in_gate


# --- 4. byte runs map each decoded character to its own codes ------------------------------------

def test_byte_run_spans_are_per_character(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("USERNAME", "José")
    monkeypatch.setenv("USER", "José")
    monkeypatch.setenv("USERPROFILE", "D:\\Profiles\\José")
    monkeypatch.setenv("HOME", "D:\\Profiles\\José")
    assert hzm_paths.redact_secrets("/mnt/Jos%C3%A9%2Fnotes") == "/mnt<REDACTED:operator_home_path>%2Fnotes"
    assert hzm_paths.redact_secrets("%41%2F%4A%6F%73%C3%A9%2F%42") == "%41<REDACTED:operator_home_path>%2F%42"
    chars = hzm_paths._byte_run_chars("%C3%A9%2F%E9")
    assert chars == [("é", 0, 6), ("/", 6, 9), ("é", 9, 12)]
