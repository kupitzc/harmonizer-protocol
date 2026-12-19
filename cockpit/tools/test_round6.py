"""Round-6 regression tests: one per reproduction, through the real CLI entry point where one was used.

Tokens and home paths are built at runtime so no scanner sees a literal secret in this file.
"""
from __future__ import annotations

import builtins
import io
import json
import os
from pathlib import Path

import cockpit_hud
import cross_invoke
import hzm_paths
import project_guide
import pytest
import run_status
import seat_bus
import seat_flag

GHP = "gh" + "p_" + "Q1w2E3r4T5y6U7i8O9p0" + "Zz"
SKP = "s" + "k-" + "proj-" + "Ab_cd-EF12gh34IJ56kl78MN90op"
HOME_U = "C:" + "\\Users\\" + "u1234abc"
HOME_X = "C:" + "\\Users\\" + "x64bob"
HOME = "C:" + "\\Users\\" + "bobsecret"


def _ws(tmp_path: Path, projects: list[dict], raw: str | None = None) -> Path:
    for row in projects:
        (tmp_path / row["path"]).mkdir(parents=True, exist_ok=True)
    (tmp_path / "audit_lane").mkdir(exist_ok=True)
    text = raw if raw is not None else json.dumps({"projects": projects})
    (tmp_path / "projects.json").write_text(text, encoding="utf-8")
    return tmp_path


def _no_runtime_records_inside(path: Path) -> None:
    hzm = path / ".hzm"
    assert not hzm.exists() or not any(hzm.rglob("*")), list(hzm.rglob("*"))


# --- A. public checkout never stores runtime records ------------------------------------------

@pytest.mark.parametrize("alias", [
    {"id": "priv-alias", "visibility": "private"},
    {"id": "Bad Id!", "visibility": "commercial"},  # malformed ID: dropped, but its claim is kept
])
def test_public_checkout_gets_no_runtime_records(tmp_path: Path, alias: dict) -> None:
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public"}, {**alias, "path": "pub"}])
    idx = hzm_paths.load_projects_index(ws)
    assert idx.is_public_checkout(ws / "pub")
    repo_id, repo_path, vis = hzm_paths.resolve_repo_in(ws, "pub", idx)
    assert vis not in ("public", "private", "commercial")
    _, placement = hzm_paths.hzm_state_dir(ws, repo_id, repo_path, vis)
    assert placement != "in_repo"
    seat_bus.send_message(ws, repo_arg="pub", from_seat="claude", to_seats=["mira"], subject="s", body="b")
    assert seat_flag.main(["--root", str(ws), "plant", "--seat", "claude", "--repo", "pub",
                           "--knows", "checkpoint", "--json"]) == 0
    _no_runtime_records_inside(ws / "pub")


def test_explicit_null_visibility_is_local_only_and_cloud_dry_run_is_refused(tmp_path: Path, capsys) -> None:
    raw = json.dumps({"projects": [{"id": "nullvis", "path": "nv", "visibility": None}]})
    ws = _ws(tmp_path, [{"id": "nullvis", "path": "nv"}], raw=raw)
    assert hzm_paths.load_projects_index(ws).effective_visibility(ws / "nv") == "local_only"
    cross_invoke.register_adapter(ws, cross_invoke.AdapterSpec(
        seat="cloudy", driver="command", hosting="cloud", model_family="openai", cmd_template=["x"]))
    code = cross_invoke.main(["call", "--root", str(ws), "--repo", "nullvis", "--from", "claude",
                              "--to", "cloudy", "--prompt", "ping", "--authorized-by", "Colin",
                              "--dry-run", "--json"])
    out = json.loads(capsys.readouterr().out)
    assert code != 0 and out["status"] == "FAIL"


# --- B. CLI errors never echo values ----------------------------------------------------------

def test_cli_unregistered_token_repo_is_not_echoed(tmp_path: Path, capsys) -> None:
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public"}])
    bad = f"team_{GHP}".lower()
    code = cross_invoke.main(["call", "--root", str(ws), "--repo", bad, "--from", "claude", "--to", "mira",
                              "--prompt", "p", "--authorized-by", "Colin", "--dry-run", "--json"])
    cap = capsys.readouterr()
    assert code != 0
    assert bad not in cap.out + cap.err and GHP.lower() not in (cap.out + cap.err).lower()


def test_argparse_never_echoes_an_invalid_driver_value(capsys) -> None:
    bad = f"drv{GHP}"
    with pytest.raises(SystemExit):
        cross_invoke.main(["register", "--seat", "x", "--driver", bad])
    err = capsys.readouterr().err
    assert "invalid value" in err and bad not in err and GHP not in err


def test_argparse_never_echoes_unrecognized_arguments(capsys) -> None:
    with pytest.raises(SystemExit):
        cross_invoke.main(["runs", f"--x{GHP}"])
    assert GHP not in capsys.readouterr().err


