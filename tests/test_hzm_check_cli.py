"""End-to-end integration tests for the strictly read-only `hzm check` CLI."""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import os
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from harmonizer_protocol.cli import main, run_check
from harmonizer_protocol.disk_check import _check_symlinks_within
from harmonizer_protocol.validator import ValidationResult, b58encode, jcs_bytes, load_json_file

ROOT = Path(__file__).resolve().parents[1]
VALID_DIR = ROOT / "examples" / "valid"


def _make_signed_workspace(tmp_path: Path, mutation: str = "") -> tuple[Path, dict]:
    """Create a realistic, clean non-Git workspace on disk with real Ed25519 signed package & receipt."""
    ws = load_json_file(VALID_DIR / "workspace-manifest.json")
    pkg = load_json_file(VALID_DIR / "skill-package.json")
    rcpt = load_json_file(VALID_DIR / "entitlement-receipt.json")

    # Fully materialize the requested scope. This private installation has no HOME
    # destination or cross-seat redistribution of the personally licensed skill.
    ws["agent_targets"].pop(1)
    ws["skill_sources"][1]["skills"] = ["scientific-audit"]
    ws["zone"]["onboarding_include_sources"] = ["core-method"]
    # Fresh keypair for real on-disk signed package & receipt
    pub_sk = Ed25519PrivateKey.generate()
    pub_did = "did:key:z" + b58encode(b"\xed\x01" + pub_sk.public_key().public_bytes_raw())
    iss_sk = Ed25519PrivateKey.generate()
    iss_did = "did:key:z" + b58encode(b"\xed\x01" + iss_sk.public_key().public_bytes_raw())

    ws["trusted_publishers"][0]["publisher_did"] = pub_did
    ws["trusted_issuers"][0]["issuer_did"] = iss_did

    # Create directories & clean .git markers for Git-backed projects
    for project in ws["projects"][:2]:
        rel = project["path"]
        git_dir = tmp_path / rel / ".git"
        git_dir.mkdir(parents=True)
        (git_dir / "config").write_text(
            f'[remote "origin"]\n\turl = {project["remote_url"]}\n',
            encoding="utf-8",
        )
    (tmp_path / "local_records").mkdir(parents=True)
    (tmp_path / "skills" / "core-method" / "method-loop").mkdir(parents=True)
    (tmp_path / "skills" / "team-shared" / "orchestrator").mkdir(parents=True)
    (tmp_path / ".claude" / "skills").mkdir(parents=True)
    (tmp_path / "projects" / "open-core" / "docs" / "public-skills").mkdir(parents=True)
    (tmp_path / "the_zone").mkdir(parents=True)

    (tmp_path / ws["zone"]["onboarding_pack_path"]).write_text("Welcome!", encoding="utf-8")
    git_src = tmp_path / ws["skill_sources"][0]["path"] / ".git"
    git_src.mkdir()
    (git_src / "config").write_text("[core]\n", encoding="utf-8")
    for src in (ws["skill_sources"][0], ws["skill_sources"][2]):
        for name in src["skills"]:
            skill_dir = tmp_path / src["path"] / name
            skill_dir.mkdir(parents=True, exist_ok=True)
            (skill_dir / "SKILL.md").write_text(
                f"---\nname: {name}\ndescription: Example test skill.\n---\nRead this.\n",
                encoding="utf-8",
            )

    # Create real on-disk signed package files & real SHA-256 digests
    pkg_dir = tmp_path / "vendor" / "audit-pack"
    (pkg_dir / "scientific-audit" / "scripts" / "sub").mkdir(parents=True)
    files = {
        "LICENSE": b"Proprietary test license\n",
        "scientific-audit/SKILL.md": b"---\nname: scientific-audit\ndescription: Check review.\n---\nReview.\n",
        "scientific-audit/scripts/sub/check_review.py": b"print('ok')\n",
    }
    if mutation == "malformed":
        files["scientific-audit/SKILL.md"] = b"Missing frontmatter"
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
    if mutation == "holder":
        rcpt["holder_did"] = pub_did
    elif mutation == "bad_range":
        rcpt["grant"]["version_range"] = "01.1.0"
    elif mutation == "version":
        rcpt["grant"]["version_range"] = "^2.0.0"
    elif mutation == "package":
        ws["trusted_issuers"][0]["allowed_packages"].append("another-package")
        rcpt["grant"]["package_id"] = "another-package"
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


