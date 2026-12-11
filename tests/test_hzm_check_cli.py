"""End-to-end integration tests for the strictly read-only `hzm check` CLI."""

from __future__ import annotations

import base64
import copy
import hashlib
import json
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from harmonizer_protocol.cli import main
from harmonizer_protocol.disk_check import _check_symlinks_within
from harmonizer_protocol.validator import ValidationResult, b58encode, jcs_bytes, load_json_file

ROOT = Path(__file__).resolve().parents[1]
VALID_DIR = ROOT / "examples" / "valid"


def _make_signed_workspace(tmp_path: Path) -> tuple[Path, dict]:
    """Create a realistic, clean non-Git workspace on disk with real Ed25519 signed package & receipt."""
    ws = load_json_file(VALID_DIR / "workspace-manifest.json")
    pkg = load_json_file(VALID_DIR / "skill-package.json")
    rcpt = load_json_file(VALID_DIR / "entitlement-receipt.json")

    # Fresh keypair for real on-disk signed package & receipt
    pub_sk = Ed25519PrivateKey.generate()
    pub_did = "did:key:z" + b58encode(b"\xed\x01" + pub_sk.public_key().public_bytes_raw())
    iss_sk = Ed25519PrivateKey.generate()
    iss_did = "did:key:z" + b58encode(b"\xed\x01" + iss_sk.public_key().public_bytes_raw())

    ws["trusted_publishers"][0]["publisher_did"] = pub_did
    ws["trusted_issuers"][0]["issuer_did"] = iss_did

    # Create directories & clean .git markers for Git-backed projects
    for rel in ("projects/open-core", "projects/private-analytics"):
        git_dir = tmp_path / rel / ".git"
        git_dir.mkdir(parents=True)
        (git_dir / "config").write_text(
            '[remote "origin"]\n\turl = git@github.com:example-org/repo.git\n',
            encoding="utf-8",
        )
    (tmp_path / "local_records").mkdir(parents=True)
    (tmp_path / "skills" / "core-method" / "method-loop").mkdir(parents=True)
    (tmp_path / "skills" / "team-shared" / "orchestrator").mkdir(parents=True)
    (tmp_path / ".claude" / "skills").mkdir(parents=True)
    (tmp_path / "projects" / "open-core" / "docs" / "public-skills").mkdir(parents=True)
    (tmp_path / "the_zone").mkdir(parents=True)

    # Create real on-disk signed package files & real SHA-256 digests
    pkg_dir = tmp_path / "vendor" / "audit-pack"
    (pkg_dir / "scientific-audit" / "scripts" / "sub").mkdir(parents=True)
    files = {
        "LICENSE": b"Proprietary test license\n",
        "scientific-audit/SKILL.md": b"---\nname: scientific-audit\n---\n",
        "scientific-audit/scripts/sub/check_review.py": b"print('ok')\n",
    }
    hashes = {}
    for rel, content in files.items():
        (pkg_dir / rel).write_bytes(content)
        hashes[rel] = hashlib.sha256(content).hexdigest()

    pkg["file_sha256"] = hashes
    pkg["provenance"]["publisher_did"] = pub_did
    unsigned_pkg = copy.deepcopy(pkg)
    unsigned_pkg["provenance"].pop("signature")
    pkg["provenance"]["signature"] = base64.urlsafe_b64encode(
        pub_sk.sign(pkg["provenance"]["domain_prefix"].encode("utf-8") + jcs_bytes(unsigned_pkg))
    ).decode("ascii")
    (pkg_dir / "harmonizer-package.json").write_text(json.dumps(pkg, indent=2), encoding="utf-8")

    # Create real on-disk signed receipt
    rcpt["issuer"]["did"] = iss_did
    unsigned_rcpt = copy.deepcopy(rcpt)
    unsigned_rcpt["proof"].pop("signature")
    rcpt["proof"]["signature"] = base64.urlsafe_b64encode(
        iss_sk.sign(rcpt["proof"]["domain_prefix"].encode("utf-8") + jcs_bytes(unsigned_rcpt))
    ).decode("ascii")
    rcpt_path = tmp_path / "entitlements" / "audit-pack.receipt.json"
    rcpt_path.parent.mkdir(parents=True)
    rcpt_path.write_text(json.dumps(rcpt, indent=2), encoding="utf-8")

    manifest_path = tmp_path / "harmonizer.workspace.json"
    manifest_path.write_text(json.dumps(ws, indent=2), encoding="utf-8")
    return manifest_path, ws