def test_seat_flag_invalid_parent_run_does_not_echo_home_path(tmp_path: Path, capsys) -> None:
    ws = _ws(tmp_path, [{"id": "priv", "path": "priv", "visibility": "private"}])
    code = seat_flag.main(["--root", str(ws), "plant", "--seat", "claude", "--repo", "priv",
                           "--knows", "k", "--parent-run", HOME + "\\run", "--json"])
    cap = capsys.readouterr()
    assert code != 0 and "bobsecret" not in cap.out + cap.err


def test_forbidden_model_in_adapter_registry_is_dropped(tmp_path: Path, capsys) -> None:
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public"}])
    reg = cross_invoke.adapters_registry_path(ws)
    reg.parent.mkdir(parents=True, exist_ok=True)
    reg.write_text(json.dumps({"schema_version": cross_invoke.REGISTRY_SCHEMA, "adapters": {
        "leaky": {"driver": "openai_compat_api", "hosting": "cloud", "model": f"m-{GHP}",
                  "base_url": "https://example.invalid/v1"},
        "fine": {"driver": "command", "hosting": "local", "cmd_template": ["x"]}}}), encoding="utf-8")
    loaded = cross_invoke.load_custom_adapters(ws)
    assert "leaky" not in loaded and "fine" in loaded
    assert GHP not in capsys.readouterr().err


def test_http_request_body_passes_the_final_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[bytes] = []
    monkeypatch.setattr(cross_invoke.urllib.request.OpenerDirector, "open",
                        lambda self, req, *a, **k: sent.append(req.data))
    spec = cross_invoke.AdapterSpec(seat="api", driver="openai_compat_api", hosting="cloud",
                                    model=f"m-{GHP}", base_url="https://example.invalid/v1")
    with pytest.raises(ValueError):
        cross_invoke._dispatch_openai_compat_api("hello", spec, 5)
    assert not sent


@pytest.mark.parametrize("bad", ["../escape.txt", "a/../../b", "  /etc/passwd  ", "  C:\\x\\y", "\\\\host\\share\\f",
                                 "C:rel", "a\\..\\..\\b", "~/x"])
def test_owned_files_traversal_and_padded_absolute_are_refused(tmp_path: Path, bad: str) -> None:
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public"}])
    with pytest.raises(ValueError):
        cross_invoke._normalize_owned_files([bad], ws / "pub")


def test_owned_files_are_normalized() -> None:
    assert cross_invoke._normalize_owned_files(["  ./a/b.py ", "c\\d.py"], Path.cwd()) == ["a/b.py", "c/d.py"]


# --- C. HUD: one choke point ------------------------------------------------------------------

def test_hud_payload_choke_point_redacts_every_leaf_before_clipping() -> None:
    payload = {"comms": [{"subject": f"see {HOME}\\notes"}], "manual": [{"title": f"key {GHP}"}],
               "seats": [{"task": f"{GHP[:20]}"}], HOME: "key"}
    out = json.dumps(cockpit_hud.sanitize_payload(payload))
    assert "bobsecret" not in out and GHP not in out


def test_hud_has_exactly_one_response_writer() -> None:
    src = Path(cockpit_hud.__file__).read_text(encoding="utf-8")
    assert src.count("self.wfile.write(") == 1
    assert src.count("self._write_body(") == 3  # JSON, text and the static page shell


def test_hud_clip_never_keeps_a_token_prefix() -> None:
    task = GHP + " more words"
    assert GHP[:20] not in hzm_paths.redact_clip(task, 20, keep="head")


def test_hud_has_no_fallback_scan_of_unregistered_seat_dirs(tmp_path: Path) -> None:
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public"},
                        {"id": "loc", "path": "loc", "visibility": "local_only"}])
    for name in ("loc", "ghost"):
        d = ws / "audit_lane" / "seat_flags" / name / "seats"
        d.mkdir(parents=True)
        (d / "claude.json").write_text(json.dumps({"seat": "claude", "task": f"secret {name}"}), encoding="utf-8")
    rows = cockpit_hud._scan_seat_flags(ws)
    assert not any("secret" in json.dumps(r) for r in rows)


# --- D. matching covers every folding stage ---------------------------------------------------

@pytest.mark.parametrize("text", [HOME_U + "\\x", HOME_X + "\\y", "glued" + SKP, f"word{SKP}tail"])
def test_every_folding_stage_is_matched(text: str) -> None:
    assert hzm_paths.has_forbidden_text(text)
    red = hzm_paths.redact_secrets(text)
    assert not hzm_paths.has_forbidden_text(red)
    assert "u1234abc" not in red and "x64bob" not in red and SKP not in red


# --- E. unreadable status file ----------------------------------------------------------------