def _trust_file(path: Path, ws: dict) -> Path:
    manifest = path / "vendor/audit-pack/harmonizer-package.json"
    pin = {k: ws[k] for k in ("owner_did", "trusted_issuers", "trusted_publishers")}
    pin["packages"] = {
        "audit-pack-src": {
            "package_id": "audit-pack",
            "version": "1.0.0",
            "manifest_sha256": hashlib.sha256(manifest.read_bytes()).hexdigest(),
            "publisher_did": ws["trusted_publishers"][0]["publisher_did"],
        }
    }
    trust = path.parent / "detached-trust.json"
    trust.write_text(json.dumps(pin), encoding="utf-8")
    return trust


def test_hzm_check_clean_workspace_passes_and_never_runs_commands(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    tmp_path = tmp_path / "ws"
    manifest_path, ws = _make_signed_workspace(tmp_path)
    trust = _trust_file(tmp_path, ws)
    monkeypatch.chdir(tmp_path)
    sentinel = Path("pwned_sentinel.txt")
    ws["projects"][0]["verify_cmd"] = f"python -c \"open({str(sentinel)!r}, 'w').write('bad')\""
    manifest_path.write_text(json.dumps(ws, indent=2), encoding="utf-8")

    rc = main(["check", str(manifest_path), "--trust", str(trust), "--json"])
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
    assert any(
        "local-only $.projects[2] has or sits inside a real .git" in e for e in out["errors"]
    )

    # 2. Hidden .git at non-Git workspace_root
    (tmp_path / "local_records" / ".git").rmdir()
    (tmp_path / ".git").mkdir()
    rc2 = main(["check", str(manifest_path), "--json"])
    out2 = json.loads(capsys.readouterr().out)
    assert rc2 == 1
    assert any(
        "Workspace root declares git_repo=false but .git exists" in e for e in out2["errors"]
    )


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

    rc = main(
        [
            "check",
            str(manifest_path),
            "--identity",
            str(id_path),
            "--profile",
            str(cp_path),
            "--json",
        ]
    )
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


def test_symlink_escape_detection(tmp_path: Path) -> None:
    src_dir = tmp_path / "skills"
    outside = tmp_path / "outside_secret.txt"
    src_dir.mkdir()
    outside.write_text("secret", encoding="utf-8")
    link = src_dir / "escape_link"

    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip("Real symlink creation unavailable")

    res = ValidationResult()
    _check_symlinks_within(src_dir, src_dir.resolve(), "$.skill_sources[0]", res)
    assert any("Symlink escape detected" in e for e in res.errors)


@pytest.fixture
def install(tmp_path):
    root = tmp_path / "workspace"
    manifest, ws = _make_signed_workspace(root)
    trust = _trust_file(root, ws)
    return root, manifest, ws, trust


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        ("holder", "Receipt holder differs"),
        ("version", "does not cover installed version"),
        ("bad_range", "Invalid $.grant.version_range"),
        ("package", "different package"),
        ("malformed", "Invalid Agent Skills"),
    ],
)
def test_valid_signature_insufficient(tmp_path, mutation, message):
    root = tmp_path / "workspace"
    manifest, ws = _make_signed_workspace(root, mutation)
    result = run_check(manifest, trust_path=_trust_file(root, ws))
    assert result.status == "FAIL"
    assert message in str(result.errors)