def test_hzm_check_clean_workspace_passes_and_never_runs_commands(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    manifest_path, ws = _make_signed_workspace(tmp_path)
    sentinel = tmp_path / "pwned_sentinel.txt"
    ws["projects"][0]["verify_cmd"] = f'python -c "open({str(sentinel)!r}, \'w\').write(\'bad\')"'
    manifest_path.write_text(json.dumps(ws, indent=2), encoding="utf-8")

    rc = main(["check", str(manifest_path), "--json"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert out["status"] == "PASS"
    assert out["error_count"] == 0
    assert not sentinel.exists(), "hzm check must NEVER execute verify_cmd"


def test_hzm_check_catches_real_git_inside_local_only_and_non_git_root(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    manifest_path, _ = _make_signed_workspace(tmp_path)

    # 1. Hidden .git inside local-only vault (even though manifest claims git_repo: false)
    (tmp_path / "local_records" / ".git").mkdir()
    rc = main(["check", str(manifest_path), "--json"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert any("local-only $.projects[2] has or sits inside a real .git" in e for e in out["errors"])

    # 2. Hidden .git at non-Git workspace_root
    (tmp_path / "local_records" / ".git").rmdir()
    (tmp_path / ".git").mkdir()
    rc2 = main(["check", str(manifest_path), "--json"])
    out2 = json.loads(capsys.readouterr().out)
    assert rc2 == 1
    assert any("Workspace root declares git_repo=false but .git exists" in e for e in out2["errors"])


def test_hzm_check_catches_embedded_git_config_creds_without_echo(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    manifest_path, _ = _make_signed_workspace(tmp_path)
    secret_pw = "SuperSecretGitPassword987654321"
    (tmp_path / "projects" / "open-core" / ".git" / "config").write_text(
        f'[remote "origin"]\n\turl = https://alice:{secret_pw}@github.com/example-org/open-core.git\n',
        encoding="utf-8",
    )

    rc = main(["check", str(manifest_path), "--json"])
    raw_out = capsys.readouterr().out
    assert rc == 1
    assert "embedded credentials" in raw_out
    assert secret_pw not in raw_out


def test_hzm_check_catches_unlisted_file_and_tampered_file_in_signed_package(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    manifest_path, _ = _make_signed_workspace(tmp_path)

    # 1. Extra unlisted file dropped into signed package directory
    rogue = tmp_path / "vendor" / "audit-pack" / "evil.py"
    rogue.write_text("print('rogue')\n", encoding="utf-8")
    rc1 = main(["check", str(manifest_path), "--json"])
    out1 = json.loads(capsys.readouterr().out)
    assert rc1 == 1
    assert any("unlisted file on disk" in e for e in out1["errors"])
    rogue.unlink()

    # 2. Tampered byte in a listed package file
    (tmp_path / "vendor" / "audit-pack" / "LICENSE").write_bytes(b"TAMPERED\n")
    rc2 = main(["check", str(manifest_path), "--json"])
    out2 = json.loads(capsys.readouterr().out)
    assert rc2 == 1
    assert any("SHA-256 mismatch on disk" in e for e in out2["errors"])


def test_hzm_check_identity_and_profile_strictest_wins_enforcement(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    manifest_path, _ = _make_signed_workspace(tmp_path)
    ident = load_json_file(VALID_DIR / "human-identity-boundary.json")
    cp = load_json_file(VALID_DIR / "cognition-profile.json")

    # Identity says cognition_profile allows hosted seats ["builder-a", "auditor-b"],
    # but the profile file itself tightens model_exposure to local_model_only -> strictest-wins rejects!
    cp["model_exposure"] = "local_model_only"
    id_path = tmp_path / "identity.json"
    cp_path = tmp_path / "cognition-profile.json"
    id_path.write_text(json.dumps(ident, indent=2), encoding="utf-8")
    cp_path.write_text(json.dumps(cp, indent=2), encoding="utf-8")

    rc = main(["check", str(manifest_path), "--identity", str(id_path), "--profile", str(cp_path), "--json"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert any("Model exposure violation (strictest-wins)" in e for e in out["errors"])


def test_hzm_check_cli_zero_echo_on_malformed_and_secret_enum_inputs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    token = "sk-ant-" + ("M" * 28)

    # 1. Duplicate JSON key containing secret
    dup_file = tmp_path / "dup.json"
    dup_file.write_text(f'{{"{token}": 1, "{token}": 2}}', encoding="utf-8")
    rc1 = main(["check", str(dup_file), "--skip-disk", "--json"])
    raw1 = capsys.readouterr().out
    assert rc1 == 1
    assert "Duplicate JSON object key rejected" in raw1
    assert token not in raw1

    # 2. Invalid visibility enum containing secret -> stops cleanly without KeyError or echo
    ws = load_json_file(VALID_DIR / "workspace-manifest.json")
    ws["projects"][0]["visibility"] = token
    bad_file = tmp_path / "bad_enum.json"
    bad_file.write_text(json.dumps(ws), encoding="utf-8")
    rc2 = main(["check", str(bad_file), "--skip-disk", "--json"])
    raw2 = capsys.readouterr().out
    assert rc2 == 1
    assert "Schema violation" in raw2
    assert token not in raw2


def test_symlink_escape_detection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src_dir = tmp_path / "skills"
    outside = tmp_path / "outside_secret.txt"
    src_dir.mkdir()
    outside.write_text("secret", encoding="utf-8")
    link = src_dir / "escape_link"

    try:
        link.symlink_to(outside)
    except OSError:
        # Windows non-admin fallback: simulate a symlink resolving outside boundary
        link.write_text("placeholder", encoding="utf-8")
        orig_is_symlink = Path.is_symlink
        orig_resolve = Path.resolve
        monkeypatch.setattr(Path, "is_symlink", lambda self: self == link or orig_is_symlink(self))
        monkeypatch.setattr(
            Path,
            "resolve",
            lambda self, strict=False: outside if self == link else orig_resolve(self, strict=strict),
        )

    res = ValidationResult()
    _check_symlinks_within(src_dir, src_dir.resolve(), "$.skill_sources[0]", res)
    assert any("Symlink escape detected" in e for e in res.errors)
