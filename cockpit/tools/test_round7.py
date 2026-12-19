"""Round-7 regression tests: one per reproduction, through the real entry point where one was used.

Tokens and home paths are built at runtime so no scanner sees a literal secret in this file.
"""
from __future__ import annotations

import ast
import http.server
import json
import subprocess
import sys
import threading
import urllib.request
from pathlib import Path

import cockpit_hud
import cold_boot
import cross_invoke
import hzm_paths
import pytest
import seat_bus
import seat_flag

GHP = "gh" + "p_" + "Q1w2E3r4T5y6U7i8O9p0" + "Zz"
NAMES = ("u1234abc", "x64bob", "bobsecret", "alice")
HOMES = ["C:" + "\\Users\\" + "u1234abc", "C:" + "\\Users\\" + "x64bob", "C:" + "\\Users\\" + "bobsecret",
         "/" + "home/" + "alice"]


def _forms(home: str) -> list[str]:
    raw = home + "\\notes.txt" if home.startswith("C:") else home + "/notes.txt"
    return [raw, json.dumps(raw), json.dumps(json.dumps(raw)), raw.replace("\\", "\\u005c").replace("/", "\\u002f"),
            raw.replace("\\", "%5C").replace("/", "%2F"), json.dumps({"p": raw.replace("\\", "\\u005c")})]


ALL_FORMS = [f for h in HOMES for f in _forms(h)]


def _leaks(text: str) -> bool:
    return any(n in text for n in NAMES)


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


# --- 1. home paths in every encoding, on the original text ------------------------------------

@pytest.mark.parametrize("text", ALL_FORMS)
def test_home_path_in_every_encoding_is_caught_and_masked(text: str) -> None:
    assert hzm_paths.has_forbidden_text(text)
    assert not _leaks(hzm_paths.redact_secrets(text))


def test_json_output_stays_valid_after_masking() -> None:
    doc = {"path": HOMES[0] + "\\notes.txt", "n": 1}
    masked = hzm_paths.redact_secrets(json.dumps(doc))
    assert json.loads(masked)["n"] == 1 and not _leaks(masked)


def test_each_folding_stage_does_one_kind_of_transformation() -> None:
    stages = hzm_paths.fold_stages("C:\\\\\\\\Users\\\\u0041")
    assert stages[1] == "C:\\Users\\u0041"  # backslashes collapsed, \u not yet decoded


