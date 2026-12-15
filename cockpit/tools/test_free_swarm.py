"""Offline unit tests for cockpit/tools/free_swarm.py (zero live network calls)."""

from __future__ import annotations

import io
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Self
from unittest import mock

import pytest

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import cross_invoke
import free_swarm


class _FakeHTTPResp:
    def __init__(self, payload: dict, status: int = 200) -> None:
        self._raw = json.dumps(payload).encode("utf-8")
        self.status = status

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> bool:
        return False


def _dirs(tmp_path: Path) -> tuple[Path, Path, Path]:
    root = tmp_path / "workspace"
    root.mkdir()
    vault = tmp_path / "vault"
    state = tmp_path / "state"
    return root, vault, state


def test_vault_rejects_workspace_and_git_repo(tmp_path: Path) -> None:
    root, _, _ = _dirs(tmp_path)
    with pytest.raises(ValueError, match="HZM_ROOT"):
        free_swarm.resolve_vault_dir(root, str(root / "auth"))

    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    with pytest.raises(ValueError, match="git repository"):
        free_swarm.resolve_vault_dir(root, str(repo / "auth"))


def test_add_key_and_cross_invoke_vault_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root, vault, _ = _dirs(tmp_path)
    secret_key = "gsk_test_secret_value_1234567890"
    monkeypatch.setenv("GROQ_API_KEY", secret_key)
    monkeypatch.setenv("HZM_AUTH_DIR", str(vault))

    rc = free_swarm.main(["--root", str(root), "--vault", str(vault), "add-key", "--vendor", "groq", "--from-env", "--json"])
    assert rc == 0
    out = capsys.readouterr().out
    assert secret_key not in out
    assert json.loads(out)["vendor"] == "groq"

    # Unset env var and prove BOTH free_swarm and cross_invoke still read the locked vault!
    monkeypatch.delenv("GROQ_API_KEY")
    assert cross_invoke._resolve_api_key("GROQ_API_KEY") == secret_key

    with mock.patch.object(free_swarm, "_ollama_installed_models", return_value=[]):
        rc = free_swarm.main(["--root", str(root), "--vault", str(vault), "probe", "--json"])
    assert rc == 0
    probe_out = capsys.readouterr().out
    assert secret_key not in probe_out
    data = json.loads(probe_out)
    assert "groq" in data["armed_vendors"]


def test_privacy_firewall_blocks_cloud_leaks_and_enforces_local_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, vault, _ = _dirs(tmp_path)
    vault.mkdir()
    (vault / "blocklist.txt").write_text("ultra_private_tag\n", encoding="utf-8")
    monkeypatch.setenv("GROQ_API_KEY", "gsk_fake_key_999999999999999999999")

    with pytest.raises(ValueError, match="hardcoded personal user path"):
        free_swarm.check_cloud_safe_text([r"file C:\\Users\\bob\\secret.txt"], vault=vault)
    with pytest.raises(ValueError, match="secret token"):
        free_swarm.check_cloud_safe_text(["key nvapi-1234567890abcdefghijklmno"], vault=vault)
    with pytest.raises(ValueError, match="operator blocklist"):
        free_swarm.check_cloud_safe_text(["do not leak ULTRA_PRIVATE_TAG"], vault=vault)

    # local_only MUST exclude Groq even when Groq is armed, returning only Ollama
    with mock.patch.object(free_swarm, "_ollama_installed_models", return_value=["qwen2.5-coder:14b"]):
        pool = free_swarm.resolve_armed_pool(vault, privacy="local_only")
    assert [rv.spec.vendor_id for rv in pool] == ["ollama"]


def test_extract_code_block_and_no_redirect() -> None:
    raw = "Here is the code:\n```python\ndef add(a, b):\n    return a + b\n```\nDone!"
    assert free_swarm.extract_code_block(raw) == "def add(a, b):\n    return a + b\n"

    handler = free_swarm._NoRedirectHandler()
    req = urllib.request.Request("https://api.groq.com/openai/v1/chat/completions", method="POST")
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        handler.redirect_request(req, io.BytesIO(b""), 302, "Found", {}, "https://evil.example/steal")
    assert excinfo.value.code == 302
    assert "evil.example" not in str(excinfo.value)


