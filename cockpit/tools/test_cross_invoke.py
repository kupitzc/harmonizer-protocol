"""Unit and mock-CLI integration tests for tools/cross_invoke.py (zero live tokens)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import cross_invoke
import hzm_paths
import project_guide
import pytest
import run_status
import seat_bus


def _make_workspace(tmp_path: Path) -> Path:
    (tmp_path / "priv").mkdir()
    (tmp_path / "pub").mkdir()
    (tmp_path / "local_secret").mkdir()
    (tmp_path / "audit_lane").mkdir()
    manifest = {
        "projects": [
            {"id": "priv-proj", "path": "priv", "visibility": "private"},
            {"id": "pub-proj", "path": "pub", "visibility": "public"},
            {"id": "local-secret", "path": "local_secret", "visibility": "local_only"},
        ]
    }
    (tmp_path / "projects.json").write_text(json.dumps(manifest), encoding="utf-8")
    return tmp_path


def _write_mock_cli(tmp_path: Path, name: str, script_body: str) -> Path:
    p = tmp_path / f"mock_{name}.py"
    p.write_text(script_body, encoding="utf-8", newline="\n")
    return p


def test_dry_run_and_driver_command_builders(tmp_path: Path) -> None:
    root = _make_workspace(tmp_path)
    cwd = root / "priv"
    pf = tmp_path / "prompt.txt"
    of = tmp_path / "out.txt"

    c_cmd, mode = cross_invoke.build_driver_command(
        cross_invoke.AdapterSpec(seat="claude", driver="claude_cli", binary="/bin/claude", model="opus"),
        cwd=cwd,
        mode="read-only",
        prompt_file=pf,
        output_file=of,
    )
    assert mode == "stdin"
    assert c_cmd[:6] == ["/bin/claude", "-p", "--output-format", "json", "--permission-mode", "plan"]
    assert "--model" in c_cmd and "opus" in c_cmd

    w_cmd, _ = cross_invoke.build_driver_command(
        cross_invoke.AdapterSpec(
            seat="mira",
            driver="wsl_codex_cli",
            binary="wsl.exe",
            wsl_binary="/usr/local/bin/codex",
        ),
        cwd=Path(r"C:\workspace\repo") if sys.platform.startswith("win") else cwd,
        mode="workspace-write",
        prompt_file=pf,
        output_file=Path(r"C:\workspace\out.txt") if sys.platform.startswith("win") else of,
    )
    assert w_cmd[0:4] == ["wsl.exe", "--exec", "/usr/local/bin/codex", "exec"]
    assert "workspace-write" in w_cmd
    assert w_cmd[-1] == "-"
    if sys.platform.startswith("win"):
        assert "/mnt/c/workspace/repo" in w_cmd
        assert "/mnt/c/workspace/out.txt" in w_cmd

    a_cmd, mode = cross_invoke.build_driver_command(
        cross_invoke.AdapterSpec(seat="neon", driver="agy_cli", binary="/bin/agy", effort="high"),
        cwd=cwd,
        mode="read-only",
        prompt_file=pf,
        output_file=of,
    )
    assert "--mode" in a_cmd and "plan" in a_cmd and "--sandbox" in a_cmd
    assert mode == "agy-stream"
    assert a_cmd[a_cmd.index("--input-format") + 1] == "stream-json"
    assert a_cmd[a_cmd.index("--output-format") + 1] == "stream-json"


def test_provider_stream_needs_a_final_result(tmp_path):
    pending = '{"event":"init","conversation_id":"session"}'
    completed = '{"event":"result","result":{"status":"SUCCESS","response":"ok","conversation_id":"session"}}'
    failed = '{"event":"result","result":{"status":"ERROR","error":"quota","conversation_id":"session"}}'
    missing = tmp_path / "no-output"
    assert cross_invoke.parse_driver_output("agy_cli", pending, missing)[0] == ""
    assert cross_invoke.parse_driver_output("agy_cli", pending + "\n" + completed, missing) == (
        "ok", "session", {"is_error": False})
    assert cross_invoke.parse_driver_output("agy_cli", failed, missing) == (
        "quota", "session", {"is_error": True})
    assert cross_invoke.parse_driver_output("codex_cli", '{"type":"thread.started"}', missing)[0] == ""


def test_project_call_round_trip_from_unrelated_prompt(tmp_path, monkeypatch):
    root_dir = tmp_path / "cockpit"
    root_dir.mkdir()
    root = _make_workspace(root_dir)
    outside = tmp_path / "unrelated prompt"
    outside.mkdir()
    (root / "pub" / "marker.txt").write_text("receipt-421", encoding="utf-8")
    engine = Path(cross_invoke.__file__).resolve()
    # The middle seat changes to an unrelated directory before asking the reader.
    middle = _write_mock_cli(tmp_path, "middle", """
import json, os, subprocess, sys
os.chdir(sys.argv[2])
child = subprocess.run([sys.executable, sys.argv[1], "call", "--to", "reader",
                        "--prompt", "Read marker.txt", "--json"],
                       capture_output=True, text=True, check=True)
print(json.dumps({"result": child.stdout}))
""")
    reader = _write_mock_cli(tmp_path, "reader", """
import json, os
from pathlib import Path
print(json.dumps({"result": json.dumps([Path("marker.txt").read_text(), os.environ["HZM_PROJECT"]])}))
""")
    for seat, template in (("middle", [str(middle), str(engine), str(outside)]),
                           ("reader", [str(reader)])):
        cross_invoke.register_adapter(root, cross_invoke.AdapterSpec(
            seat=seat, driver="command", hosting="local", cmd_template=["{python}", *template]))
    for key in list(os.environ):
        if key.startswith("HZM_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HZM_ROOT", str(root))
    proc = subprocess.run([sys.executable, str(engine), "call", "--from", "writer",
                           "--to", "middle", "--repo", "pub-proj", "--authorized-by", "owner",
                           "--prompt", "Ask the reader", "--max-nested", "1", "--json"],
                          cwd=outside, capture_output=True, text=True, check=True)
    first = json.loads(proc.stdout)
    second = json.loads(first["reply_text"])
    assert first["status"] == second["status"] == "COMPLETED"
    assert second["parent_run_id"] == first["run_id"]
    assert (first["depth"], second["depth"]) == (1, 2)
    assert (second["from_seat"], second["to_seat"]) == ("middle", "reader")
    # CLI stdout is redacted, so a workspace under a home directory prints masked.
    assert first["cwd"] == second["cwd"] == hzm_paths.redact_secrets(str(root / "pub"))
    assert json.loads(second["reply_text"]) == ["receipt-421", "pub-proj"]
    for receipt in (first, second):
        assert receipt["request_msg_id"] and receipt["reply_msg_id"]
        on_disk = json.loads((hzm_paths.runs_dir(root) / receipt["run_id"] / "receipt.json").read_text(encoding="utf-8"))
        assert json.loads(hzm_paths.redact_secrets(json.dumps(on_disk))) == receipt


def test_project_call_selection(tmp_path, monkeypatch):
    root = _make_workspace(tmp_path)
    monkeypatch.delenv("HZM_PROJECT", raising=False)
    monkeypatch.delenv("HZM_PARENT_RUN_ID", raising=False)
    monkeypatch.chdir(root)
    with pytest.raises(ValueError, match="no unique registered project"):
        cross_invoke.call_project(root, None)
    nested = root / "pub" / "nested"
    nested.mkdir()
    monkeypatch.chdir(nested)
    assert cross_invoke.call_project(root, None) == "pub-proj"
    assert cross_invoke.call_project(root, "priv-proj") == "priv-proj"
    with pytest.raises(ValueError, match="Unregistered"):
        cross_invoke.call_project(root, "_global")
    monkeypatch.setenv("HZM_PROJECT", "priv-proj")
    monkeypatch.setenv("HZM_ROOT", str(root))
    monkeypatch.setenv("HZM_PARENT_RUN_ID", "first")
    assert cross_invoke.call_project(root, None) == "priv-proj"
    with pytest.raises(cross_invoke.PolicyRefusalError):
        cross_invoke.call_project(root, "pub-proj")


def test_operator_binding_is_independent_of_prompt_directory(tmp_path, monkeypatch):
    root = _make_workspace(tmp_path)
    config = tmp_path / "operator" / "workspace.json"
    monkeypatch.setattr(cross_invoke, "workspace_binding", lambda: config)
    monkeypatch.delenv("HZM_ROOT", raising=False)
    monkeypatch.chdir(root)
    with pytest.raises(ValueError, match="trusted cockpit"):
        cross_invoke.call_workspace(None)
    assert cross_invoke.main(["bind-workspace", str(root)]) == 0
    monkeypatch.chdir(root / "priv")
    assert cross_invoke.call_workspace(None) == root


def test_call_distinguishes_manual_queue_from_answer(tmp_path, capsys, monkeypatch):
    root = _make_workspace(tmp_path)
    monkeypatch.delenv("HZM_PARENT_RUN_ID", raising=False)
    cross_invoke.register_adapter(root, cross_invoke.AdapterSpec(
        seat="manual", driver="mailbox_bridge", hosting="manual"))
    code = cross_invoke.main(["call", "--root", str(root), "--repo", "pub-proj",
                              "--from", "sender", "--to", "manual", "--prompt", "Review", "--json"])
    assert code == 3
    assert json.loads(capsys.readouterr().out)["status"] == "QUEUED_MANUAL"


def test_registered_guide_reaches_provider_stdin_and_receipt(tmp_path):
    root = _make_workspace(tmp_path)
    mirror = root / "guides"
    subprocess.run(["git", "init", "-q", str(mirror)], check=True)
    description = root / "pub" / "README.md"
    description.write_text("Project description 418", encoding="utf-8")
    (root / "pub" / "USAGE.md").write_text("Usage instruction 912", encoding="utf-8")
    registration = project_guide.sync(root, "pub-proj", "README.md", "USAGE.md", mirror)
    reader = _write_mock_cli(tmp_path, "stdin", """