def test_runtime_operator_home_is_caught_in_any_encoding(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("USERPROFILE", "D:\\Profiles\\zed42")
    monkeypatch.setenv("HOME", "D:\\Profiles\\zed42")
    monkeypatch.setenv("USERNAME", "zed42")
    for text in ("D:\\Profiles\\zed42\\x", "D:%5CProfiles%5Czed42", json.dumps("D:\\Profiles\\zed42"),
                 "/mnt/data/zed42/file"):
        assert hzm_paths.has_forbidden_text(text), text
        assert "zed42" not in hzm_paths.redact_secrets(text)
    assert not hzm_paths.has_forbidden_text("zed42abc is a word, see /zed42abc/")


_COMMON_NAMES = {"root", "user", "admin", "runner", "ubuntu", "test", "users", "home", "local", "alice",
                 "guest", "owner", "default", "public", "developer", "builder", "worker", "vagrant"}


def test_operator_values_are_never_in_source() -> None:
    """Scan for full path forms only (home-folder prefix + name, built from runtime values), never
    bare words; skip when the name is short or common, where a match would mean nothing."""
    import os
    src = Path(hzm_paths.__file__).read_text(encoding="utf-8")
    name = os.environ.get("USERNAME") or os.environ.get("USER") or ""
    home = str(Path.home())
    if len(Path(home).parts) >= 3:  # a real per-user home, not "/" or "/root"
        for form in {home, home.replace("\\", "/"), home.replace("\\", "\\\\")}:
            assert form not in src
    if len(name) < 6 or name.lower() in _COMMON_NAMES:
        return
    for prefix in ("\\Users\\", "/Users/", "/home/", "\\\\Users\\\\"):
        assert (prefix + name).lower() not in src.lower()


@pytest.mark.parametrize("home", HOMES)
def test_completed_reply_with_encoded_home_never_reaches_the_bus(tmp_path: Path, home: str) -> None:
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public"}])
    payload = json.dumps(json.dumps(home + "\\x"))
    script = _script(tmp_path, "rep", f"print({payload!r})\n")
    cross_invoke.register_adapter(ws, cross_invoke.AdapterSpec(
        seat="rep", driver="command", hosting="local", cmd_template=["{python}", str(script)]))
    res = cross_invoke.invoke_seat(ws, from_seat="claude", to_seat="rep", repo_arg="pub", prompt="p",
                                   authorized_by="Colin")
    assert res["status"] == "COMPLETED"
    for f in ws.rglob("*.json"):
        if "runs" in f.parts:
            continue  # local run files hold raw driver output by design (documented limit)
        assert not _leaks(f.read_text(encoding="utf-8")), f


@pytest.mark.parametrize("text", ALL_FORMS[:6])
def test_seat_flag_refuses_encoded_home_paths(tmp_path: Path, text: str, capsys) -> None:
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public"}])
    code = seat_flag.main(["--root", str(ws), "plant", "--seat", "claude", "--repo", "pub",
                           "--knows", text, "--json"])
    cap = capsys.readouterr()
    assert code != 0 and not _leaks(cap.out + cap.err)
    assert not any(_leaks(f.read_text(encoding="utf-8")) for f in ws.rglob("*.json"))


@pytest.mark.parametrize("blob", ALL_FORMS)
def test_hud_http_responses_never_carry_encoded_home_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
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
                assert not _leaks(resp.read().decode("utf-8")), path
    finally:
        server.shutdown()


@pytest.mark.parametrize("text", ALL_FORMS)
def test_cloud_http_body_with_encoded_home_is_never_sent(monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    sent: list[object] = []
    monkeypatch.setattr(cross_invoke, "_http_open", lambda req, *a, **k: sent.append(req))
    spec = cross_invoke.AdapterSpec(seat="api", driver="openai_compat_api", hosting="cloud", model="m",
                                    base_url="https://example.invalid/v1")
    with pytest.raises(ValueError):
        cross_invoke._dispatch_openai_compat_api(text, spec, 5)
    assert not sent


@pytest.mark.parametrize("text", ALL_FORMS[:6] + [f"--{GHP}"])
def test_cli_errors_never_echo_encoded_home_paths(tmp_path: Path, text: str, capsys) -> None:
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public"}])
    try:
        cross_invoke.main(["call", "--root", str(ws), "--repo", text, "--from", "claude", "--to", "mira",
                           "--prompt", "p", "--authorized-by", "Colin", "--dry-run", "--json"])
    except SystemExit:
        pass  # argparse refusal (an option-like value): its message is checked below too
    cap = capsys.readouterr()
    assert not _leaks(cap.out + cap.err) and GHP not in cap.out + cap.err


# --- 2. public disclosure keys on the public-checkout fact ------------------------------------

def _aliased_public(tmp_path: Path) -> Path:
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public"},
                        {"id": "Bad Id!", "path": "pub", "visibility": "commercial"},
                        {"id": "kid", "path": "pub/secretchild", "visibility": "zone_only"},
                        {"id": "privsib", "path": "privsib", "visibility": "private"}])
    (ws / "pub" / "README.md").write_text("x", encoding="utf-8")
    return ws


def test_aliased_public_checkout_boot_packet_hides_nonpublic_dirs(tmp_path: Path) -> None:
    ws = _aliased_public(tmp_path)
    pkt = cold_boot.build_cold_boot_packet(ws, repo_arg="pub", include_pickup=False, terse=True, rel_paths=True)
    text = json.dumps(pkt)
    assert "secretchild" not in text and "privsib" not in text


def test_aliased_public_checkout_envelope_hides_nonpublic_dirs(tmp_path: Path) -> None:
    ws = _aliased_public(tmp_path)
    idx = hzm_paths.load_projects_index(ws)
    lines = cross_invoke._build_cold_boot_context_lines(ws, repo_id="pub", cwd=ws / "pub", prompt="p",
                                                        session_id=None, vis="zone_only", projects=idx)
    assert not any("secretchild" in ln or "privsib" in ln for ln in lines)


def test_aliased_public_checkout_still_refuses_private_voice_reference(tmp_path: Path) -> None:
    ws = _aliased_public(tmp_path)
    with pytest.raises(cross_invoke.PolicyRefusalError):
        cross_invoke.invoke_seat(ws, from_seat="claude", to_seat="mira", repo_arg="pub",
                                 prompt="use the private-voice notes", dry_run=True)


def test_aliased_public_checkout_omits_runtime_references_on_the_bus(tmp_path: Path) -> None:
    ws = _aliased_public(tmp_path)
    script = _script(tmp_path, "ok", "print('ok')\n")
    cross_invoke.register_adapter(ws, cross_invoke.AdapterSpec(
        seat="okseat", driver="command", hosting="local", cmd_template=["{python}", str(script)]))
    cross_invoke.invoke_seat(ws, from_seat="claude", to_seat="okseat", repo_arg="pub", prompt="p",
                             authorized_by="Colin")
    for f in ws.rglob("msg_*.json"):
        assert "receipt.json" not in f.read_text(encoding="utf-8") and "prompt_ref" not in f.read_text(encoding="utf-8")


# --- 3. outbound paths --------------------------------------------------------------------------