def test_fanout_429_failover_and_verify_retry_on_alternate_vendor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root, vault, state = _dirs(tmp_path)
    monkeypatch.setenv("GROQ_API_KEY", "gsk_dummy_111111111111111111111111")
    monkeypatch.setenv("CEREBRAS_API_KEY", "csk_dummy_222222222222222222222222")

    out_dir = tmp_path / "out"
    spec_file = tmp_path / "tasks.json"
    spec_file.write_text(
        json.dumps(
            {
                "privacy": "public_safe",
                "tasks": [
                    {
                        "id": "rate_limit_hop",
                        "role": "fast",
                        "prompt": "Write a valid python module returning 42.",
                        "output_file": "ok_after_429.py",
                        "extract_code": True,
                        "verify_cmd": [sys.executable, "-m", "py_compile", "{output_file}"],
                    },
                    {
                        "id": "syntax_retry",
                        "role": "coder",
                        "prompt": "Write a valid python function square(x).",
                        "output_file": "fixed_after_verify.py",
                        "extract_code": True,
                        "verify_cmd": [sys.executable, "-m", "py_compile", "{output_file}"],
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    calls: list[tuple[str, str]] = []

    def fake_open(req: urllib.request.Request, timeout: int = 90) -> _FakeHTTPResp:
        url = req.full_url
        body = json.loads((req.data or b"{}").decode("utf-8"))
        user_msg = body["messages"][-1]["content"]
        vendor = "groq" if "groq.com" in url else "cerebras"
        calls.append((vendor, user_msg[:30]))

        # Task 1: Groq returns HTTP 429 -> must failover seamlessly to Cerebras!
        if "returning 42" in user_msg and vendor == "groq":
            raise urllib.error.HTTPError(
                url, 429, "Too Many Requests", {"Retry-After": "60"}, io.BytesIO(b'{"error":"rate_limit"}')
            )
        if "returning 42" in user_msg:
            return _FakeHTTPResp(
                {
                    "model": "gpt-oss-120b",
                    "choices": [{"message": {"content": "```python\nVALUE = 42\n```"}}],
                    "usage": {"total_tokens": 25},
                }
            )

        # Task 2: First draft has broken Python syntax -> verify_cmd fails -> retry returns valid code!
        if "failed verification" not in user_msg:
            return _FakeHTTPResp(
                {
                    "model": "qwen-3.8-27b",
                    "choices": [{"message": {"content": "```python\ndef square(x)\n    return x * x\n```"}}],
                    "usage": {"total_tokens": 20},
                }
            )
        return _FakeHTTPResp(
            {
                "model": "qwen-3.8-27b",
                "choices": [{"message": {"content": "```python\ndef square(x: int) -> int:\n    return x * x\n```"}}],
                "usage": {"total_tokens": 30},
            }
        )

    fake_opener = mock.MagicMock()
    fake_opener.open.side_effect = fake_open

    with (
        mock.patch.object(free_swarm, "_ollama_installed_models", return_value=[]),
        mock.patch.object(free_swarm, "_http_opener", return_value=fake_opener),
    ):
        rc = free_swarm.main(
            [
                "--root",
                str(root),
                "--vault",
                str(vault),
                "--state-dir",
                str(state),
                "fanout",
                "--spec",
                str(spec_file),
                "--out-dir",
                str(out_dir),
                "--workers",
                "1",
                "--order",
                "groq,cerebras",
                "--max-retries",
                "1",
                "--json",
            ]
        )
    assert rc == 0
    report = json.loads(capsys.readouterr().out)
    assert report["completed"] == 2
    assert report["failed"] == 0
    assert (out_dir / "ok_after_429.py").read_text(encoding="utf-8").strip() == "VALUE = 42"
    assert "def square(x: int) -> int:" in (out_dir / "fixed_after_verify.py").read_text(encoding="utf-8")
    assert (out_dir / "swarm_report.json").is_file()
    assert (state / "usage.jsonl").is_file()


def test_fanout_rejects_path_traversal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, vault, state = _dirs(tmp_path)
    monkeypatch.setenv("GROQ_API_KEY", "gsk_dummy_111111111111111111111111")
    spec_file = tmp_path / "bad.json"
    spec_file.write_text(
        json.dumps({"tasks": [{"id": "escape", "prompt": "hi", "output_file": "../escape.py"}]}),
        encoding="utf-8",
    )
    with mock.patch.object(free_swarm, "_ollama_installed_models", return_value=[]):
        rc = free_swarm.main(
            [
                "--root",
                str(root),
                "--vault",
                str(vault),
                "--state-dir",
                str(state),
                "fanout",
                "--spec",
                str(spec_file),
                "--out-dir",
                str(tmp_path / "out"),
            ]
        )
    assert rc == 2


def test_extract_ratelimit_headers_normalizes_and_ignores_secrets() -> None:
    groq_hdrs = {
        "x-ratelimit-limit-requests": "14400",
        "x-ratelimit-remaining-requests": "14388",
        "x-ratelimit-reset-requests": "1m12s",
        "x-ratelimit-limit-tokens": "6000",
        "x-ratelimit-remaining-tokens": "5400",
        "Authorization": "Bearer secret_never_copy",
        "Set-Cookie": "sid=secret_cookie",
    }
    rl = free_swarm.extract_ratelimit_headers(groq_hdrs)
    assert rl == {
        "limit_requests": 14400,
        "remaining_requests": 14388,
        "reset_requests": "1m12s",
        "limit_tokens": 6000,
        "remaining_tokens": 5400,
    }
    assert "secret_never_copy" not in json.dumps(rl)
    assert "secret_cookie" not in json.dumps(rl)

    cerebras_hdrs = {
        "x-ratelimit-limit-requests-day": "14400",
        "x-ratelimit-remaining-requests-day": "14000",
        "x-ratelimit-limit-requests": "30",
        "x-ratelimit-remaining-requests": "29",
        "Retry-After": "12",
    }
    crl = free_swarm.extract_ratelimit_headers(cerebras_hdrs)
    assert crl["limit_requests"] == 14400
    assert crl["remaining_requests"] == 14000
    assert crl["retry_after"] == "12"


def test_community_compute_node_lifecycle_and_privacy_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root, vault, _state = _dirs(tmp_path)
    monkeypatch.setenv("DONOR_NODE_TOKEN", "donor_secret_token_do_not_leak_999")

    # Refuse plaintext http:// on public host
    rc_bad = free_swarm.main(
        [
            "--root",
            str(root),
            "--vault",
            str(vault),
            "add-node",
            "--id",
            "bad-http",
            "--url",
            "http://donor.example.org/v1",
            "--model",
            "qwen2.5-coder:32b",
            "--no-key",
        ]
    )
    assert rc_bad == 2
    assert "https:// TLS" in capsys.readouterr().err

    # Add valid HTTPS contributed compute node
    rc_add = free_swarm.main(
        [
            "--root",
            str(root),
            "--vault",
            str(vault),
            "add-node",
            "--id",
            "donor-h100",
            "--url",
            "https://donor.example.org/v1",
            "--model",
            "Qwen/Qwen2.5-Coder-32B-Instruct",
            "--label",
            "Donor H100",
            "--from-env",
            "DONOR_NODE_TOKEN",
            "--json",
        ]
    )
    assert rc_add == 0
    add_out = capsys.readouterr().out
    assert "donor_secret_token_do_not_leak_999" not in add_out
    assert json.loads(add_out)["node_id"] == "donor-h100"

    # List nodes (zero secret leakage)
    rc_ls = free_swarm.main(["--root", str(root), "--vault", str(vault), "nodes", "--json"])
    assert rc_ls == 0
    ls_out = capsys.readouterr().out
    assert "donor_secret_token_do_not_leak_999" not in ls_out
    assert json.loads(ls_out)["count"] == 1

    # Included in public_safe pool, strictly EXCLUDED from local_only pool!
    with mock.patch.object(free_swarm, "_ollama_installed_models", return_value=[]):
        pub_pool = free_swarm.resolve_armed_pool(vault, privacy="public_safe")
        loc_pool = free_swarm.resolve_armed_pool(vault, privacy="local_only")
    assert any(rv.spec.vendor_id == "donor-h100" for rv in pub_pool)
    assert not any(rv.spec.vendor_id == "donor-h100" for rv in loc_pool)

    # Remove node cleanly
    rc_rm = free_swarm.main(["--root", str(root), "--vault", str(vault), "remove-node", "--id", "donor-h100", "--json"])
    assert rc_rm == 0
    assert json.loads(capsys.readouterr().out)["status"] == "REMOVED"
    assert free_swarm.load_community_nodes(vault) == {}