def test_unreadable_status_file_refuses_writes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    status = run_dir / "status.json"
    assert run_status.write_status(status, {"state": "done"})
    real = Path.read_text

    def _deny(self, *a, **k):
        if self == status:
            raise PermissionError("denied")
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", _deny)
    assert run_status.write_status(status, {"state": "working"}) is False
    monkeypatch.setattr(Path, "read_text", real)
    assert json.loads(status.read_text(encoding="utf-8"))["state"] == "done"


def test_corrupt_status_file_refuses_writes(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    status = run_dir / "status.json"
    status.write_text("{not json", encoding="utf-8")
    assert run_status.write_status(status, {"state": "working"}) is False
    assert status.read_text(encoding="utf-8") == "{not json"


# --- F. settlement never strands a run --------------------------------------------------------

def test_huge_cost_still_settles_terminal_with_a_receipt(tmp_path: Path) -> None:
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public"}])
    script = tmp_path / "cost.py"
    script.write_text("import json; print(json.dumps({'result': 'ok', 'total_cost_usd': 10**350}))\n",
                      encoding="utf-8")
    cross_invoke.register_adapter(ws, cross_invoke.AdapterSpec(
        seat="coster", driver="command", hosting="local", model_family="openai",
        cmd_template=["{python}", str(script)]))
    res = cross_invoke.invoke_seat(ws, from_seat="claude", to_seat="coster", repo_arg="pub",
                                   prompt="p", authorized_by="Colin")
    st = json.loads((Path(res["receipt_path"]).parent / "status.json").read_text(encoding="utf-8"))
    assert st["state"] in run_status.TERMINAL_STATES
    assert (Path(res["receipt_path"]).parent / "receipt.json").is_file()


def test_settlement_exception_writes_failed_driver_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public"}])
    script = tmp_path / "ok.py"
    script.write_text("print('ok')\n", encoding="utf-8")
    cross_invoke.register_adapter(ws, cross_invoke.AdapterSpec(
        seat="okseat", driver="command", hosting="local", model_family="openai",
        cmd_template=["{python}", str(script)]))

    def _boom(*a, **k):
        raise RuntimeError("settle exploded")

    monkeypatch.setattr(cross_invoke.alloc_watch, "settle_run", _boom)
    res = cross_invoke.invoke_seat(ws, from_seat="claude", to_seat="okseat", repo_arg="pub",
                                   prompt="p", authorized_by="Colin")
    st = json.loads((Path(res["receipt_path"]).parent / "status.json").read_text(encoding="utf-8"))
    assert res["status"] == "FAILED" and st["state"] == "failed" and st.get("error_kind") == "driver_error"
    assert (Path(res["receipt_path"]).parent / "receipt.json").is_file()


# --- G. single registry read ------------------------------------------------------------------

def _count_registry_reads(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    reads = [0]
    depth = [0]
    real_open = builtins.open
    real_io_open = io.open

    def _wrap(real):
        def inner(file, *a, **k):
            if depth[0] == 0 and os.fspath(file).endswith("projects.json") if isinstance(file, (str, Path)) else False:
                reads[0] += 1
            depth[0] += 1
            try:
                return real(file, *a, **k)
            finally:
                depth[0] -= 1
        return inner

    monkeypatch.setattr(builtins, "open", _wrap(real_open))
    monkeypatch.setattr(io, "open", _wrap(real_io_open))
    return reads


@pytest.mark.parametrize("mode", ["auto", "inline", "ref"])
def test_bound_guide_call_reads_the_registry_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                  mode: str) -> None:
    import subprocess

    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public"}])
    mirror = ws / "guides"
    subprocess.run(["git", "init", "-q", str(mirror)], check=True)
    (ws / "pub" / "README.md").write_text("desc", encoding="utf-8")
    (ws / "pub" / "USAGE.md").write_text("use", encoding="utf-8")
    project_guide.sync(ws, "pub", "README.md", "USAGE.md", mirror)
    script = tmp_path / "r.py"
    script.write_text("import sys; sys.stdin.read(); print('ok')\n", encoding="utf-8")
    cross_invoke.register_adapter(ws, cross_invoke.AdapterSpec(
        seat="reader", driver="command", hosting="local", cmd_template=["{python}", str(script)]))
    reads = _count_registry_reads(monkeypatch)
    kwargs = {"context_mode": mode} if "context_mode" in cross_invoke.invoke_seat.__code__.co_varnames else {}
    cross_invoke.invoke_seat(ws, from_seat="claude", to_seat="reader", repo_arg="pub", prompt="p",
                             authorized_by="Colin", **kwargs)
    assert reads[0] == 1


def test_manual_mailbox_export_reads_the_registry_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public"}])
    cross_invoke.register_adapter(ws, cross_invoke.AdapterSpec(seat="manual", driver="mailbox_bridge",
                                                               hosting="manual"))
    reads = _count_registry_reads(monkeypatch)
    cross_invoke.invoke_seat(ws, from_seat="claude", to_seat="manual", repo_arg="pub", prompt="p",
                             authorized_by="Colin")
    assert reads[0] == 1
