"""Tests for cockpit/tools/publish_gate.py (offline, zero live network calls)."""

from __future__ import annotations

import base64
import hashlib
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

import publish_gate


class _FakeResponse:
    def __init__(self, payload: dict, status: int = 201) -> None:
        self._raw = json.dumps(payload).encode("utf-8")
        self.status = status

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> bool:
        return False


def _setup_dirs(tmp_path: Path) -> tuple[Path, Path, Path]:
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "audit_lane").mkdir()
    vault = tmp_path / "external_vault"
    state = tmp_path / "publish_state"
    return root, vault, state


def test_vault_rejects_inside_workspace_or_git_repo(tmp_path: Path) -> None:
    root, _, _ = _setup_dirs(tmp_path)
    with pytest.raises(ValueError, match="HZM_ROOT"):
        publish_gate.resolve_vault_dir(root, str(root / "secrets"))

    git_repo = tmp_path / "some_repo"
    (git_repo / ".git").mkdir(parents=True)
    with pytest.raises(ValueError, match="git repository"):
        publish_gate.resolve_vault_dir(root, str(git_repo / "auth"))


def test_init_vault_preserves_existing_secrets(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root, vault, _ = _setup_dirs(tmp_path)
    vault.mkdir()
    secret_file = vault / "x.json"
    secret_file.write_text('{"api_key":"KEEP_ME"}\n', encoding="utf-8")

    rc = publish_gate.main(["--root", str(root), "--vault", str(vault), "init-vault", "--json"])
    assert rc == 0
    report = json.loads(capsys.readouterr().out)
    assert "x.template.json" in report["created_templates"]
    assert "google.template.json" in report["created_templates"]
    assert "README.txt" in report["created_templates"]
    assert json.loads(secret_file.read_text(encoding="utf-8"))["api_key"] == "KEEP_ME"


def test_oauth1_signature_and_redaction() -> None:
    # RFC 5849 Section 3.4.1.1 / Twitter classic deterministic vector check
    header = publish_gate.build_oauth1_header(
        method="POST",
        url="https://api.x.com/2/tweets",
        api_key="test_consumer_key",
        api_secret="test_consumer_secret",
        access_token="test_access_token",
        access_token_secret="test_access_secret",
        nonce="fixednonce123",
        timestamp="1700000000",
    )
    assert header.startswith("OAuth ")
    assert 'oauth_signature_method="HMAC-SHA1"' in header
    assert 'oauth_version="1.0"' in header
    assert 'oauth_signature="' in header

    # Deterministic repeat check
    header2 = publish_gate.build_oauth1_header(
        method="POST",
        url="https://api.x.com/2/tweets",
        api_key="test_consumer_key",
        api_secret="test_consumer_secret",
        access_token="test_access_token",
        access_token_secret="test_access_secret",
        nonce="fixednonce123",
        timestamp="1700000000",
    )
    assert header == header2

    redacted = publish_gate.redact_auth_header(header)
    for sensitive in ("test_consumer_key", "test_access_token", "fixednonce123"):
        assert sensitive not in redacted
    assert 'oauth_signature="<redacted>"' in redacted


def test_pkce_and_google_client_json_parsing() -> None:
    ver, challenge = publish_gate.build_pkce_pair("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk")
    expected = base64.urlsafe_b64encode(hashlib.sha256(ver.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    assert challenge == expected

    cid, csec = publish_gate.parse_google_client_secret(
        {"installed": {"client_id": "abc.apps.googleusercontent.com", "client_secret": "sec123"}}
    )
    assert (cid, csec) == ("abc.apps.googleusercontent.com", "sec123")


def test_x_weighted_length_counts_urls_as_23_chars() -> None:
    long_url = "https://doi.org/10.5281/zenodo.25236815/super/long/path/that/exceeds/fifty/characters"
    text = f"New note: {long_url}"
    assert publish_gate.x_weighted_length(text) == len("New note: ") + 23


def test_stage_blocks_leaks_blocklist_and_overlong_x(tmp_path: Path) -> None:
    root, vault, _ = _setup_dirs(tmp_path)
    vault.mkdir()
    (vault / "blocklist.txt").write_text("# private terms\nsecret_codename\n", encoding="utf-8")

    # Hardcoded user path (including JSON-escaped backslashes)
    with pytest.raises(ValueError, match="hardcoded personal user path"):
        publish_gate.check_publish_safe_text([r"see C:\\Users\\alice\\notes.txt"], vault=vault)

    # Secret tokens (caught by hzm_paths and EXTRA_SECRET_PATTERNS)
    with pytest.raises(ValueError, match="secret token"):
        publish_gate.check_publish_safe_text(["token sk-ant-1234567890abcdef123456"], vault=vault)
    with pytest.raises(ValueError, match="X bearer token"):
        publish_gate.check_publish_safe_text(
            ["AAAAAAAAAAAAAAAAAAAAABearerSecretToken1234567890"], vault=vault
        )

    # Operator blocklist
    with pytest.raises(ValueError, match="operator blocklist"):
        publish_gate.check_publish_safe_text(["leaking SECRET_CODENAME publicly"], vault=vault)

    # Overlong X post rejected by CLI
    rc = publish_gate.main(
        [
            "--root",
            str(root),
            "--vault",
            str(vault),
            "stage",
            "--domain",
            "x",
            "--seat",
            "neon",
            "--text",
            "a" * 281,
        ]
    )
    assert rc == 2


def test_human_approver_rejects_ai_seats() -> None:
    for bad in ("neon", "Mira", "claude", "claude-sonnet", "codex", "ai", "bot", "system", ""):
        with pytest.raises(ValueError):
            publish_gate.validate_human_approver(bad)
    assert publish_gate.validate_human_approver("Owner Name") == "Owner Name"


def test_no_redirect_handler_fails_closed() -> None:
    handler = publish_gate._NoRedirectHandler()
    req = urllib.request.Request("https://api.x.com/2/tweets", method="POST")
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        handler.redirect_request(req, io.BytesIO(b""), 302, "Found", {}, "https://evil.example/steal")
    assert excinfo.value.code == 302
    assert "evil.example" not in str(excinfo.value)


def test_stage_dry_run_publish_idempotency_and_tamper_detection(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root, vault, state = _setup_dirs(tmp_path)
    vault.mkdir()
    x_secret_marker = "SUPER_SECRET_API_KEY_98765"
    (vault / "x.json").write_text(
        json.dumps(
            {
                "api_key": x_secret_marker,
                "api_secret": "SUPER_SECRET_API_SECRET_54321",
                "access_token": "SUPER_SECRET_ACCESS_TOKEN_11111",
                "access_token_secret": "SUPER_SECRET_ACCESS_SECRET_22222",
            }
        ),
        encoding="utf-8",
    )

    # 1. Stage packet
    rc = publish_gate.main(
        [
            "--root",
            str(root),
            "--vault",
            str(vault),
            "--state-dir",
            str(state),
            "stage",
            "--domain",
            "x",
            "--seat",
            "neon",
            "--text",
            "Open science update https://doi.org/10.5281/zenodo.25236815",
            "--reply-to",
            "1900000000000000001",
            "--json",
        ]
    )
    assert rc == 0
    pkt = json.loads(capsys.readouterr().out)
    pid = pkt["packet_id"]
    hshort = pkt["approval_hash_short"]

    # 2. Reject AI seat approver
    rc = publish_gate.main(
        [
            "--root",
            str(root),
            "--vault",
            str(vault),
            "--state-dir",
            str(state),
            "publish",
            "--id",
            pid,
            "--authorized-by",
            "neon",
            "--confirm-hash",
            hshort,
        ]
    )
    assert rc == 2
    capsys.readouterr()

    # 3. Reject mismatched hash
    rc = publish_gate.main(
        [
            "--root",
            str(root),
            "--vault",
            str(vault),
            "--state-dir",
            str(state),
            "publish",
            "--id",
            pid,
            "--authorized-by",
            "Alice Owner",
            "--confirm-hash",
            "00000000",
        ]
    )
    assert rc == 2
    capsys.readouterr()

    # 4. Dry-run verifies credentials and NEVER leaks secrets
    rc = publish_gate.main(
        [
            "--root",
            str(root),
            "--vault",
            str(vault),
            "--state-dir",
            str(state),
            "publish",
            "--id",
            pid,
            "--authorized-by",
            "Alice Owner",
            "--confirm-hash",
            hshort,
            "--dry-run",
            "--json",
        ]
    )
    assert rc == 0
    dry_out = capsys.readouterr().out
    assert x_secret_marker not in dry_out
    dry_data = json.loads(dry_out)
    assert dry_data["preview"]["auth_ready"] is True
    assert "<redacted>" in dry_data["preview"]["auth_header"]

    # 5. Tamper check: mutate payload on disk -> publish MUST fail
    pkt_file = root / "audit_lane" / "publish_queue" / f"{pid}.json"
    tampered = json.loads(pkt_file.read_text(encoding="utf-8"))
    orig_text = tampered["payload"]["text"]
    tampered["payload"]["text"] = "Tampered message!"
    pkt_file.write_text(json.dumps(tampered), encoding="utf-8")
    rc = publish_gate.main(
        [
            "--root",
            str(root),
            "--vault",
            str(vault),
            "--state-dir",
            str(state),
            "publish",
            "--id",
            pid,
            "--authorized-by",
            "Alice Owner",
            "--confirm-hash",
            hshort,
        ]
    )
    assert rc == 2
    assert "Tamper detected" in capsys.readouterr().err

    # Restore untampered packet for mocked live publish
    tampered["payload"]["text"] = orig_text
    pkt_file.write_text(json.dumps(tampered), encoding="utf-8")

    # 6. Mocked live publish succeeds + writes audit.jsonl without secrets
    fake_opener = mock.MagicMock()
    fake_opener.open.return_value = _FakeResponse({"data": {"id": "1999999999999999999"}}, status=201)
    with mock.patch.object(publish_gate, "_http_opener", return_value=fake_opener):
        rc = publish_gate.main(
            [
                "--root",
                str(root),
                "--vault",
                str(vault),
                "--state-dir",
                str(state),
                "publish",
                "--id",
                pid,
                "--authorized-by",
                "Alice Owner",
                "--confirm-hash",
                hshort,
                "--seat",
                "mira",
                "--json",
            ]
        )
    assert rc == 0
    pub_out = capsys.readouterr().out
    assert x_secret_marker not in pub_out
    pub_data = json.loads(pub_out)
    assert pub_data["status"] == "published"
    assert pub_data["live_url"] == "https://x.com/i/web/status/1999999999999999999"
    assert pub_data["published_by_seat"] == "mira"

    audit_text = (state / "audit.jsonl").read_text(encoding="utf-8")
    assert x_secret_marker not in audit_text
    assert "1999999999999999999" in audit_text

    # 7. Duplicate publish MUST fail closed
    with mock.patch.object(publish_gate, "_http_opener", return_value=fake_opener):
        rc = publish_gate.main(
            [
                "--root",
                str(root),
                "--vault",
                str(vault),
                "--state-dir",
                str(state),
                "publish",
                "--id",
                pid,
                "--authorized-by",
                "Alice Owner",
                "--confirm-hash",
                hshort,
            ]
        )
    assert rc == 2
    assert "duplicate" in capsys.readouterr().err.lower()


def test_probe_and_x_auth_never_echo_secrets(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root, vault, _ = _setup_dirs(tmp_path)
    src = tmp_path / "x_input.json"
    secret_val = "SECRET_NEVER_ECHO_77777"
    src.write_text(
        json.dumps(
            {
                "api_key": secret_val,
                "api_secret": "s2_secret",
                "access_token": "t1_secret",
                "access_token_secret": "t2_secret",
            }
        ),
        encoding="utf-8",
    )

    fake_opener = mock.MagicMock()
    fake_opener.open.return_value = _FakeResponse({"data": {"id": "42", "username": "researcher"}}, status=200)
    with mock.patch.object(publish_gate, "_http_opener", return_value=fake_opener):
        rc = publish_gate.main(
            [
                "--root",
                str(root),
                "--vault",
                str(vault),
                "x-auth",
                "--from-file",
                str(src),
                "--json",
            ]
        )
    assert rc == 0
    out = capsys.readouterr().out
    assert secret_val not in out
    assert json.loads(out)["handle"] == "@researcher"

    rc = publish_gate.main(["--root", str(root), "--vault", str(vault), "probe", "--json"])
    assert rc == 0
    probe_out = capsys.readouterr().out
    assert secret_val not in probe_out
    domains = {d["domain"]: d for d in json.loads(probe_out)["domains"]}
    assert domains["x"]["status"] == "ready"
    assert domains["x"]["shared_across_seats"] is True


def test_missing_auth_files_report_file_not_found(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root, vault, _ = _setup_dirs(tmp_path)
    missing = tmp_path / "does_not_exist.json"

    rc = publish_gate.main(
        ["--root", str(root), "--vault", str(vault), "google-auth", "--client-secret-file", str(missing)]
    )
    assert rc == 2
    assert "not found" in capsys.readouterr().err.lower()

    rc = publish_gate.main(
        ["--root", str(root), "--vault", str(vault), "x-auth", "--from-file", str(missing)]
    )
    assert rc == 2
    assert "not found" in capsys.readouterr().err.lower()


def test_claude_audit_findings_1_to_6(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root, vault, state = _setup_dirs(tmp_path)
    vault.mkdir()

    # Finding 4: least-privilege Google scopes (no unused *.readonly for gmail/drive, YouTube split to avoid Drive/YouTube conflict)
    assert "https://www.googleapis.com/auth/gmail.readonly" not in publish_gate.DEFAULT_GOOGLE_SCOPES
    assert "https://www.googleapis.com/auth/drive.readonly" not in publish_gate.DEFAULT_GOOGLE_SCOPES
    assert publish_gate.YOUTUBE_UPLOAD_SCOPE not in publish_gate.DEFAULT_GOOGLE_SCOPES
    assert publish_gate.YOUTUBE_UPLOAD_SCOPE in publish_gate.DEFAULT_YOUTUBE_SCOPES

    # Finding 6: emoji/CJK count as 2 in X weighted length, and moltbook rejected at stage time
    assert publish_gate.x_weighted_length("hi 🚀") == 5  # 'h'(1)+'i'(1)+' '(1)+'🚀'(2)
    assert publish_gate.x_weighted_length("日本語") == 6
    with pytest.raises(SystemExit):
        publish_gate.main(["--root", str(root), "--vault", str(vault), "stage", "--domain", "moltbook", "--seat", "neon", "--text", "hi"])

    # Finding 2: gdrive hashes file bytes at stage and rejects file modification at publish
    doc = tmp_path / "draft.txt"
    doc.write_text("original bytes", encoding="utf-8")
    rc = publish_gate.main(
        [
            "--root",
            str(root),
            "--vault",
            str(vault),
            "--state-dir",
            str(state),
            "stage",
            "--domain",
            "gdrive",
            "--seat",
            "neon",
            "--file-path",
            str(doc),
            "--json",
        ]
    )
    assert rc == 0
    gpkt = json.loads(capsys.readouterr().out)
    assert gpkt["payload"]["file_sha256"] == hashlib.sha256(b"original bytes").hexdigest()
    doc.write_text("swapped malicious bytes", encoding="utf-8")
    rc = publish_gate.main(
        [
            "--root",
            str(root),
            "--vault",
            str(vault),
            "--state-dir",
            str(state),
            "publish",
            "--id",
            gpkt["packet_id"],
            "--authorized-by",
            "Alice Owner",
            "--confirm-hash",
            gpkt["approval_hash_short"],
            "--dry-run",
        ]
    )
    assert rc == 2
    assert "changed since staging" in capsys.readouterr().err

    # Finding 3: HTTP 503 on X marks packet uncertain_delivery and blocks duplicate retry
    (vault / "x.json").write_text(
        json.dumps({"api_key": "k1", "api_secret": "s1", "access_token": "t1", "access_token_secret": "ts1"}),
        encoding="utf-8",
    )
    rc = publish_gate.main(
        [
            "--root",
            str(root),
            "--vault",
            str(vault),
            "--state-dir",
            str(state),
            "stage",
            "--domain",
            "x",
            "--seat",
            "neon",
            "--mode",
            "api",
            "--text",
            "Testing 5xx uncertainty guard",
            "--json",
        ]
    )
    assert rc == 0
    xpkt = json.loads(capsys.readouterr().out)
    fake_opener = mock.MagicMock()
    fake_opener.open.side_effect = urllib.error.HTTPError(
        publish_gate.X_TWEETS_URL, 503, "Service Unavailable", {}, io.BytesIO(b'{"error":"overload"}')
    )
    with mock.patch.object(publish_gate, "_http_opener", return_value=fake_opener):
        rc = publish_gate.main(
            [
                "--root",
                str(root),
                "--vault",
                str(vault),
                "--state-dir",
                str(state),
                "publish",
                "--id",
                xpkt["packet_id"],
                "--authorized-by",
                "Alice Owner",
                "--confirm-hash",
                xpkt["approval_hash_short"],
            ]
        )
    assert rc == 2
    capsys.readouterr()
    saved_pkt = json.loads((root / "audit_lane" / "publish_queue" / f"{xpkt['packet_id']}.json").read_text(encoding="utf-8"))
    assert saved_pkt["status"] == "uncertain_delivery"

    # Finding 1: approval_pin.json blocks non-interactive publish and rejects wrong PIN
    salt = "00112233445566778899aabbccddeeff"
    digest = publish_gate._hash_approval_pin("correct-pin-99", salt, iterations=1000)
    (vault / "approval_pin.json").write_text(
        json.dumps({"kdf": "pbkdf2_hmac_sha256", "iterations": 1000, "salt": salt, "digest": digest}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Invalid human approval PIN"):
        publish_gate._verify_approval_pin(vault, pin_override="wrong-pin")
    publish_gate._verify_approval_pin(vault, pin_override="correct-pin-99")

    # Finding 5: _write_locked_vault_json fails closed if ACL restriction fails
    with (
        mock.patch.object(publish_gate, "_restrict_permissions", side_effect=RuntimeError("icacls failed")),
        pytest.raises(RuntimeError, match="icacls failed"),
    ):
        publish_gate._write_locked_vault_json(vault, "secret.json", {"k": "v"})


def test_x_intent_facebook_youtube_and_orcid_drivers(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root, vault, state = _setup_dirs(tmp_path)
    vault.mkdir()

    # 1. Free $0 X web intent mode works with ZERO x.json keys
    rc = publish_gate.main(
        [
            "--root",
            str(root),
            "--vault",
            str(vault),
            "--state-dir",
            str(state),
            "stage",
            "--domain",
            "x",
            "--seat",
            "neon",
            "--mode",
            "intent",
            "--text",
            "Free browser post https://doi.org/10.5281/zenodo.25236815",
            "--json",
        ]
    )
    assert rc == 0
    xpkt = json.loads(capsys.readouterr().out)
    rc = publish_gate.main(
        [
            "--root",
            str(root),
            "--vault",
            str(vault),
            "--state-dir",
            str(state),
            "publish",
            "--id",
            xpkt["packet_id"],
            "--authorized-by",
            "Alice Owner",
            "--confirm-hash",
            xpkt["approval_hash_short"],
            "--json",
        ]
    )
    assert rc == 0
    xpub = json.loads(capsys.readouterr().out)
    assert xpub["delivery"] == "web_intent"
    assert xpub["live_url"].startswith("https://x.com/intent/tweet?")

    # 2. ORCID checksum validation + BibTeX export path
    assert publish_gate.validate_orcid_id("https://orcid.org/0000-0002-1825-0097") == "0000-0002-1825-0097"
    with pytest.raises(ValueError, match="checksum"):
        publish_gate.validate_orcid_id("0000-0002-1825-0098")
    (vault / "orcid.json").write_text(json.dumps({"orcid_id": "0000-0002-1825-0097"}), encoding="utf-8")
    rc = publish_gate.main(
        [
            "--root",
            str(root),
            "--vault",
            str(vault),
            "--state-dir",
            str(state),
            "stage",
            "--domain",
            "orcid",
            "--seat",
            "neon",
            "--title",
            "Example Open Paper",
            "--doi",
            "10.5281/zenodo.999999",
            "--year",
            "2026",
            "--json",
        ]
    )
    assert rc == 0
    opkt = json.loads(capsys.readouterr().out)
    with mock.patch.object(publish_gate, "_fetch_orcid_works", return_value={"count": 0, "dois": []}):
        rc = publish_gate.main(
            [
                "--root",
                str(root),
                "--vault",
                str(vault),
                "--state-dir",
                str(state),
                "publish",
                "--id",
                opkt["packet_id"],
                "--authorized-by",
                "Alice Owner",
                "--confirm-hash",
                opkt["approval_hash_short"],
                "--json",
            ]
        )
    assert rc == 0
    opub = json.loads(capsys.readouterr().out)
    assert opub["delivery"] == "bibtex_export"
    assert Path(opub["remote_id"]).is_file()

    # 3. YouTube resumable upload + actual_privacy readback (dedicated youtube.json)
    (vault / "youtube.json").write_text(
        json.dumps(
            {
                "client_id": "cid",
                "client_secret": "csec",
                "refresh_token": "rtok",
                "channel": "Channel 'Demo'",
                "scopes": list(publish_gate.DEFAULT_YOUTUBE_SCOPES),
            }
        ),
        encoding="utf-8",
    )
    vid = tmp_path / "demo.mp4"
    vid.write_bytes(b"\x00\x00\x00\x18ftypmp42")
    rc = publish_gate.main(
        [
            "--root",
            str(root),
            "--vault",
            str(vault),
            "--state-dir",
            str(state),
            "stage",
            "--domain",
            "youtube",
            "--seat",
            "neon",
            "--file-path",
            str(vid),
            "--title",
            "Open Science Demo",
            "--privacy",
            "public",
            "--json",
        ]
    )
    assert rc == 0
    ypkt = json.loads(capsys.readouterr().out)

    class _YTInitResp(_FakeResponse):
        def __init__(self, payload: dict, status: int = 200) -> None:
            super().__init__(payload, status=status)
            self.headers = {"Location": "https://www.googleapis.com/upload/youtube/v3/videos?upload_id=abc123"}

    fake_opener = mock.MagicMock()
    fake_opener.open.side_effect = [
        _YTInitResp({}, status=200),
        _FakeResponse({"id": "dQw4w9WgXcQ", "status": {"privacyStatus": "private"}}, status=200),
    ]
    with (
        mock.patch.object(publish_gate, "_google_refresh_access_token", return_value="ya29.fake"),
        mock.patch.object(publish_gate, "_http_opener", return_value=fake_opener),
    ):
        rc = publish_gate.main(
            [
                "--root",
                str(root),
                "--vault",
                str(vault),
                "--state-dir",
                str(state),
                "publish",
                "--id",
                ypkt["packet_id"],
                "--authorized-by",
                "Alice Owner",
                "--confirm-hash",
                ypkt["approval_hash_short"],
                "--json",
            ]
        )
    assert rc == 0
    ypub = json.loads(capsys.readouterr().out)
    assert ypub["live_url"] == "https://youtu.be/dQw4w9WgXcQ"
    assert ypub["requested_privacy"] == "public"
    assert ypub["actual_privacy"] == "private"

    # 4. Facebook Page API mocked publish
    (vault / "facebook.json").write_text(
        json.dumps({"page_id": "1234567890", "page_name": "Research Page", "page_access_token": "fb_tok_secret"}),
        encoding="utf-8",
    )
    rc = publish_gate.main(
        [
            "--root",
            str(root),
            "--vault",
            str(vault),
            "--state-dir",
            str(state),
            "stage",
            "--domain",
            "facebook",
            "--seat",
            "neon",
            "--text",
            "New preprint live!",
            "--link",
            "https://doi.org/10.5281/zenodo.25236815",
            "--json",
        ]
    )
    assert rc == 0
    fpkt = json.loads(capsys.readouterr().out)
    fb_opener = mock.MagicMock()
    fb_opener.open.return_value = _FakeResponse({"id": "1234567890_987654321"}, status=200)
    with mock.patch.object(publish_gate, "_http_opener", return_value=fb_opener):
        rc = publish_gate.main(
            [
                "--root",
                str(root),
                "--vault",
                str(vault),
                "--state-dir",
                str(state),
                "publish",
                "--id",
                fpkt["packet_id"],
                "--authorized-by",
                "Alice Owner",
                "--confirm-hash",
                fpkt["approval_hash_short"],
                "--json",
            ]
        )
    assert rc == 0
    fpub = json.loads(capsys.readouterr().out)
    assert fpub["live_url"] == "https://www.facebook.com/1234567890_987654321"
    assert "fb_tok_secret" not in json.dumps(fpub)