def test_unsupported_and_static_scopes_are_unambiguous(install, capsys):
    _, manifest, _, trust = install
    assert main(["check", str(manifest), "--json"]) == 3
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "UNKNOWN"
    assert report["coverage"]["HZM.TRUST"] == "UNKNOWN"
    assert not report["release_authorized"]
    assert main(["check", str(manifest), "--skip-disk", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["scope"] == "static"
    assert report["coverage"]["HZM.DISK"] == "NOT_CHECKED"
    assert not report["release_authorized"]
    assert run_check(manifest, trust_path=trust, skip_disk=True).status == "FAIL"


@pytest.mark.parametrize("mutation", ["digest", "signer_list", "owner", "inside"])
def test_trust_must_be_exact_and_detached(install, mutation):
    root, manifest, _, trust = install
    policy = load_json_file(trust)
    if mutation == "digest":
        policy["packages"]["audit-pack-src"]["manifest_sha256"] = "ab" * 32
    elif mutation == "owner":
        policy["owner_did"] = policy["trusted_publishers"][0]["publisher_did"]
    elif mutation == "signer_list":
        policy["trusted_issuers"] = []
    else:
        trust = root / "trust.json"
    trust.write_text(json.dumps(policy))
    assert run_check(manifest, trust_path=trust).status == "FAIL"


@pytest.mark.parametrize(
    "mutation",
    [
        "missing_manifest",
        "missing_receipt",
        "requested_skill",
        "public_relabel",
        "private_omit",
        "zone",
        "unsigned_relabel",
        "git_route",
    ],
)
def test_license_and_inventory_decisions(install, mutation):
    root, manifest, ws, trust = install
    src = ws["skill_sources"][1]
    if mutation == "missing_manifest":
        (root / src["path"] / "harmonizer-package.json").unlink()
    elif mutation == "missing_receipt":
        (root / src["entitlement_receipt_path"]).unlink()
    elif mutation == "requested_skill":
        src["skills"].append("claims-check")
    elif mutation == "public_relabel":
        src["visibility"] = "public"
        ws["agent_targets"][1]["include_sources"].append(src["id"])
    elif mutation == "private_omit":
        src.update(visibility="private", entitlement_receipt_path=None)
    elif mutation == "zone":
        ws["zone"]["onboarding_include_sources"].append(src["id"])
    elif mutation == "unsigned_relabel":
        src.update(source_type="local_dir", entitlement_receipt_path=None)
        trust = None
    else:
        ws["agent_targets"][0]["path"] = "projects/private-analytics/skills"
        (root / "projects/private-analytics/skills").mkdir()
    manifest.write_text(json.dumps(ws))
    assert run_check(manifest, trust_path=trust).status == "FAIL"


@pytest.mark.parametrize("path", ["prospective", "${HOME}/.claude/skills"])
def test_uninspected_target_is_unknown(install, path):
    _, manifest, ws, trust = install
    ws["agent_targets"][0]["path"] = path
    manifest.write_text(json.dumps(ws))
    result = run_check(manifest, trust_path=trust)
    assert result.status == "UNKNOWN"
    assert not result.ok
    assert result.coverage["HZM.TARGET[0]"] == "UNKNOWN"


def test_collision_same_bytes(install):
    root, manifest, _, trust = install
    package = root / "vendor/audit-pack"
    if (package / "license").exists():
        pytest.skip("Case-insensitive filesystem")
    (package / "license").write_bytes((package / "LICENSE").read_bytes())
    result = run_check(manifest, trust_path=trust)
    assert result.status == "FAIL"


@pytest.mark.parametrize(
    "mutation", ["zone", "pack", "target", "package", "parent", "manifest", "receipt", "config"]
)
def test_aliases_fail_before_reads(install, mutation):
    root, manifest, ws, trust = install
    pkg = root / "vendor/audit-pack"
    repo = root / "projects/open-core"
    try:
        if mutation == "zone":
            (root / "the_zone/leak").symlink_to(root / "local_records", target_is_directory=True)
        elif mutation == "pack":
            (root / "alias").symlink_to(repo, target_is_directory=True)
            ws["zone"]["onboarding_pack_path"] = "alias/missing.md"
        elif mutation == "target":
            (root / "alias").symlink_to(repo / ".git", target_is_directory=True)
            ws["agent_targets"][1]["path"] = "alias/hooks/missing"
        elif mutation == "package":
            (pkg / "alias").symlink_to(pkg / "scientific-audit", target_is_directory=True)
        elif mutation == "parent":
            (root / "skills/alias").symlink_to(pkg, target_is_directory=True)
            ws["skill_sources"][1]["path"] = "skills/alias"
        else:
            file = {
                "receipt": root / ws["skill_sources"][1]["entitlement_receipt_path"],
                "manifest": pkg / "harmonizer-package.json",
                "config": repo / ".git/config",
            }[mutation]
            external = root.parent / "outside"
            file.rename(external)
            file.symlink_to(external)
    except OSError:
        pytest.skip("Symlinks unavailable")
    manifest.write_text(json.dumps(ws))
    assert run_check(manifest, trust_path=trust).status == "FAIL"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX FIFO")
def test_fifo_never_opened(install, monkeypatch):
    root, manifest, _, trust = install
    pipe = root / "vendor/audit-pack/LICENSE"
    pipe.unlink()
    os.mkfifo(pipe)
    original = os.open
    opened = []

    def hook(path, *args, **kwargs):
        opened.append(path)
        if path == pipe:
            raise AssertionError("FIFO must not be opened")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", hook)
    result = run_check(manifest, trust_path=trust)
    assert result.status == "FAIL" and pipe not in opened


@pytest.mark.parametrize(
    ("line", "status"),
    [
        ('pushurl = "https://user:credential@example.org/fork.git"', "FAIL"),
        ('URL = "https://user:credential@example.org/fork.git"', "FAIL"),
        ('URL = "https://user:creden\\\ntial@example.org/fork.git"', "FAIL"),
        ("url = https://example.org/fork.git", "FAIL"),
        ("pushurl = git@github.com:example-org/open-core.git", "PASS"),
        ("[include]\n path = /nonexistent/external/config", "UNKNOWN"),
        ('[url "https://example.org/"]\n insteadOf = git@github.com:', "UNKNOWN"),
    ],
)
def test_dulwich_config_and_pushurl(install, line, status):
    root, manifest, _, trust = install
    config = root / "projects/open-core/.git/config"
    config.write_text(config.read_text() + line + "\n")
    result = run_check(manifest, trust_path=trust)
    assert result.status == status, result
    assert "user:credential" not in repr(result)


def test_gitfile_commondir_and_worktree_overlay(install):
    root, manifest, _, trust = install
    git = root / "projects/open-core/.git"
    common = root / "main.git"
    git.rename(common)
    work = common / "worktrees/wt"
    work.mkdir(parents=True)
    git.write_text("gitdir: ../../main.git/worktrees/wt\n")
    (work / "commondir").write_text("../..\n")
    assert run_check(manifest, trust_path=trust).ok
    (work / "config.worktree").write_text(
        '[remote "origin"]\n pushurl = https://alice:pw@example.org/x\n'
    )
    assert run_check(manifest, trust_path=trust).status == "FAIL"
    (work / "config.worktree").unlink()
    (common / "config").write_text('[remote "origin"]\n url = https://alice:pw@example.org/x\n')
    assert run_check(manifest, trust_path=trust).status == "FAIL"


def test_local_source_git_ancestor(install):
    root, manifest, ws, trust = install
    (root / "skills/.git").mkdir()
    ws["skill_sources"][2]["visibility"] = "local-only"
    ws["agent_targets"][0]["include_sources"].remove("team-shared")
    manifest.write_text(json.dumps(ws))
    result = run_check(manifest, trust_path=trust)
    assert "Local-only source" in str(result.errors)


def test_parse_errors_zero_echo(install, capsys):
    root, manifest, _, _ = install
    secret = "sk-ant-" + "Q" * 28
    with pytest.raises(SystemExit) as caught:
        main(["check", str(manifest), "--schema", secret])
    assert caught.value.code == 2 and secret not in capsys.readouterr().err
    assert secret not in repr(run_check(root / secret))


@pytest.mark.parametrize("mutation", ["clean", "foreign", "moved", "public", "missing", "strict"])
def test_profile_path_owner_and_exposure(install, mutation):
    root, manifest, ws, trust = install
    ident = load_json_file(VALID_DIR / "human-identity-boundary.json")
    profile = load_json_file(VALID_DIR / "cognition-profile.json")
    if mutation == "foreign":
        ident["human_did"] = ws["trusted_publishers"][0]["publisher_did"]
    if mutation == "public":
        ident["profile_boundaries"]["cognition_profile"]["path"] = "projects/open-core/profile.json"
    if mutation == "strict":
        profile["model_exposure"] = "local_model_only"
    profile_path = root / ident["profile_boundaries"]["cognition_profile"]["path"]
    if mutation == "moved":
        profile_path = root / "local_records/moved.json"
    profile_path.write_text(json.dumps(profile))
    identity_path = root / "identity.json"
    identity_path.write_text(json.dumps(ident))
    result = run_check(
        manifest,
        identity_path=None if mutation == "missing" else identity_path,
        profile_paths=[profile_path],
        trust_path=trust,
    )
    assert result.status == {"clean": "PASS", "missing": "UNKNOWN"}.get(mutation, "FAIL"), result
    if mutation == "strict":
        result = run_check(identity_path, profile_paths=[profile_path])
        assert result.status == "FAIL" and "strictest-wins" in str(result.errors)


def test_lock_collisions(install):
    _, manifest, _, trust = install
    lock = VALID_DIR / "zone-mission-lock.json"
    result = run_check(manifest, trust_path=trust, zone_lock_paths=[lock, lock])
    assert result.status == "FAIL" and "conflicting mission" in str(result.errors)


def test_home_explicit_synthetic_directory(install, capsys):
    root, manifest, ws, trust = install
    home = root.parent / "test-home"
    (home / ".claude/skills").mkdir(parents=True)
    ws["agent_targets"][0]["path"] = "${HOME}/.claude/skills"
    manifest.write_text(json.dumps(ws))
    assert (
        main(["check", str(manifest), "--home-root", str(home), "--trust", str(trust), "--json"])
        == 0
    )
    assert json.loads(capsys.readouterr().out)["coverage"]["HZM.TARGET[0]"] == "PASS"
    assert run_check(manifest, home_root=Path("relative"), trust_path=trust).status == "FAIL"


def test_target_inside_zone_requires_redistribution_rights(install):
    root, manifest, ws, trust = install
    ws["agent_targets"][0]["path"] = "the_zone/skills"
    (root / "the_zone/skills").mkdir()
    manifest.write_text(json.dumps(ws))
    result = run_check(manifest, trust_path=trust)
    assert result.status == "FAIL"
    assert result.coverage["HZM.TARGET[0]"] == "FAIL"
    assert "Redistribution prohibited" in str(result.errors)


def test_read_only_clean_positive_workspace(install, monkeypatch):
    """Verify writes and key process/network effects on the trusted clean path."""
    import socket
    import subprocess

    root, manifest, _, trust = install

    def snapshot():
        return {
            file.relative_to(root): hashlib.sha256(file.read_bytes()).digest()
            for file in root.rglob("*")
            if file.is_file()
        }

    effects = []
    original = os.open

    def read_only_open(path, flags, *args, **kwargs):
        if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
            effects.append("write")
            raise AssertionError("write attempted")
        return original(path, flags, *args, **kwargs)

    def denied(*args, **kwargs):
        effects.append("process or network")
        raise AssertionError("execution attempted")

    before = snapshot()
    with monkeypatch.context() as patch:
        patch.setattr(os, "open", read_only_open)
        patch.setattr(os, "system", denied)
        patch.setattr(subprocess, "Popen", denied)
        patch.setattr(socket, "create_connection", denied)
        patch.setattr(socket.socket, "connect", denied)
        result = run_check(manifest, trust_path=trust)
    assert result.ok, result
    assert not effects and before == snapshot()


def test_config_include_never_read(install, monkeypatch):
    root, manifest, _, trust = install
    included = root.parent / "outside.cfg"
    included.write_text('[remote "origin"]\n pushurl = https://alice:pw@example.org/x\n')
    config = root / "projects/open-core/.git/config"
    config.write_text(config.read_text() + "[include]\n path = " + included.as_posix() + "\n")
    original = os.open
    opened = []

    def hook(path, *args, **kwargs):
        opened.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", hook)
    result = run_check(manifest, trust_path=trust)
    assert result.status == "UNKNOWN"
    assert included not in opened


def test_hard_link_in_signed_inventory(install):
    root, manifest, _, trust = install
    try:
        os.link(root / "vendor/audit-pack/LICENSE", root.parent / "external-copy")
    except OSError:
        pytest.skip("Hard links unavailable")
    result = run_check(manifest, trust_path=trust)
    assert result.status == "FAIL" and "hard link" in str(result.errors)


def test_unlisted_local_project_bare_git(install):
    root, manifest, _, trust = install
    bare = root / "local_records/nested"
    (bare / "objects").mkdir(parents=True)
    (bare / "refs").mkdir()
    (bare / "HEAD").write_text("ref: refs/heads/main\n")
    result = run_check(manifest, trust_path=trust)
    assert result.status == "FAIL" and "bare Git" in str(result.errors)


def test_outer_git_quarantine(install):
    """A workspace boundary must never terminate the Git ancestry check."""
    root, manifest, _, trust = install
    assert run_check(manifest, trust_path=trust).ok
    (root.parent / ".git").mkdir()
    result = run_check(manifest, trust_path=trust)
    assert result.status == "FAIL"
    assert result.coverage["HZM.PROJECTS"] == "FAIL"
    assert any("local-only $.projects[2]" in err for err in result.errors)


def test_commercial_package_relabelled_for_public_target(install):
    _, manifest, ws, trust = install
    ws["skill_sources"][1].update(visibility="public", entitlement_receipt_path=None)
    ws["agent_targets"][1]["include_sources"] = ["audit-pack-src"]
    manifest.write_text(json.dumps(ws))
    assert run_check(manifest, skip_disk=True).ok
    result = run_check(manifest, trust_path=trust)
    assert result.status == "FAIL"
    assert any("broadens signed license visibility" in x for x in result.errors)


@pytest.mark.parametrize("bad", ["https://[", "echo https://test:fake@example.org"])
def test_malformed_or_embedded_authority_safe_in_python_api(bad):
    from harmonizer_protocol import validate_document

    ws = load_json_file(VALID_DIR / "workspace-manifest.json")
    ws["projects"][0]["verify_cmd"] = bad
    result = validate_document(ws)
    assert not result.ok
    assert "fake" not in repr(result)
    assert "URL" in str(result.errors)


@pytest.mark.parametrize(
    "field, value",
    [
        ("endpoint_url", "ftp://mcp.github.example/v1/mcp"),
        ("resource_uri", "https://wrong.example/v1"),
        ("resource_uri", "https://mcp.github.example/v"),
        ("command", ["launch"]),
    ],
)
def test_http_mcp_metadata_must_match_transport(field, value):
    from harmonizer_protocol import validate_document

    ws = load_json_file(VALID_DIR / "workspace-manifest.json")
    ws["mcp_servers"][0][field] = value
    assert not validate_document(ws).ok


def test_config_link_rejected_before_read(install, monkeypatch):
    root, manifest, _, trust = install
    config = root / "projects/open-core/.git/config"
    elsewhere = root.parent / "external"
    config.rename(elsewhere)
    try:
        config.symlink_to(elsewhere)
    except OSError:
        pytest.skip("Real symlink creation unavailable")
    original = os.open
    attempts = []

    def observe(path, *args, **kwargs):
        attempts.append(Path(path))
        return original(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", observe)
    result = run_check(manifest, trust_path=trust)
    assert result.status == "FAIL"
    assert config not in attempts and elsewhere not in attempts


def test_no_real_disk_evidence_cannot_pass(install):
    root, manifest, _, _ = install
    empty = root.parent / "empty"
    empty.mkdir()
    result = run_check(manifest, workspace_root=empty)
    assert result.status == "FAIL"
    assert result.coverage["HZM.DISK"] == "FAIL"
    assert result.coverage["HZM.TRUST"] == "UNKNOWN"


def test_disk_demo_shows_three_distinct_outcomes(tmp_path):
    """A synthetic enclosing Git marker changes the same complete evidence from PASS to FAIL."""
    manifest = ROOT / "examples/disk-demo.json"
    root = tmp_path / "ws"
    (root / "vault").mkdir(parents=True)
    incomplete = run_check(manifest, workspace_root=root)
    assert incomplete.status == "UNKNOWN"
    (root / "review").mkdir()
    complete = run_check(manifest, workspace_root=root)
    assert complete.status == "PASS"
    assert complete.coverage["HZM.DISK"] == "PASS"
    (tmp_path / ".git").mkdir()
    conflicted = run_check(manifest, workspace_root=root)
    assert conflicted.status == "FAIL"
    assert any("local-only" in x for x in conflicted.errors)


def test_dynamic_seat_registration(tmp_path, capsys):
    identity = load_json_file(VALID_DIR / "human-identity-boundary.json")
    identity["seats"].append({"id": "worker-472", "hosting": "hosted"})
    path = tmp_path / "identity.json"
    original = json.dumps(identity)
    path.write_text(original, encoding="utf-8")
    assert run_check(path).coverage["HZM.SEATS"] == "NOT_CHECKED"

    # The identity can be the primary document or a named companion.
    for params in (
        [str(path)],
        [str(VALID_DIR / "workspace-manifest.json"), "--identity", str(path)],
    ):
        argv = ["check", *params, "--skip-disk", "--json", "--seat", "worker-472"]
        assert main([*argv, "--seat", "local-builder"]) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["coverage"]["HZM.SEATS"] == "PASS"
        assert out["coverage"]["HZM.PROFILE.knowledge_graph"] == "NOT_CHECKED"
        assert out["release_authorized"] is False
        assert main([*argv, "--seat", "undeclared-worker"]) == 1
        raw = capsys.readouterr().out
        assert "worker-472" not in raw and "undeclared-worker" not in raw
        assert json.loads(raw)["coverage"]["HZM.SEATS"] == "FAIL"
    assert path.read_text(encoding="utf-8") == original


def test_seat_lookup_requires_identity(capsys):
    lock = VALID_DIR / "zone-mission-lock.json"
    assert main(["check", str(lock), "--seat", "builder-a", "--json"]) == 3
    out = json.loads(capsys.readouterr().out)
    assert out["coverage"]["HZM.SEATS"] == "UNKNOWN"
    assert out["release_authorized"] is False


def test_seat_lookup_rejects_wrong_owner(tmp_path):
    identity = load_json_file(VALID_DIR / "human-identity-boundary.json")
    identity["human_did"] = identity["human_did"][:-1] + "A"
    path = tmp_path / "identity.json"
    path.write_text(json.dumps(identity), encoding="utf-8")
    result = run_check(
        VALID_DIR / "workspace-manifest.json",
        skip_disk=True,
        identity_path=path,
        seat_ids=["builder-a"],
    )
    assert result.status == "FAIL"
    assert result.coverage["HZM.SEATS"] != "PASS"


def test_zone_locks_reject_directory_prefix_containment_overlap(tmp_path):
    lock1 = load_json_file(VALID_DIR / "zone-mission-lock.json")
    lock1["mission_id"] = "OPEN-CORE__DIR-CLAIM__R01"
    lock1["owned_files"] = ["open-core/src"]
    lock1["shared_singletons"] = []

    lock2 = load_json_file(VALID_DIR / "zone-mission-lock.json")
    lock2["mission_id"] = "OPEN-CORE__FILE-CLAIM__R01"
    lock2["owned_files"] = ["open-core/src/validator.py"]
    lock2["shared_singletons"] = []

    p1 = tmp_path / "lock1.json"
    p2 = tmp_path / "lock2.json"
    p1.write_text(json.dumps(lock1), encoding="utf-8")
    p2.write_text(json.dumps(lock2), encoding="utf-8")

    result = run_check(p1, skip_disk=True, zone_lock_paths=[p2])
    assert result.status == "FAIL"
    assert result.coverage["HZM.LOCKS"] == "FAIL"
    assert any("conflicting mission ID or path ownership" in e for e in result.errors)
