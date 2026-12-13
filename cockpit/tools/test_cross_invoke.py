"""Unit and mock-CLI integration tests for tools/cross_invoke.py (zero live tokens)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import cross_invoke
import pytest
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

    a_cmd, _ = cross_invoke.build_driver_command(
        cross_invoke.AdapterSpec(seat="neon", driver="agy_cli", binary="/bin/agy", effort="high"),
        cwd=cwd,
        mode="read-only",
        prompt_file=pf,
        output_file=of,
    )
    assert "--mode" in a_cmd and "plan" in a_cmd and "--sandbox" in a_cmd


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
    assert [m["kind"] for m in thread["messages"]] == ["audit_request", "audit_verdict"]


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