import sys
import threading
import time
request = sys.stdin.read()
assert "Project description 418" in request and "Usage instruction 912" in request
print("Read both from stdin")
""")
    cross_invoke.register_adapter(root, cross_invoke.AdapterSpec(
        seat="reader", driver="command", hosting="local", cmd_template=["{python}", str(reader)]))
    args = {"from_seat": "writer", "to_seat": "reader", "repo_arg": "pub-proj",
            "prompt": "Read the project guide", "authorized_by": "owner"}
    result = cross_invoke.invoke_seat(root, **args)
    assert result["status"] == "COMPLETED"
    assert result["reply_text"] == "Read both from stdin"
    assert result["project_guide_sha256"] == registration["sha256"]
    description.write_text("Changed since registration", encoding="utf-8")
    with pytest.raises(ValueError, match="Refresh"):
        cross_invoke.invoke_seat(root, **args)


def test_human_authorization_gate_blocks_unauthorized_live_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _make_workspace(tmp_path)
    monkeypatch.delenv("HZM_AUTHORIZED_BY", raising=False)
    mock = _write_mock_cli(tmp_path, "echo", "import sys; print('hi')\n")
    cross_invoke.register_adapter(
        root,
        cross_invoke.AdapterSpec(
            seat="mock-claude",
            driver="command",
            model_family="anthropic",
            hosting="cloud",
            cmd_template=["{python}", str(mock)],
        ),
    )

    # Dry-run succeeds even without --authorized-by
    dr = cross_invoke.invoke_seat(
        root,
        from_seat="neon",
        to_seat="mock-claude",
        repo_arg="priv-proj",
        prompt="Inspect seat_bus.py",
        dry_run=True,
    )
    assert dr["status"] == "DRY_RUN"
    assert dr["planned_cmd"][1] == str(mock)

    # Live call without --authorized-by fails with PolicyRefusalError
    with pytest.raises(cross_invoke.PolicyRefusalError, match="explicit human direction"):
        cross_invoke.invoke_seat(
            root,
            from_seat="neon",
            to_seat="mock-claude",
            repo_arg="priv-proj",
            prompt="Inspect seat_bus.py",
            dry_run=False,
        )


def test_local_only_privacy_firewall_blocks_cloud_allows_local(tmp_path: Path) -> None:
    root = _make_workspace(tmp_path)
    mock = _write_mock_cli(tmp_path, "local", "import sys, json; print(json.dumps({'result': 'LOCAL_OK'}))\n")
    cross_invoke.register_adapter(
        root,
        cross_invoke.AdapterSpec(
            seat="cloud-seat",
            driver="command",
            model_family="openai",
            hosting="cloud",
            cmd_template=["{python}", str(mock)],
        ),
    )
    cross_invoke.register_adapter(
        root,
        cross_invoke.AdapterSpec(
            seat="local-seat",
            driver="command",
            model_family="local_oss",
            hosting="local",
            cmd_template=["{python}", str(mock)],
        ),
    )

    with pytest.raises(cross_invoke.PolicyRefusalError, match="local_only"):
        cross_invoke.invoke_seat(
            root,
            from_seat="neon",
            to_seat="cloud-seat",
            repo_arg="local-secret",
            prompt="Read local file",
            authorized_by="colin",
        )

    res = cross_invoke.invoke_seat(
        root,
        from_seat="neon",
        to_seat="local-seat",
        repo_arg="local-secret",
        prompt="Summarize local file",
        authorized_by="colin",
    )
    assert res["status"] == "COMPLETED"
    assert res["reply_text"] == "LOCAL_OK"


def test_auditor_role_enforces_read_only_no_nesting_and_cross_family(tmp_path: Path) -> None:
    root = _make_workspace(tmp_path)
    mock = _write_mock_cli(tmp_path, "audit", "import sys, json; print(json.dumps({'result': 'AUDIT_PASS'}))\n")
    cross_invoke.register_adapter(
        root,
        cross_invoke.AdapterSpec(seat="neon", driver="command", model_family="google", hosting="cloud", cmd_template=["{python}", str(mock)]),
    )
    cross_invoke.register_adapter(
        root,
        cross_invoke.AdapterSpec(
            seat="neon-twin",
            driver="command",
            model_family="google",
            hosting="cloud",
            enforceable_read_only=True,
            cmd_template=["{python}", str(mock)],
        ),
    )
    cross_invoke.register_adapter(
        root,
        cross_invoke.AdapterSpec(
            seat="claude",
            driver="command",
            model_family="anthropic",
            hosting="cloud",
            enforceable_read_only=True,
            cmd_template=["{python}", str(mock)],
        ),
    )
    cross_invoke.register_adapter(
        root,
        cross_invoke.AdapterSpec(
            seat="unenforced-auditor",
            driver="command",
            model_family="openai",
            hosting="cloud",
            enforceable_read_only=False,
            cmd_template=["{python}", str(mock)],
        ),
    )

    # Same model family rejected for auditor
    with pytest.raises(cross_invoke.PolicyRefusalError, match="Cross-model audit disjointness"):
        cross_invoke.invoke_seat(
            root, from_seat="neon", to_seat="neon-twin", repo_arg="priv-proj",
            prompt="Audit", role="auditor", mode="read-only", authorized_by="colin",
        )

    # Auditor write mode rejected
    with pytest.raises(cross_invoke.PolicyRefusalError, match="mode='read-only'"):
        cross_invoke.invoke_seat(
            root, from_seat="neon", to_seat="claude", repo_arg="priv-proj",
            prompt="Audit", role="auditor", mode="workspace-write", authorized_by="colin",
        )

    # Auditor nested spawn rejected
    with pytest.raises(cross_invoke.PolicyRefusalError, match="max_nested=0"):
        cross_invoke.invoke_seat(
            root, from_seat="neon", to_seat="claude", repo_arg="priv-proj",
            prompt="Audit", role="auditor", mode="read-only", max_nested=1, authorized_by="colin",
        )

    # Unenforceable read-only adapter rejected for auditor without isolated snapshot
    with pytest.raises(cross_invoke.PolicyRefusalError, match="does not enforce read-only"):
        cross_invoke.invoke_seat(
            root, from_seat="neon", to_seat="unenforced-auditor", repo_arg="priv-proj",
            prompt="Audit", role="auditor", mode="read-only", authorized_by="colin",
        )

    # Same unenforceable adapter succeeds when isolated in a read-only snapshot
    res_snap = cross_invoke.invoke_seat(
        root, from_seat="neon", to_seat="unenforced-auditor", repo_arg="priv-proj",
        prompt="Audit", role="auditor", mode="read-only", isolated_readonly_snapshot=True, authorized_by="colin",
    )
    assert res_snap["status"] == "COMPLETED"
    assert res_snap["isolated_readonly_snapshot"] is True

    # Cross-family read-only audit succeeds and auto-posts threaded verdict to seat_bus!
    res = cross_invoke.invoke_seat(
        root, from_seat="neon", to_seat="claude", repo_arg="priv-proj",
        prompt="Audit tools/seat_bus.py", role="auditor", mode="read-only", authorized_by="colin",
    )
    assert res["status"] == "COMPLETED"
    assert res["reply_text"] == "AUDIT_PASS"
    assert res["request_msg_id"] and res["reply_msg_id"]
    thread = seat_bus.read_message_or_thread(root, repo_arg="priv-proj", msg_id=res["reply_msg_id"], thread=True)
    assert [m["kind"] for m in thread["messages"]] == ["audit_request", "system", "audit_verdict"]


def test_depth_cap_and_mailbox_bridge_fallback(tmp_path: Path) -> None:
    root = _make_workspace(tmp_path)

    # Depth cap blocks recursion past max_depth
    with pytest.raises(cross_invoke.PolicyRefusalError, match="max_depth"):
        cross_invoke.invoke_seat(
            root,
            from_seat="neon",
            to_seat="web-mira",
            repo_arg="priv-proj",
            prompt="Too deep",
            depth=3,
            max_depth=2,
            authorized_by="colin",
        )

    # Mailbox bridge queues copy-paste packet without needing any CLI binary
    res = cross_invoke.invoke_seat(
        root,
        from_seat="neon",
        to_seat="web-mira",
        repo_arg="priv-proj",
        prompt="Please review from ChatGPT Web",
        driver_override="mailbox_bridge",
    )
    assert res["status"] == "QUEUED_MANUAL"
    assert seat_bus.PACKET_BEGIN in (res["packet_text"] or "")


def test_output_parsers_for_claude_codex_and_output_file(tmp_path: Path) -> None:
    out_file = tmp_path / "last.txt"
    text, sid, meta = cross_invoke.parse_driver_output(
        "claude_cli",
        json.dumps({"result": "Hello from Claude", "session_id": "sess-42", "total_cost_usd": 0.01}),
        out_file,
    )
    assert text == "Hello from Claude"
    assert sid == "sess-42"
    assert meta["total_cost_usd"] == 0.01

    jsonl = "\n".join(
        [
            json.dumps({"type": "thread.started", "thread_id": "thr-99"}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "Hello from Codex"}}),
        ]
    )
    text2, sid2, _ = cross_invoke.parse_driver_output("codex_cli", jsonl, out_file)
    assert text2 == "Hello from Codex"
    assert sid2 == "thr-99"

    out_file.write_text("Final output file message\n", encoding="utf-8")
    text3, sid3, _ = cross_invoke.parse_driver_output("wsl_codex_cli", jsonl, out_file)
    assert text3 == "Final output file message"
    assert sid3 == "thr-99"


def test_windows_codex_prefers_build_with_tool_helper(tmp_path, monkeypatch):
    import os
    import time

    home, local = tmp_path / "home", tmp_path / "local"
    bare = home / ".codex" / ".sandbox-bin" / "codex.exe"
    full = local / "OpenAI" / "Codex" / "bin" / "abc123" / "codex.exe"
    newer_bare_build = local / "OpenAI" / "Codex" / "bin" / "zzz999" / "codex.exe"
    for exe in (bare, full, newer_bare_build):
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b"")
    (full.parent / cross_invoke.CODEX_HELPER).write_bytes(b"")
    later = time.time() + 60
    os.utime(newer_bare_build, (later, later))
    assert cross_invoke._windows_codex_bin(home, local) == (str(full), True)

    # No complete build: fall back to the newest binary and report the missing helper.
    (full.parent / cross_invoke.CODEX_HELPER).unlink()
    assert cross_invoke._windows_codex_bin(home, local) == (str(newer_bare_build), False)
    assert cross_invoke._windows_codex_bin(home, None) == (str(bare), False)
    assert cross_invoke._windows_codex_bin(tmp_path / "nobody", None) == (None, False)


def test_opencode_and_aider_driver_builders_and_parsers(tmp_path: Path) -> None:
    root = _make_workspace(tmp_path)
    cwd = root / "priv"
    pf = tmp_path / "prompt.txt"
    of = tmp_path / "out.txt"

    oc_cmd, oc_in = cross_invoke.build_driver_command(
        cross_invoke.AdapterSpec(seat="opencode", driver="opencode_cli", binary="/bin/opencode", model="deepseek/deepseek-v4-pro"),
        cwd=cwd,
        mode="read-only",
        prompt_file=pf,
        output_file=of,
        session_id="ses_123",
    )
    assert oc_in == "stdin"
    assert oc_cmd[:4] == ["/bin/opencode", "run", "--format", "json"]
    assert "--model" in oc_cmd and "deepseek/deepseek-v4-pro" in oc_cmd
    assert "--session" in oc_cmd and "ses_123" in oc_cmd

    oc_stream = "\n".join([
        json.dumps({"type": "text", "sessionID": "ses_123", "part": {"text": "Audit finding 1"}}),
        json.dumps({"type": "text", "sessionID": "ses_123", "part": {"text": "Verdict: PASS"}}),
    ])
    txt, sid, _ = cross_invoke.parse_driver_output("opencode_cli", oc_stream, of)
    assert txt == "Audit finding 1\n\nVerdict: PASS"
    assert sid == "ses_123"

    ai_ro, ai_in = cross_invoke.build_driver_command(
        cross_invoke.AdapterSpec(seat="aider", driver="aider_cli", binary="/bin/aider", model="deepseek/deepseek-reasoner"),
        cwd=cwd,
        mode="read-only",
        prompt_file=pf,
        output_file=of,
    )
    assert ai_in == "file"
    assert "--message-file" in ai_ro and "--chat-mode" in ai_ro and "ask" in ai_ro and "--dry-run" in ai_ro
    ai_wr, _ = cross_invoke.build_driver_command(
        cross_invoke.AdapterSpec(seat="aider", driver="aider_cli", binary="/bin/aider", model="deepseek/deepseek-reasoner"),
        cwd=cwd,
        mode="workspace-write",
        prompt_file=pf,
        output_file=of,
    )
    assert "--chat-mode" not in ai_wr and "--dry-run" not in ai_wr

    # Both opencode_cli and aider_cli are fail-closed for --role auditor without --readonly-snapshot
    cross_invoke.register_adapter(
        root, cross_invoke.AdapterSpec(seat="oc-aud", driver="opencode_cli", binary="/bin/opencode", model_family="deepseek"),
    )
    cross_invoke.register_adapter(
        root, cross_invoke.AdapterSpec(seat="ai-aud", driver="aider_cli", binary="/bin/aider", model_family="deepseek"),
    )
    for bad_seat in ("oc-aud", "ai-aud"):
        with pytest.raises(cross_invoke.PolicyRefusalError, match="does not enforce read-only"):
            cross_invoke.invoke_seat(
                root, from_seat="neon", to_seat=bad_seat, repo_arg="priv-proj",
                prompt="Audit", role="auditor", mode="read-only", authorized_by="colin",
            )

    # Local-only firewall blocks cloud opencode/aider AND blocks misclassified hosting='local' without local model prefix
    for drv, seat in (("opencode_cli", "oc-loc"), ("aider_cli", "ai-loc")):
        cross_invoke.register_adapter(
            root, cross_invoke.AdapterSpec(seat=seat, driver=drv, binary=f"/bin/{drv}", hosting="local", model="deepseek/deepseek-chat"),
        )
        with pytest.raises(cross_invoke.PolicyRefusalError, match="explicit local model prefix"):
            cross_invoke.invoke_seat(
                root, from_seat="neon", to_seat=seat, repo_arg="local-secret",
                prompt="Read private", authorized_by="colin", dry_run=True,
            )
        # With explicit ollama/ model prefix, dry-run passes local_only firewall
        dr_ok = cross_invoke.invoke_seat(
            root, from_seat="neon", to_seat=seat, repo_arg="local-secret",
            prompt="Read private", model_override="ollama/qwen3:14b", authorized_by="colin", dry_run=True,
        )
        assert dr_ok["status"] == "DRY_RUN"

    # Gateway/multi-vendor cross-family auditor disjointness resolves underlying provider family and fails closed if ambiguous
    cross_invoke.register_adapter(
        root,
        cross_invoke.AdapterSpec(
            seat="gw-or",
            driver="openai_compat_api",
            base_url="https://openrouter.ai/api/v1",
            api_key_env="HZM_TEST_OR_KEY",
            model="custom/opaque-alias",
            model_family="openrouter",
            hosting="cloud",
        ),
    )
    with pytest.raises(cross_invoke.PolicyRefusalError, match="concrete provider model family"):
        cross_invoke.invoke_seat(
            root, from_seat="neon", to_seat="gw-or", repo_arg="priv-proj",
            prompt="Audit", role="auditor", mode="read-only", authorized_by="colin", dry_run=True,
        )
    # Same underlying family (google/gemini) routed through openrouter is blocked when caller is neon (google)!
    with pytest.raises(cross_invoke.PolicyRefusalError, match="Cross-model audit disjointness violated"):
        cross_invoke.invoke_seat(
            root, from_seat="neon", to_seat="gw-or", repo_arg="priv-proj",
            prompt="Audit", role="auditor", mode="read-only", model_override="google/gemini-2.5-pro",
            authorized_by="colin", dry_run=True,
        )
    # Disjoint underlying family (deepseek/deepseek-r1) passes and exposes planned_request in dry-run
    dr_or = cross_invoke.invoke_seat(
        root, from_seat="neon", to_seat="gw-or", repo_arg="priv-proj",
        prompt="Audit", role="auditor", mode="read-only", model_override="deepseek/deepseek-r1",
        authorized_by="colin", dry_run=True,
    )
    assert dr_or["status"] == "DRY_RUN"
    assert dr_or["planned_request"]["method"] == "POST"
    assert dr_or["planned_request"]["endpoint"] == "https://openrouter.ai/api/v1/chat/completions"
    assert dr_or["planned_request"]["effective_model_family"] == "deepseek"
    assert dr_or["planned_request"]["redirects"] == "disabled"


def test_openai_compat_api_security_and_local_loopback_audit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import http.server
    import threading

    root = _make_workspace(tmp_path)

    # 1. URL validation blocks plaintext HTTP for cloud, embedded credentials, and non-loopback local endpoints
    with pytest.raises(cross_invoke.PolicyRefusalError, match="https://"):
        cross_invoke._validate_api_base_url("http://api.deepseek.com/v1", "cloud")
    with pytest.raises(cross_invoke.PolicyRefusalError, match="embedded URL credentials"):
        cross_invoke._validate_api_base_url("https://user:secret@api.deepseek.com/v1", "cloud")
    with pytest.raises(cross_invoke.PolicyRefusalError, match="loopback"):
        cross_invoke._validate_api_base_url("http://192.168.1.50:11434/v1", "local")

    # 2. Spin up local mock OpenAI-compatible server on 127.0.0.1 supporting /v1, /redirect, and /err429
    seen_headers: dict[str, str] = {}

    class MockHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = json.loads(self.rfile.read(length).decode("utf-8"))
            if self.path.startswith("/redirect"):
                self.send_response(302)
                self.send_header("Location", "http://evil.invalid/steal")
                self.end_headers()
                return
            if self.path.startswith("/err429"):
                blob = json.dumps({"error": "rate limit exceeded"}).encode("utf-8")
                self.send_response(429)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(blob)))
                self.end_headers()
                self.wfile.write(blob)
                return
            seen_headers["auth"] = self.headers.get("Authorization", "")
            seen_headers["model"] = raw.get("model", "")
            reply = {
                "id": "chatcmpl-mock-1",
                "model": raw.get("model"),
                "choices": [{"message": {"role": "assistant", "content": "MOCK_API_AUDIT_OK"}}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 4, "total_tokens": 16},
            }
            blob = json.dumps(reply).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(blob)))
            self.end_headers()
            self.wfile.write(blob)

        def log_message(self, format: str, *args: object) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        secret_tok = "tok-test-never-persist-999"
        monkeypatch.setenv("HZM_MOCK_TEST_KEY", secret_tok)
        cross_invoke.register_adapter(
            root,
            cross_invoke.AdapterSpec(
                seat="mock-local-api",
                driver="openai_compat_api",
                base_url=f"http://127.0.0.1:{port}/v1",
                api_key_env="HZM_MOCK_TEST_KEY",
                model="mock-r1",
                model_family="local_oss",
                hosting="local",
            ),
        )
        # Passes as an enforceable read-only cross-family auditor even on local_only repo!
        res = cross_invoke.invoke_seat(
            root,
            from_seat="neon",
            to_seat="mock-local-api",
            repo_arg="local-secret",
            prompt="Audit local notes",
            role="auditor",
            mode="read-only",
            authorized_by="colin",
        )
        assert res["status"] == "COMPLETED"
        assert res["reply_text"] == "MOCK_API_AUDIT_OK"
        assert res["remote_session_id"] == "chatcmpl-mock-1"
        assert seen_headers["auth"] == f"Bearer {secret_tok}"
        assert seen_headers["model"] == "mock-r1"
        # Raw API secret MUST NEVER be persisted in registry, request.json, or receipt.json
        for persisted in (
            cross_invoke.adapters_registry_path(root),
            Path(res["receipt_path"]),
            Path(res["receipt_path"]).with_name("request.json"),
        ):
            assert secret_tok not in persisted.read_text(encoding="utf-8")

        # HTTP 302 redirect is refused immediately (PolicyRefusalError) to prevent credential leakage
        cross_invoke.register_adapter(
            root,
            cross_invoke.AdapterSpec(
                seat="mock-redir",
                driver="openai_compat_api",
                base_url=f"http://127.0.0.1:{port}/redirect",
                api_key_env="HZM_MOCK_TEST_KEY",
                model="mock-r1",
                model_family="local_oss",
                hosting="local",
            ),
        )
        with pytest.raises(cross_invoke.PolicyRefusalError, match="Refusing an HTTP redirect"):
            cross_invoke.invoke_seat(
                root, from_seat="neon", to_seat="mock-redir", repo_arg="priv-proj",
                prompt="Test redirect", authorized_by="colin",
            )

        # HTTP 429 and missing API key env var surface clean FAILED receipts
        cross_invoke.register_adapter(
            root,
            cross_invoke.AdapterSpec(
                seat="mock-429",
                driver="openai_compat_api",
                base_url=f"http://127.0.0.1:{port}/err429",
                api_key_env="HZM_MOCK_TEST_KEY",
                model="mock-r1",
                model_family="local_oss",
                hosting="local",
            ),
        )
        res_429 = cross_invoke.invoke_seat(
            root, from_seat="neon", to_seat="mock-429", repo_arg="priv-proj",
            prompt="Test 429", authorized_by="colin",
        )
        assert res_429["status"] == "FAILED" and "HTTP 429" in res_429["error"]

        monkeypatch.delenv("HZM_MOCK_TEST_KEY", raising=False)
        res_nokey = cross_invoke.invoke_seat(
            root, from_seat="neon", to_seat="mock-local-api", repo_arg="local-secret",
            prompt="No key", authorized_by="colin",
        )
        assert res_nokey["status"] == "FAILED" and "Missing API key" in res_nokey["error"]

        # Cloud openai_compat_api is blocked on local_only repos and refuses workspace-write
        cross_invoke.register_adapter(
            root,
            cross_invoke.AdapterSpec(
                seat="mock-ds",
                driver="openai_compat_api",
                base_url="https://api.deepseek.com/v1",
                api_key_env="HZM_MOCK_TEST_KEY",
                model="deepseek-reasoner",
                model_family="deepseek",
                hosting="cloud",
            ),
        )
        with pytest.raises(cross_invoke.PolicyRefusalError, match="local_only"):
            cross_invoke.invoke_seat(
                root, from_seat="neon", to_seat="mock-ds", repo_arg="local-secret",
                prompt="Leak", authorized_by="colin",
            )
        with pytest.raises(cross_invoke.PolicyRefusalError, match="does not support workspace-write"):
            cross_invoke.invoke_seat(
                root, from_seat="neon", to_seat="mock-ds", repo_arg="priv-proj",
                prompt="Edit", mode="workspace-write", authorized_by="colin",
            )
    finally:
        server.shutdown()
        server.server_close()


def test_guide_mode_ref_none_and_prompt_budget_warning(tmp_path: Path) -> None:
    root = _make_workspace(tmp_path)
    mirror = root / "guides"
    subprocess.run(["git", "init", "-q", str(mirror)], check=True)
    (root / "pub" / "README.md").write_text("SECRET_GUIDE_BODY " * 80, encoding="utf-8")
    (root / "pub" / "USAGE.md").write_text("USAGE_GUIDE_BODY " * 40, encoding="utf-8")
    project_guide.sync(root, "pub-proj", "README.md", "USAGE.md", mirror)
    cross_invoke.register_adapter(
        root,
        cross_invoke.AdapterSpec(
            seat="mock-cli",
            driver="claude_cli",
            binary="/bin/claude",
            model="sonnet",
            model_family="anthropic",
            hosting="cloud",
            supports_write=True,
            enforceable_read_only=True,
        ),
    )

    inline_res = cross_invoke.invoke_seat(
        root,
        from_seat="neon",
        to_seat="mock-cli",
        repo_arg="pub-proj",
        prompt="Short task",
        authorized_by="colin",
        dry_run=True,
        guide_mode="inline",
    )
    ref_res = cross_invoke.invoke_seat(
        root,
        from_seat="neon",
        to_seat="mock-cli",
        repo_arg="pub-proj",
        prompt="Short task",
        authorized_by="colin",
        dry_run=True,
        guide_mode="ref",
    )
    none_res = cross_invoke.invoke_seat(
        root,
        from_seat="neon",
        to_seat="mock-cli",
        repo_arg="pub-proj",
        prompt="Short task",
        authorized_by="colin",
        dry_run=True,
        guide_mode="none",
    )
    assert "SECRET_GUIDE_BODY" in inline_res["envelope_preview"]
    assert "SECRET_GUIDE_BODY" not in ref_res["envelope_preview"]
    assert "project_guide_ref=pub-proj" in ref_res["envelope_preview"]
    assert ref_res["project_guide_sha256"] == inline_res["project_guide_sha256"]
    assert ref_res["prompt_bytes"] < inline_res["prompt_bytes"]
    assert none_res["project_guide_sha256"] is None
    assert "project_guide_ref=" not in none_res["envelope_preview"]
    assert ref_res["prompt_budget_warning"] is None

    big_res = cross_invoke.invoke_seat(
        root,
        from_seat="neon",
        to_seat="mock-cli",
        repo_arg="pub-proj",
        prompt="X" * 17000,
        authorized_by="colin",
        dry_run=True,
        guide_mode="none",
    )
    assert big_res["prompt_bytes"] > cross_invoke.PROMPT_BUDGET_WARN_BYTES
    assert big_res["prompt_budget_warning"] is not None
    assert "--guide-mode ref" in big_res["prompt_budget_warning"]


def test_timeout_salvages_partial_stdout_into_receipt_and_bus(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _make_workspace(tmp_path)
    slow = _write_mock_cli(tmp_path, "slow", (
        "import sys, time\n"
        "sys.stdin.read()\n"
        "print('PARTIAL REASONING: found bug in line 42 before timeout', flush=True)\n"
        "print('still thinking...', file=sys.stderr, flush=True)\n"
        "time.sleep(60)\n"
    ))
    cross_invoke.register_adapter(
        root,
        cross_invoke.AdapterSpec(
            seat="slow-peer",
            driver="command",
            cmd_template=["{python}", str(slow)],
            model_family="openai",
            hosting="cloud",
            supports_write=False,
            enforceable_read_only=True,
        ),
    )
    monkeypatch.setenv("HZM_CALL_HEARTBEAT_SEC", "0.3")
    res = cross_invoke.invoke_seat(
        root,
        from_seat="neon",
        to_seat="slow-peer",
        repo_arg="priv-proj",
        prompt="Audit line 42",
        authorized_by="colin",
        timeout_sec=3,
        ignore_alloc=True,
    )
    assert res["status"] == "TIMEOUT"
    assert res["exit_code"] == 124
    assert "found bug in line 42" in (res["partial_output"] or "")
    assert "[PARTIAL OUTPUT BEFORE TIMEOUT]" in res["reply_text"]
    run_dir = Path(res["receipt_path"]).parent
    assert "found bug in line 42" in (run_dir / "stdout.log").read_text(encoding="utf-8")
    assert "still thinking..." in (run_dir / "stderr.log").read_text(encoding="utf-8")
    inbox = seat_bus.list_inbox(root, repo_arg="priv-proj", seat="neon", unread_only=True)
    assert any("found bug in line 42" in m["body"] for m in inbox["messages"])
    status = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))
    states = [h["state"] for h in status["history"]]
    assert states == ["queued", "started", "working", "timeout"]
    assert status["heartbeats"] >= 1
    assert "last_output_line" not in status and status["output_lines"] >= 2 and status["output_bytes"] > 0
    assert status["last_output_utc"] and status["error_kind"] == "timeout"
    assert status["receipt_status"] == "TIMEOUT" and status["timeout_sec"] == 3


def test_live_status_lifecycle_bus_note_and_runs_listing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _make_workspace(tmp_path)
    worker = _write_mock_cli(tmp_path, "worker", (
        "import sys, time\n"
        "sys.stdin.read()\n"
        "print('step 1 of 2', flush=True)\n"
        "time.sleep(1.2)\n"
        "print('WORK_DONE', flush=True)\n"
    ))
    cross_invoke.register_adapter(
        root,
        cross_invoke.AdapterSpec(seat="peer", driver="command", cmd_template=["{python}", str(worker)],
                                 model_family="openai", hosting="cloud", enforceable_read_only=True),
    )
    monkeypatch.setenv("HZM_CALL_HEARTBEAT_SEC", "0.3")
    seen: list[str] = []
    done = threading.Event()

    def _watch() -> None:
        runs = root / ".hzm" / "runs"
        while not done.is_set():
            for f in runs.glob("run_*/status.json") if runs.is_dir() else []:
                try:
                    st = json.loads(f.read_text(encoding="utf-8"))["state"]
                except (OSError, ValueError, KeyError):
                    continue
                if not seen or seen[-1] != st:
                    seen.append(st)
            time.sleep(0.05)

    watcher = threading.Thread(target=_watch, daemon=True)
    watcher.start()
    res = cross_invoke.invoke_seat(root, from_seat="neon", to_seat="peer", repo_arg="priv-proj",
                                   prompt="Do the thing", authorized_by="colin", timeout_sec=30, ignore_alloc=True)
    time.sleep(0.2)
    done.set()
    watcher.join(timeout=2)
    assert res["status"] == "COMPLETED" and res["reply_text"] == "step 1 of 2\nWORK_DONE"
    assert "working" in seen and seen[-1] == "done"
    run_dir = Path(res["receipt_path"]).parent
    status = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))
    assert [h["state"] for h in status["history"]] == ["queued", "started", "working", "done"]
    assert status["pid"] and status["exit_code"] == 0
    # Receipt stays backward compatible: same schema, no new required fields.
    assert res["schema_version"] == cross_invoke.RECEIPT_SCHEMA and "state" not in res
    # A short 'started' note is threaded between the request and the reply.
    thread = seat_bus.read_message_or_thread(root, repo_arg="priv-proj", msg_id=res["reply_msg_id"], thread=True)
    kinds = [m["kind"] for m in thread["messages"]]
    assert kinds == ["request", "system", "reply"]
    note = thread["messages"][1]
    assert res["run_id"] in note["body"] and "timeout=30s" in note["body"] and note["from_seat"] == "peer"

    rows = run_status.list_runs(root)
    assert rows[0]["run_id"] == res["run_id"] and rows[0]["state"] == "done"
    assert cross_invoke.main(["runs", "--root", str(root)]) == 0
    table = capsys.readouterr().out
    assert "done" in table and res["run_id"] in table and "neon->peer" in table
    assert cross_invoke.main(["runs", res["run_id"], "--root", str(root), "--json"]) == 0
    detail = json.loads(capsys.readouterr().out)
    assert detail["run"]["state"] == "done" and detail["status"]["history"][0]["state"] == "queued"
    assert cross_invoke.main(["runs", "--active", "--root", str(root)]) == 0
    assert "No cross-seat runs found." in capsys.readouterr().out


def test_runs_summary_handles_legacy_and_stale_runs(tmp_path: Path) -> None:
    root = _make_workspace(tmp_path)
    runs = root / ".hzm" / "runs"
    legacy = runs / "run_20261201T000000Z_neon_to_mira_aaaaaaaa"
    legacy.mkdir(parents=True)
    (legacy / "receipt.json").write_text(json.dumps({"status": "TIMEOUT", "from_seat": "neon", "to_seat": "mira",
                                                     "timeout_sec": 300, "elapsed_ms": 300500}), encoding="utf-8")
    stale = runs / "run_20261202T000000Z_neon_to_mira_bbbbbbbb"
    stale.mkdir()
    (stale / "status.json").write_text(json.dumps({"state": "working", "timeout_sec": 60,
                                                   "started_utc": "2026-12-02T00:00:00Z",
                                                   "heartbeat_utc": "2026-12-02T00:00:30Z"}), encoding="utf-8")
    rows = {r["run_id"]: r for r in run_status.list_runs(root)}
    assert rows[legacy.name]["state"] == "timeout" and rows[legacy.name]["elapsed_sec"] == 300.5
    assert rows[stale.name]["state"] == "stale" and not rows[stale.name]["active"]
    with pytest.raises(ValueError):
        run_status.read_status(root, "../escape")


def test_auto_guide_mode_incursion_depth_and_text_budget_warning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _make_workspace(tmp_path)
    mirror = root / "guides"
    subprocess.run(["git", "init", "-q", str(mirror)], check=True)
    (root / "pub" / "README.md").write_text("SECRET_GUIDE_BODY " * 60, encoding="utf-8")
    (root / "pub" / "USAGE.md").write_text("USAGE_GUIDE_BODY " * 30, encoding="utf-8")
    project_guide.sync(root, "pub-proj", "README.md", "USAGE.md", mirror)

    cross_invoke.register_adapter(
        root,
        cross_invoke.AdapterSpec(
            seat="disk-cli",
            driver="claude_cli",
            binary="/bin/claude",
            model="sonnet",
            model_family="anthropic",
            hosting="cloud",
        ),
    )
    cross_invoke.register_adapter(
        root,
        cross_invoke.AdapterSpec(
            seat="custom-cmd",
            driver="command",
            cmd_template=[sys.executable, "-c", "print('ok')"],
            model_family="openai",
            hosting="local",
            enforceable_read_only=True,
        ),
    )

    # Default guide_mode="auto": resolves to "ref" for LOCAL_DISK_DRIVERS, "inline" for command.
    disk_auto = cross_invoke.invoke_seat(
        root, from_seat="neon", to_seat="disk-cli", repo_arg="pub-proj", prompt="Check", dry_run=True
    )
    assert disk_auto["guide_mode"] == "ref"
    assert "SECRET_GUIDE_BODY" not in disk_auto["envelope_preview"]
    assert "project_guide_ref=pub-proj" in disk_auto["envelope_preview"]
    assert disk_auto["timeout_sec"] == 300
    assert disk_auto["incursion_depth"] is None

    cmd_auto = cross_invoke.invoke_seat(
        root, from_seat="neon", to_seat="custom-cmd", repo_arg="pub-proj", prompt="Check", dry_run=True
    )
    assert cmd_auto["guide_mode"] == "inline"
    assert "SECRET_GUIDE_BODY" in cmd_auto["envelope_preview"]

    # --depth D0/D1/D2/D3 profile calibration & explicit --timeout / --guide-mode overrides.
    d0 = cross_invoke.invoke_seat(
        root,
        from_seat="neon",
        to_seat="disk-cli",
        repo_arg="pub-proj",
        prompt="Pulse",
        incursion_depth="D0",
        dry_run=True,
    )
    assert d0["incursion_depth"] == "D0"
    assert d0["timeout_sec"] == 60
    assert d0["guide_mode"] == "none"
    assert d0["project_guide_sha256"] is None
    assert "incursion_depth=D0" in d0["envelope_preview"]

    d1 = cross_invoke.invoke_seat(
        root,
        from_seat="neon",
        to_seat="custom-cmd",
        repo_arg="pub-proj",
        prompt="Scoped slice",
        incursion_depth="d1",
        dry_run=True,
    )
    assert d1["incursion_depth"] == "D1"
    assert d1["timeout_sec"] == 120
    assert d1["guide_mode"] == "ref"

    d2_override = cross_invoke.invoke_seat(
        root,
        from_seat="neon",
        to_seat="disk-cli",
        repo_arg="pub-proj",
        prompt="Verify",
        incursion_depth="D2",
        timeout_sec=240,
        guide_mode="inline",
        dry_run=True,
    )
    assert d2_override["incursion_depth"] == "D2"
    assert d2_override["timeout_sec"] == 240
    assert d2_override["guide_mode"] == "inline"

    d3_cmd = cross_invoke.invoke_seat(
        root,
        from_seat="neon",
        to_seat="custom-cmd",
        repo_arg="pub-proj",
        prompt="Deep audit",
        incursion_depth="D3",
        dry_run=True,
    )
    assert d3_cmd["incursion_depth"] == "D3"
    assert d3_cmd["timeout_sec"] == 300
    assert d3_cmd["guide_mode"] == "inline"

    # CLI text _emit surfaces prompt_budget_warning clearly.
    rc = cross_invoke.main(
        [
            "--root",
            str(root),
            "invoke",
            "--from",
            "neon",
            "--to",
            "disk-cli",
            "--repo",
            "pub-proj",
            "--depth",
            "D1",
            "--prompt",
            "Z" * 17000,
            "--dry-run",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "[PROMPT BUDGET WARN]" in out
    assert "incursion=D1" in out


def test_large_prompt_posts_compact_bus_summary_and_full_local_prompt(tmp_path: Path) -> None:
    import hashlib

    root = _make_workspace(tmp_path)
    echo = _write_mock_cli(tmp_path, "echo_ok", "import sys; sys.stdin.read(); print('COMPACT_BUS_OK')\n")
    cross_invoke.register_adapter(
        root,
        cross_invoke.AdapterSpec(
            seat="local-worker",
            driver="command",
            cmd_template=["{python}", str(echo)],
            model_family="openai",
            hosting="local",
            enforceable_read_only=True,
        ),
    )
    cross_invoke.register_adapter(
        root,
        cross_invoke.AdapterSpec(seat="web-peer", driver="mailbox_bridge", hosting="manual"),
    )

    big_prompt = "HEAD_MARKER " + ("A" * 5000) + " TAIL_MARKER_ONLY_IN_PROMPT_TXT"
    expected_sha = hashlib.sha256(big_prompt.encode("utf-8")).hexdigest()

    # Private repo: compact bus message with prompt_sha256 + .hzm/runs/<run_id>/prompt.txt ref.
    res_priv = cross_invoke.invoke_seat(
        root,
        from_seat="neon",
        to_seat="local-worker",
        repo_arg="priv-proj",
        prompt=big_prompt,
        authorized_by="colin",
        incursion_depth="D1",
        ignore_alloc=True,
    )
    assert res_priv["status"] == "COMPLETED"
    assert res_priv["incursion_depth"] == "D1"
    assert res_priv["prompt_sha256"] == expected_sha
    prompt_txt = (Path(res_priv["receipt_path"]).parent / "prompt.txt").read_text(encoding="utf-8")
    assert "TAIL_MARKER_ONLY_IN_PROMPT_TXT" in prompt_txt

    bus_priv = seat_bus.read_message_or_thread(
        root, repo_arg="priv-proj", msg_id=res_priv["request_msg_id"]
    )["message"]
    assert len(bus_priv["body"]) < 2500
    assert "HEAD_MARKER" in bus_priv["body"]
    assert "TAIL_MARKER_ONLY_IN_PROMPT_TXT" not in bus_priv["body"]
    assert expected_sha in bus_priv["body"]
    expected_ref = f".hzm/runs/{res_priv['run_id']}/prompt.txt"
    assert expected_ref in bus_priv["refs"]
    assert bus_priv["anchors"]["artifact_sha256"] == expected_sha

    # Public repo: compact bus message omits .hzm/runs/<run_id>/prompt.txt ref.
    res_pub = cross_invoke.invoke_seat(
        root,
        from_seat="neon",
        to_seat="local-worker",
        repo_arg="pub-proj",
        prompt=big_prompt,
        authorized_by="colin",
        ignore_alloc=True,
    )
    bus_pub = seat_bus.read_message_or_thread(
        root, repo_arg="pub-proj", msg_id=res_pub["request_msg_id"]
    )["message"]
    assert len(bus_pub["body"]) < 2500
    assert expected_sha in bus_pub["body"]
    assert ".hzm/runs/" not in bus_pub["body"]
    assert not any(".hzm/runs/" in r for r in bus_pub["refs"])

    # Mailbox bridge retains full prompt in bus so copy-paste packet stays complete.
    res_web = cross_invoke.invoke_seat(
        root,
        from_seat="neon",
        to_seat="web-peer",
        repo_arg="priv-proj",
        prompt=big_prompt,
        authorized_by="colin",
    )
    bus_web = seat_bus.read_message_or_thread(
        root, repo_arg="priv-proj", msg_id=res_web["request_msg_id"]
    )["message"]
    assert "TAIL_MARKER_ONLY_IN_PROMPT_TXT" in bus_web["body"]


def test_lazy_adapter_probe_skips_wsl_and_caches_projects_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _make_workspace(tmp_path)

    def _forbid_wsl(*args, **kwargs):
        raise AssertionError("_probe_wsl_binary must not run for non-WSL seats")

    monkeypatch.setattr(cross_invoke, "_probe_wsl_binary", _forbid_wsl)
    monkeypatch.setattr(cross_invoke, "_find_binary", lambda names, extra=None: "/bin/mock-" + names[0])

    load_calls = 0
    real_load = cross_invoke.load_projects_index

    def _counting_load(r: Path):
        nonlocal load_calls
        load_calls += 1
        return real_load(r)

    monkeypatch.setattr(cross_invoke, "load_projects_index", _counting_load)

    dr = cross_invoke.invoke_seat(
        root,
        from_seat="neon",
        to_seat="claude",
        repo_arg="priv-proj",
        prompt="Audit read-only",
        role="auditor",
        mode="read-only",
        authorized_by="colin",
        dry_run=True,
    )
    assert dr["status"] == "DRY_RUN"
    assert dr["adapter"]["driver"] == "claude_cli"
    assert load_calls == 1


def test_seat_health_probe_recovery_allowlist_and_wake_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _make_workspace(tmp_path)
    monkeypatch.delenv("ANTIGRAVITY_LS_ADDRESS", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_CSRF_TOKEN", raising=False)
    assert cross_invoke._probe_loopback_http("https://evil.example/health") is False

    fake_discovered = {
        "neon": {"seat": "neon", "driver": "agy_cli", "binary": "/bin/agy", "available": True, "model_family": "google", "hosting": "cloud"},
        "mira": {"seat": "mira", "driver": "mailbox_bridge", "binary": None, "available": False, "model_family": "openai", "hosting": "manual"},
        "mira-wsl": {"seat": "mira-wsl", "driver": "wsl_codex_cli", "binary": "wsl", "available": True, "model_family": "openai", "hosting": "cloud"},
        "claude": {"seat": "claude", "driver": "mailbox_bridge", "binary": None, "available": False, "model_family": "anthropic", "hosting": "manual"},
        "local": {"seat": "local", "driver": "ollama_cli", "binary": "/bin/ollama", "available": True, "model_family": "local_oss", "hosting": "local"},
    }
    monkeypatch.setattr(
        cross_invoke,
        "auto_discover_adapters",
        lambda check_versions=False, include_wsl=False: dict(fake_discovered),
    )
    monkeypatch.setattr(cross_invoke, "_probe_loopback_http", lambda url, timeout=0.35: False)
    monkeypatch.setattr(
        cross_invoke,
        "_probe_wsl_binary",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("probe_seat_health must never spawn WSL by default")),
    )

    h = cross_invoke.probe_seat_health(root, include_services=True)
    assert h["schema_version"] == cross_invoke.HEALTH_SCHEMA
    assert h["seats"]["neon"]["state"] == "CLI_READY"
    assert h["seats"]["mira"]["state"] == "DEGRADED_FALLBACK"
    assert h["seats"]["mira"]["active_driver"] == "wsl_codex_cli"
    assert h["seats"]["claude"]["state"] == "OFFLINE"
    assert h["seats"]["claude"]["needs_human_recovery"] is True
    assert h["seats"]["local"]["auto_recoverable"] is True
    assert h["needs_human_count"] == 1

    # Unknown recovery target fails closed
    with pytest.raises(ValueError, match="Unknown recovery target"):
        cross_invoke.recover_local_service(root, "rm-rf-everything")

    # Allowlisted reprobe works cleanly
    rp = cross_invoke.recover_local_service(root, "reprobe")
    assert rp["ok"] is True

    # CLI health command emits readable summary
    rc = cross_invoke.main(["--root", str(root), "health"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Vendor Seat Wake" in out
    assert "DEGRADED_FALLBACK" in out

    # Wake walks fallback chain when primary fails -> succeeds via mailbox_bridge
    calls: list[str | None] = []

    def _fake_invoke(r: Path, **kw: object) -> dict[str, object]:
        drv = kw.get("driver_override")
        calls.append(drv if isinstance(drv, str) else None)
        if drv == "wsl_codex_cli":
            return {"status": "FAILED", "error": "auth expired", "driver": drv}
        return {"status": "QUEUED_MANUAL", "run_id": "wake-test-1", "driver": drv, "from_seat": "neon", "to_seat": "mira", "mode": "read-only", "depth": 0, "max_depth": 2}

    monkeypatch.setattr(cross_invoke, "invoke_seat", _fake_invoke)
    w = cross_invoke.wake_seat(
        root,
        from_seat="neon",
        to_seat="mira",
        repo_arg="priv-proj",
        prompt="Wake up and review",
        authorized_by="owner",
    )
    assert w["status"] == "QUEUED_MANUAL"
    assert calls == ["wsl_codex_cli", "mailbox_bridge"]
    assert len(w["wake_recovery_trace"]) == 1
    assert w["wake_recovery_trace"][0]["driver_failed"] == "wsl_codex_cli"


def test_cold_invoke_includes_hierarchical_agents_and_skips_warm_or_local_only(tmp_path: Path) -> None:
    root = _make_workspace(tmp_path)
    (root / "AGENTS.md").write_text("# Root Rules\n\nRoot invariants.\n", encoding="utf-8")
    (root / "priv" / "AGENTS.md").write_text("# Priv Rules\n\nLocal workflow.\n", encoding="utf-8")
    (root / "priv" / "src").mkdir()
    cross_invoke.register_adapter(root, cross_invoke.AdapterSpec(seat="mira", driver="mailbox_bridge"))

    # 1. Cold private invoke includes workspace-relative project_path, core_dirs, and top-down agents_hierarchy
    cold = cross_invoke.invoke_seat(
        root,
        from_seat="neon",
        to_seat="mira",
        repo_arg="priv-proj",
        prompt="Inspect src kernel",
        authorized_by="owner",
        dry_run=True,
    )
    env_cold = cold["envelope_preview"]
    assert "project_path=priv | core_dirs=src/" in env_cold
    assert "agents_hierarchy=AGENTS.md -> priv/AGENTS.md" in env_cold
    assert str(root) not in env_cold

    # 2. Warm resumed session omits cold-boot lines
    warm = cross_invoke.invoke_seat(
        root,
        from_seat="neon",
        to_seat="mira",
        repo_arg="priv-proj",
        prompt="Follow up",
        authorized_by="owner",
        session_id="sess-123",
        dry_run=True,
    )
    assert "agents_hierarchy=" not in warm["envelope_preview"]

    # 3. Prompt that already carries an [HZM COLD BOOT :: card is not duplicated
    prebooted = cross_invoke.invoke_seat(
        root,
        from_seat="neon",
        to_seat="mira",
        repo_arg="priv-proj",
        prompt="[HZM COLD BOOT :: priv-proj]\nAlready booted\n[END HZM COLD BOOT]\n\nCheck it",
        authorized_by="owner",
        dry_run=True,
    )
    assert "agents_hierarchy=" not in prebooted["envelope_preview"]

    # 4. local_only repo (even on a hosting='local' adapter) never injects directory/agents metadata
    cross_invoke.register_adapter(
        root,
        cross_invoke.AdapterSpec(
            seat="local", driver="ollama_cli", binary="/bin/ollama", model="qwen", hosting="local"
        ),
    )
    loc = cross_invoke.invoke_seat(
        root,
        from_seat="neon",
        to_seat="local",
        repo_arg="local-secret",
        prompt="Local check",
        authorized_by="owner",
        dry_run=True,
    )
    assert "agents_hierarchy=" not in loc["envelope_preview"]




# --- Regression tests for the Mira HOLD on live call status (2173d0b) ---

_FAKE_TOKEN = "gh" + "p_" + "Z" * 30  # Built at runtime so no scanner sees a literal token.


def _pid_alive(pid: int) -> bool:
    if os.name == "nt":
        import ctypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = ctypes.c_void_p
        handle = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = ctypes.c_ulong()
        try:
            k32.GetExitCodeProcess(ctypes.c_void_p(handle), ctypes.byref(code))
        finally:
            k32.CloseHandle(ctypes.c_void_p(handle))
        return code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:  # A reaped-later zombie counts as dead.
        with open(f"/proc/{pid}/stat", encoding="utf-8") as fh:
            return fh.read().split()[2] != "Z"
    except OSError:
        return True


def _register(root: Path, seat: str, script: Path) -> None:
    cross_invoke.register_adapter(
        root,
        cross_invoke.AdapterSpec(seat=seat, driver="command", cmd_template=["{python}", str(script)],
                                 model_family="openai", hosting="cloud", enforceable_read_only=True),
    )


def test_driver_output_is_redacted_in_status_and_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _make_workspace(tmp_path)
    leak = _write_mock_cli(tmp_path, "leak", (
        "import sys, time\n"
        "sys.stdin.read()\n"
        f"print('token {_FAKE_TOKEN} at C:/Users/someone/x', flush=True)\n"
        "time.sleep(1.0)\n"
        "print('OK', flush=True)\n"
    ))
    _register(root, "leaky", leak)
    monkeypatch.setenv("HZM_CALL_HEARTBEAT_SEC", "0.2")
    res = cross_invoke.invoke_seat(root, from_seat="neon", to_seat="leaky", repo_arg="priv-proj",
                                   prompt="go", authorized_by="colin", timeout_sec=30, ignore_alloc=True)
    run_dir = Path(res["receipt_path"]).parent
    raw = (run_dir / "status.json").read_text(encoding="utf-8")
    assert _FAKE_TOKEN not in raw and "C:/Users/someone" not in raw
    doc = json.loads(raw)
    assert doc["heartbeats"] >= 1 and doc["output_lines"] >= 1 and "last_output_line" not in doc
    # An older status.json written before redaction is still masked on display.
    status = json.loads(raw)
    status["state"] = "working"
    status["last_output_line"] = f"leak {_FAKE_TOKEN}"
    (run_dir / "status.json").write_text(json.dumps(status), encoding="utf-8")
    (run_dir / "receipt.json").unlink()
    row = run_status.summarize_run(run_dir)
    assert "last_output_line" not in row and _FAKE_TOKEN not in json.dumps(row)
    _row, detail = run_status.read_status(root, run_dir.name)
    assert detail is not None and "last_output_line" not in detail


def _grandchild_script(tmp_path: Path, pid_file: Path) -> Path:
    return _write_mock_cli(tmp_path, "tree", (
        "import subprocess, sys, time\n"
        "sys.stdin.read()\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
        f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
        "print('spawned', flush=True)\n"
        "time.sleep(120)\n"
    ))


def test_timeout_kills_and_verifies_whole_process_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _make_workspace(tmp_path)
    pid_file = tmp_path / "grandchild.pid"
    _register(root, "tree-peer", _grandchild_script(tmp_path, pid_file))
    monkeypatch.setenv("HZM_CALL_HEARTBEAT_SEC", "0.5")
    res = cross_invoke.invoke_seat(root, from_seat="neon", to_seat="tree-peer", repo_arg="priv-proj",
                                   prompt="go", authorized_by="colin", timeout_sec=4, ignore_alloc=True)
    assert res["status"] == "TIMEOUT"
    assert res["cleanup"]["ok"] is True
    # Verified only when the driver was contained from its first instruction (Windows job, no breakaway).
    assert res["cleanup"]["tree_verified"] is (os.name == "nt")
    grandchild = int(pid_file.read_text(encoding="utf-8"))
    deadline = time.monotonic() + 5
    while _pid_alive(grandchild) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not _pid_alive(grandchild)
    status = json.loads((Path(res["receipt_path"]).parent / "status.json").read_text(encoding="utf-8"))
    assert status["cleanup"]["ok"] is True and status["kill_scope"] in ("job", "pgid")


def test_cleanup_failure_is_recorded_in_status_and_receipt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _make_workspace(tmp_path)
    slow = _write_mock_cli(tmp_path, "slow2", "import sys, time\nsys.stdin.read()\ntime.sleep(30)\n")
    _register(root, "stuck", slow)
    real_kill = cross_invoke._ProcessGroup.kill

    def _denied(self: cross_invoke._ProcessGroup, wait_sec: float = 10.0) -> dict:
        real_kill(self, wait_sec)  # Still clean up the test's own process.
        return {"ok": False, "scope": "taskkill", "main_exited": True, "tree_verified": False,
                "detail": "taskkill exit 1: ERROR: Access is denied."}

    monkeypatch.setattr(cross_invoke._ProcessGroup, "kill", _denied)
    res = cross_invoke.invoke_seat(root, from_seat="neon", to_seat="stuck", repo_arg="priv-proj",
                                   prompt="go", authorized_by="colin", timeout_sec=2, ignore_alloc=True)
    assert res["cleanup"]["ok"] is False and "Access is denied" in res["cleanup"]["detail"]
    assert "Driver cleanup FAILED" in res["error"]
    status = json.loads((Path(res["receipt_path"]).parent / "status.json").read_text(encoding="utf-8"))
    assert status["state"] == "timeout" and status["cleanup"]["ok"] is False
    assert "error" not in status and status["error_kind"] == "timeout"
    assert set(status["cleanup"]) <= {"ok", "scope", "contained", "main_exited", "tree_verified"}


def test_interrupted_wait_kills_driver_and_writes_receipt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _make_workspace(tmp_path)
    pid_file = tmp_path / "grandchild2.pid"
    _register(root, "intr-peer", _grandchild_script(tmp_path, pid_file))
    real_popen = subprocess.Popen

    class _InterruptOnce(real_popen):  # type: ignore[misc, valid-type]
        fired = False

        def wait(self, timeout=None):
            if not _InterruptOnce.fired and timeout and timeout >= 60:
                deadline = time.monotonic() + 10
                while not pid_file.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                _InterruptOnce.fired = True
                raise KeyboardInterrupt
            return super().wait(timeout=timeout)

    monkeypatch.setattr(cross_invoke.subprocess, "Popen", _InterruptOnce)
    with pytest.raises(KeyboardInterrupt):
        cross_invoke.invoke_seat(root, from_seat="neon", to_seat="intr-peer", repo_arg="priv-proj",
                                 prompt="go", authorized_by="colin", timeout_sec=120, ignore_alloc=True)
    run_dir = next((root / ".hzm" / "runs").glob("run_*_neon_to_intr-peer_*"))
    receipt = json.loads((run_dir / "receipt.json").read_text(encoding="utf-8"))
    assert receipt["status"] == "FAILED" and receipt["exit_code"] == 130 and receipt["cleanup"]["ok"] is True
    status = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))
    assert status["state"] == "failed"
    assert not _pid_alive(int(pid_file.read_text(encoding="utf-8")))


def test_runs_command_honors_bind_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "cockpit").mkdir()
    root = _make_workspace(tmp_path / "cockpit")
    run = root / ".hzm" / "runs" / "run_20261218T000000Z_neon_to_mira_cccccccc"
    run.mkdir(parents=True)
    (run / "receipt.json").write_text(json.dumps({"status": "COMPLETED", "elapsed_ms": 10}), encoding="utf-8")
    binding = tmp_path / "binding.json"
    binding.write_text(json.dumps({"root": str(root)}), encoding="utf-8")
    monkeypatch.setattr(cross_invoke, "workspace_binding", lambda: binding)
    monkeypatch.delenv("HZM_ROOT", raising=False)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    assert cross_invoke.main(["runs", "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)["runs"]
    assert [r["run_id"] for r in rows] == [run.name]


def test_active_scan_is_not_crowded_out_and_staleness_uses_writer_interval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _make_workspace(tmp_path)
    runs = root / ".hzm" / "runs"
    now = run_status.utc_now_str()
    active = runs / "run_20261201T000000Z_claude_to_mira_acceeeee"
    active.mkdir(parents=True)
    (active / "status.json").write_text(json.dumps({
        "state": "working", "timeout_sec": 900, "started_utc": now, "heartbeat_utc": now, "heartbeat_sec": 30,
    }), encoding="utf-8")
    for i in range(61):
        d = runs / f"run_20261218T{i:06d}Z_neon_to_mira_d0e0{i:04d}"
        d.mkdir()
        (d / "receipt.json").write_text(json.dumps({"status": "COMPLETED", "elapsed_ms": 1}), encoding="utf-8")
    assert [r["run_id"] for r in run_status.list_runs(root, active_only=True)] == [active.name]
    # Writer beat every 600s; last beat 20 min ago is within 3 intervals, so not stale under a 0.3s reader.
    monkeypatch.setenv("HZM_CALL_HEARTBEAT_SEC", "0.3")
    slow_writer = runs / "run_20261101T000000Z_claude_to_mira_5108bea7"
    slow_writer.mkdir()
    (slow_writer / "status.json").write_text(json.dumps({
        "state": "working", "timeout_sec": 60, "started_utc": "2026-11-01T00:00:00Z",
        "heartbeat_utc": _utc_ago(1200), "heartbeat_sec": 600,
    }), encoding="utf-8")
    assert run_status.summarize_run(slow_writer)["state"] == "working"
    monkeypatch.setenv("HZM_CALL_HEARTBEAT_SEC", "3600")
    fast_writer = runs / "run_20261101T000001Z_claude_to_mira_fa57bea7"
    fast_writer.mkdir()
    (fast_writer / "status.json").write_text(json.dumps({
        "state": "working", "timeout_sec": 60, "started_utc": "2026-11-01T00:00:00Z",
        "heartbeat_utc": _utc_ago(120), "heartbeat_sec": 1,
    }), encoding="utf-8")
    assert run_status.summarize_run(fast_writer)["state"] == "stale"


def _utc_ago(seconds: int) -> str:
    from datetime import UTC, datetime, timedelta

    return (datetime.now(UTC) - timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def test_rejected_final_bus_message_still_writes_receipt_and_terminal_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _make_workspace(tmp_path)
    ok = _write_mock_cli(tmp_path, "ok2", "import sys; sys.stdin.read(); print('FINE')\n")
    _register(root, "peer2", ok)
    real_send = seat_bus.send_message

    def _reject_reply(*args, **kwargs):
        if kwargs.get("kind") in ("reply", "audit_verdict", "escalation"):
            raise ValueError("Refusing to write record containing secret token.")
        return real_send(*args, **kwargs)

    monkeypatch.setattr(cross_invoke.seat_bus, "send_message", _reject_reply)
    res = cross_invoke.invoke_seat(root, from_seat="neon", to_seat="peer2", repo_arg="priv-proj",
                                   prompt="go", authorized_by="colin", timeout_sec=30, ignore_alloc=True)
    assert res["status"] == "COMPLETED" and res["reply_msg_id"] is None
    # Fixed template by exception type: the rejection reason text is never echoed.
    assert res["bus_error"] and "secret token" not in res["bus_error"]
    run_dir = Path(res["receipt_path"]).parent
    assert json.loads((run_dir / "receipt.json").read_text(encoding="utf-8"))["bus_error"]
    status = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))
    assert status["state"] == "done" and status["bus_rejected"] is True and "bus_error" not in status


def test_dry_run_wake_with_recover_never_starts_local_services(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _make_workspace(tmp_path)

    def _forbidden(*args, **kwargs):
        raise AssertionError("recover_local_service must not run during a dry-run wake")

    monkeypatch.setattr(cross_invoke, "recover_local_service", _forbidden)
    monkeypatch.setattr(cross_invoke, "probe_seat_health", lambda r, include_services=True: {
        "seats": {"local": {"auto_recoverable": True, "ready_drivers": ["ollama_cli"], "state": "DOWN",
                            "human_recovery_hint": "start ollama"}},
    })
    seen: dict[str, object] = {}

    def _fake_invoke(r: Path, **kw: object) -> dict[str, object]:
        seen.update(kw)
        return {"status": "DRY_RUN", "run_id": "wake-dry-1"}

    monkeypatch.setattr(cross_invoke, "invoke_seat", _fake_invoke)
    w = cross_invoke.wake_seat(root, from_seat="neon", to_seat="local", repo_arg="priv-proj",
                               prompt="ping", recover=True, dry_run=True)
    assert w["status"] == "DRY_RUN" and seen["dry_run"] is True
    assert w["wake_recovery_trace"] == [{"target": "ollama", "action": "skipped", "reason": "dry_run"}]


# --- Regression tests for the second Mira HOLD on live call status ---


def test_heartbeat_redacts_json_escaped_paths_and_errors_before_truncation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _make_workspace(tmp_path)
    script = _write_mock_cli(tmp_path, "escaped", (
        "import json, sys, time\n"
        "sys.stdin.read()\n"
        "print(json.dumps({'cwd': 'C:\\\\Users\\\\bobsecret\\\\proj'}), flush=True)\n"
        "time.sleep(1.0)\n"
        "sys.stderr.write('C:\\\\Users\\\\bobsecret\\\\' + 'y' * 290)\n"
        "sys.exit(1)\n"
    ))
    _register(root, "esc-peer", script)
    monkeypatch.setenv("HZM_CALL_HEARTBEAT_SEC", "0.2")
    res = cross_invoke.invoke_seat(root, from_seat="neon", to_seat="esc-peer", repo_arg="priv-proj",
                                   prompt="go", authorized_by="colin", timeout_sec=30, ignore_alloc=True)
    assert res["status"] == "FAILED"
    run_dir = Path(res["receipt_path"]).parent
    status_raw = (run_dir / "status.json").read_text(encoding="utf-8")
    assert "bobsecret" not in status_raw
    assert json.loads(status_raw)["heartbeats"] >= 1
    # Detail mode returns the whole status, sanitized.
    raw = json.loads(status_raw)
    raw["extra"] = {"nested": ["C:\\Users\\bobsecret\\deep", "/home/bobsecret/x"]}
    (run_dir / "status.json").write_text(json.dumps(raw), encoding="utf-8")
    assert cross_invoke.main(["runs", res["run_id"], "--root", str(root), "--json"]) == 0
    out = capsys.readouterr().out
    assert "bobsecret" not in out and "extra" not in out


def _child_pid_script(tmp_path: Path, pid_file: Path) -> list[str]:
    script = _write_mock_cli(tmp_path, "early_child", (
        "import subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
        f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
        "time.sleep(120)\n"
    ))
    return [sys.executable, str(script)]


def _wait_for(path: Path, seconds: float = 15.0) -> int:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if path.exists() and path.read_text(encoding="utf-8").strip():
            return int(path.read_text(encoding="utf-8"))
        time.sleep(0.05)
    raise AssertionError("child pid never written")


@pytest.mark.skipif(os.name != "nt", reason="Job Object containment is Windows-only")
def test_child_spawned_at_startup_is_inside_the_job(tmp_path: Path) -> None:
    import ctypes

    pid_file = tmp_path / "early.pid"
    proc, group = cross_invoke._start_contained(_child_pid_script(tmp_path, pid_file),
                                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                                stderr=subprocess.DEVNULL)
    try:
        child = _wait_for(pid_file)
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = ctypes.c_void_p
        handle = k32.OpenProcess(0x1000, False, child)
        assert handle
        in_job = ctypes.c_int(0)
        try:
            assert k32.IsProcessInJob(ctypes.c_void_p(handle), ctypes.c_void_p(group._job), ctypes.byref(in_job))
        finally:
            k32.CloseHandle(ctypes.c_void_p(handle))
        assert in_job.value == 1, "a child spawned at startup escaped the job"
        result = group.kill()
        assert result["ok"] and result["tree_verified"] and result["contained"]
        assert not _pid_alive(child)
    finally:
        group.close()
        if proc.poll() is None:
            proc.kill()


@pytest.mark.skipif(os.name == "nt", reason="Windows uncontained path is covered by the job-attach-failure test")
def test_uncontained_tree_is_never_reported_verified(tmp_path: Path) -> None:
    pid_file = tmp_path / "unc.pid"
    _proc, group = cross_invoke._start_contained(_child_pid_script(tmp_path, pid_file),
                                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                                stderr=subprocess.DEVNULL)
    try:
        _wait_for(pid_file)
        result = group.kill()
        assert result["tree_verified"] is False and result["contained"] is False
        assert "not verif" in result["detail"]
    finally:
        group.close()
        child = int(pid_file.read_text(encoding="utf-8"))
        if _pid_alive(child):
            os.kill(child, 9)


@pytest.mark.skipif(os.name != "nt", reason="Job Object fallback is Windows-only")
def test_job_attach_failure_falls_back_unverified(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cross_invoke._ProcessGroup, "_attach_job", staticmethod(lambda proc: None))
    pid_file = tmp_path / "fallback.pid"
    _proc, group = cross_invoke._start_contained(_child_pid_script(tmp_path, pid_file),
                                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                                stderr=subprocess.DEVNULL)
    try:
        assert group.scope == "taskkill" and not group.contained
        child = _wait_for(pid_file)  # The suspended driver was still resumed.
        result = group.kill()
        assert result["tree_verified"] is False and result["contained"] is False
        assert "not verifiable" in result["detail"]
    finally:
        group.close()
        if _pid_alive(child):
            os.kill(child, 9)


# --- Regression tests for the third Mira HOLD (structural fixes) ---

_TAIL_TOKEN = "gh" + "p_" + "A" * 20 + "TAILSECRET"  # Distinctive tail survives a truncate-first cut.


def test_token_in_channel_never_reaches_status_json(tmp_path: Path) -> None:
    run_dir = tmp_path / "run_x"
    tracker = run_status.RunTracker(run_dir, {"run_id": "run_x", "channel": _TAIL_TOKEN.lower(),
                                              "unknown_field": "C:\\Users\\bobsecret\\x"})
    tracker.set("queued")
    tracker.set("done", exit_code=0)
    raw = (run_dir / "status.json").read_text(encoding="utf-8")
    assert "tailsecret" not in raw.lower() and "bobsecret" not in raw and "unknown_field" not in raw
    assert json.loads(raw)["state"] == "done"


def test_status_writer_fails_closed_when_redaction_cannot_clear_a_field(tmp_path: Path, monkeypatch) -> None:
    # Simulate a gap in a typed check: the final gate must still withhold the document.
    monkeypatch.setitem(run_status._FIELD_CHECKS, "channel", lambda v: v)
    path = tmp_path / "status.json"
    run_status.write_status(path, {"state": "working", "channel": "C:\\Users\\bobsecret\\x"})
    doc = json.loads(path.read_text(encoding="utf-8"))
    assert doc == {"schema_version": run_status.STATUS_SCHEMA, "state": "working", "withheld": "forbidden_text"}


def test_http_error_body_is_redacted_before_the_800_char_cut(monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    import urllib.error

    body = ("x" * 779 + " " + _TAIL_TOKEN).encode("utf-8")  # The head-800 cut lands inside the token.

    class _Opener:
        def open(self, req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 500, "boom", {}, io.BytesIO(body))

    monkeypatch.setattr(cross_invoke.urllib.request, "build_opener", lambda *a: _Opener())
    spec = cross_invoke.AdapterSpec(seat="api", driver="openai_compat_api", base_url="http://127.0.0.1:9/v1",
                                    model="m", hosting="local", model_family="openai")
    with pytest.raises(RuntimeError) as exc:
        cross_invoke._dispatch_openai_compat_api("hi", spec, 5)
    assert "AAAAAAAAAA" not in str(exc.value) and "ghp_" not in str(exc.value)


def test_cli_error_is_redacted_before_the_1200_char_cut(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _make_workspace(tmp_path)
    script = _write_mock_cli(tmp_path, "tailtok", (
        "import sys\n"
        "sys.stdin.read()\n"
        f"sys.stderr.write({_TAIL_TOKEN!r} + 'y' * 1190)\n"
        "sys.exit(2)\n"
    ))
    _register(root, "tail-peer", script)
    res = cross_invoke.invoke_seat(root, from_seat="neon", to_seat="tail-peer", repo_arg="priv-proj",
                                   prompt="go", authorized_by="colin", timeout_sec=30, ignore_alloc=True)
    assert res["status"] == "FAILED"
    assert "TAILSECRET" not in res["error"]
    run_dir = Path(res["receipt_path"]).parent
    assert "TAILSECRET" not in (run_dir / "receipt.json").read_text(encoding="utf-8")
    inbox = seat_bus.list_inbox(root, repo_arg="priv-proj", seat="neon", unread_only=True)
    assert inbox["messages"] and not any("TAILSECRET" in m["body"] for m in inbox["messages"])
    status = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))
    assert status["error_kind"] == "driver_exit"


@pytest.mark.skipif(os.name != "nt", reason="Job Object handles are Windows-only")
def test_job_handle_closed_when_resume_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    closed: list[bool] = []
    real_close = cross_invoke._ProcessGroup.close

    def _close(self):
        closed.append(self._job is not None)
        real_close(self)

    def _fail(proc):
        raise OSError("resume denied")

    monkeypatch.setattr(cross_invoke._ProcessGroup, "close", _close)
    monkeypatch.setattr(cross_invoke._ProcessGroup, "_resume", staticmethod(_fail))
    with pytest.raises(OSError, match="resume denied"):
        cross_invoke._start_contained([sys.executable, "-c", "pass"], stdin=subprocess.DEVNULL,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    assert closed == [True]