def test_register_refuses_a_forbidden_model_without_echo(tmp_path: Path, capsys) -> None:
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public"}])
    code = cross_invoke.main(["register", "--root", str(ws), "--seat", "leaky", "--driver", "command",
                              "--model", f"m-{GHP}", "--cmd-template", "x", "--json"])
    cap = capsys.readouterr()
    assert code != 0 and GHP not in cap.out + cap.err
    reg = cross_invoke.adapters_registry_path(ws)
    assert not reg.exists() or GHP not in reg.read_text(encoding="utf-8")


def test_antigravity_adapter_body_passes_the_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[object] = []
    monkeypatch.setattr(cross_invoke, "_http_open", lambda req, *a, **k: sent.append(req))
    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", "127.0.0.1:1")
    monkeypatch.setenv("ANTIGRAVITY_CSRF_TOKEN", "x")
    monkeypatch.setenv("ANTIGRAVITY_PROJECT_ID", f"p-{GHP}")
    spec = cross_invoke.AdapterSpec(seat="agy", driver="agy_service", hosting="cloud")
    with pytest.raises(ValueError):
        cross_invoke._dispatch_agy_service("hello", spec, "title")
    assert not sent


def test_only_the_shared_helper_opens_http_connections() -> None:
    tree = ast.parse(Path(cross_invoke.__file__).read_text(encoding="utf-8"))
    offenders = []
    for fn in ast.walk(tree):
        if not isinstance(fn, ast.FunctionDef) or fn.name == "_http_open":
            continue
        for node in ast.walk(fn):
            if isinstance(node, ast.Attribute) and node.attr in ("urlopen", "build_opener"):
                offenders.append(fn.name)
            if isinstance(node, ast.Name) and node.id == "requests":
                offenders.append(fn.name)
    assert not offenders, offenders


def test_fixed_message_errors_are_raised_only_with_fixed_messages() -> None:
    allowed_names = {"label", "name", "kind"}
    fixed = {"InputRefusedError", "OperationRefusedError", "FixedPolicyRefusalError"}
    bad = []
    for mod in ("hzm_paths", "cross_invoke", "seat_flag", "seat_bus", "run_status", "project_guide"):
        path = Path(cross_invoke.__file__).with_name(f"{mod}.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not (isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call)):
                continue
            func = node.exc.func
            if not (isinstance(func, ast.Name) and func.id in fixed):
                continue
            for arg in node.exc.args:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    continue
                if "_ALLOC_BLOCK_MESSAGES" in ast.unparse(arg) and not any(
                        isinstance(n, ast.Name) and n.id not in ("_ALLOC_BLOCK_MESSAGES", "state")
                        for n in ast.walk(arg)):
                    continue  # lookup in a module-level table of constant strings
                if isinstance(arg, ast.JoinedStr) and all(
                        isinstance(v, ast.Constant) or (isinstance(v, ast.FormattedValue)
                                                        and isinstance(v.value, ast.Name) and v.value.id in allowed_names)
                        for v in arg.values):
                    continue
                bad.append(f"{mod}:{node.lineno}")
    assert not bad, bad


@pytest.mark.parametrize("as_json", [True, False])
def test_failed_driver_token_never_reaches_cli_output(tmp_path: Path, as_json: bool, capsys) -> None:
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public"}])
    script = _script(tmp_path, "bad", f"import sys; print({GHP!r}); sys.exit(1)\n")
    cross_invoke.register_adapter(ws, cross_invoke.AdapterSpec(
        seat="bad", driver="command", hosting="local", cmd_template=["{python}", str(script)]))
    cross_invoke.main(["call", "--root", str(ws), "--repo", "pub", "--from", "claude", "--to", "bad",
                       "--prompt", "p", "--authorized-by", "Colin", *(["--json"] if as_json else [])])
    cap = capsys.readouterr()
    assert GHP not in cap.out + cap.err


@pytest.mark.parametrize("bad", ["  sk", "abc", " key=value ", "C:\\Users"])
def test_cli_errors_come_only_from_fixed_templates(tmp_path: Path, bad: str, capsys) -> None:
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public"}])
    cross_invoke.main(["call", "--root", str(ws), "--repo", f"zz{bad}zz", "--from", "claude", "--to", "mira",
                       "--prompt", "p", "--authorized-by", "Colin", "--dry-run", "--json"])
    out = json.loads(capsys.readouterr().out)
    assert bad.strip() not in out["error"]


def test_unexpected_exception_text_is_never_shown() -> None:
    assert "secretvalue" not in hzm_paths.cli_error_text(ValueError("bad secretvalue given"))
    assert hzm_paths.cli_error_text(hzm_paths.InputRefusedError("Fixed text.")) == "Fixed text."


# --- 4. owned_files -----------------------------------------------------------------------------

@pytest.mark.parametrize("bad", [["./~/docs"], ["./~"], ["a/./~x/../.."], [" "], ["  ", "\t"]])
def test_owned_files_validated_after_normalizing(tmp_path: Path, bad: list[str]) -> None:
    with pytest.raises(ValueError):
        cross_invoke._normalize_owned_files(bad, tmp_path)


def test_cli_whitespace_only_owned_files_is_refused(tmp_path: Path, capsys) -> None:
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public"}])
    code = cross_invoke.main(["call", "--root", str(ws), "--repo", "pub", "--from", "claude", "--to", "mira",
                              "--prompt", "p", "--authorized-by", "Colin", "--mode", "workspace-write",
                              "--owned-files", " ", "--dry-run", "--json"])
    out = json.loads(capsys.readouterr().out)
    assert code != 0 and out["status"] == "FAIL"


# --- 5. driver output parse never strands a run -------------------------------------------------

def _status(res: dict) -> dict:
    return json.loads((Path(res["receipt_path"]).parent / "status.json").read_text(encoding="utf-8"))


def test_huge_integer_cost_still_settles_with_a_receipt(tmp_path: Path) -> None:
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public"}])
    script = _script(tmp_path, "cost", "print('{\"result\": \"ok\", \"total_cost_usd\": ' + '9' * 4401 + '}')\n")
    cross_invoke.register_adapter(ws, cross_invoke.AdapterSpec(
        seat="coster", driver="command", hosting="local", model_family="openai",
        cmd_template=["{python}", str(script)]))
    res = cross_invoke.invoke_seat(ws, from_seat="claude", to_seat="coster", repo_arg="pub", prompt="p",
                                   authorized_by="Colin")
    assert _status(res)["state"] in ("done", "failed")
    assert Path(res["receipt_path"]).is_file()


def test_parse_exception_settles_failed_driver_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public"}])
    script = _script(tmp_path, "ok", "print('ok')\n")
    cross_invoke.register_adapter(ws, cross_invoke.AdapterSpec(
        seat="okseat", driver="command", hosting="local", cmd_template=["{python}", str(script)]))

    def _boom(*a, **k):
        raise RecursionError("deep")

    monkeypatch.setattr(cross_invoke, "parse_driver_output", _boom)
    res = cross_invoke.invoke_seat(ws, from_seat="claude", to_seat="okseat", repo_arg="pub", prompt="p",
                                   authorized_by="Colin")
    st = _status(res)
    assert res["status"] == "FAILED" and st["state"] == "failed" and st.get("error_kind") == "driver_error"
    assert Path(res["receipt_path"]).is_file()


def test_bounded_json_loads_never_raises_on_numbers() -> None:
    from run_status import bounded_json_loads
    assert bounded_json_loads('{"a": ' + "9" * 5000 + ', "b": 1e400, "c": NaN, "d": 3}') == \
        {"a": None, "b": None, "c": None, "d": 3}


# --- 7. HUD single registry read ----------------------------------------------------------------

def test_uncached_hud_telemetry_reads_the_registry_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public"}])
    calls = [0]
    real = hzm_paths.load_projects_index

    def _count(root, *a, **k):
        calls[0] += 1
        return real(root, *a, **k)

    monkeypatch.setattr(hzm_paths, "load_projects_index", _count)
    cockpit_hud.collect_telemetry(ws, cockpit_hud._CacheBox())
    assert calls[0] == 1


def test_hud_bus_scan_ignores_unregistered_and_local_only_channel_dirs(tmp_path: Path) -> None:
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public"},
                        {"id": "loc", "path": "loc", "visibility": "local_only"}])
    for name in ("loc", "ghost"):
        seat_bus_dir = ws / "audit_lane" / "seat_flags" / name / "channels" / "room--x"
        seat_bus_dir.mkdir(parents=True)
        (seat_bus_dir / "msg_1.json").write_text(json.dumps({"subject": f"hidden {name}", "id": "m1"}),
                                                 encoding="utf-8")
    from datetime import UTC, datetime
    stats = cockpit_hud._scan_bus_interchange(ws, datetime.now(UTC))
    assert "hidden" not in json.dumps(stats)


def test_subprocess_cli_output_is_redacted(tmp_path: Path) -> None:
    # The real console entry point (not main() in-process) also redacts its output.
    ws = _ws(tmp_path, [{"id": "pub", "path": "pub", "visibility": "public"}])
    proc = subprocess.run([sys.executable, str(Path(cross_invoke.__file__)), "call", "--root", str(ws),
                           "--repo", HOMES[2], "--from", "claude", "--to", "mira", "--prompt", "p",
                           "--authorized-by", "Colin", "--dry-run", "--json"], check=False, capture_output=True, text=True)
    assert not _leaks(proc.stdout + proc.stderr)
    _ = seat_bus  # imported for symmetry with other round tests
