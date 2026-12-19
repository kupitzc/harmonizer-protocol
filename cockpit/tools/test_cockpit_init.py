"""Unit tests for cockpit/tools/cockpit_init.py (zero network, isolated tmp_path)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import cockpit_hud
import cockpit_init


def test_non_interactive_bootstrap_creates_workspace_vault_and_hub(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "my_cockpit"
    vault = tmp_path / "my_vault"
    monkeypatch.setattr(cockpit_hud, "_probe_nvidia_gpu", lambda: {"available": False})

    rc = cockpit_init.main(
        [
            "--root",
            str(root),
            "--vault",
            str(vault),
            "--private-repo",
            "lab=projects/private-lab",
            "--public-repo",
            "site=projects/public-site",
            "--local-only",
            "vault=local_private",
            "--non-interactive",
            "--json",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "READY"
    assert payload["project_count"] == 3
    by_id = {r["id"]: r for r in payload["projects"]}
    assert by_id["lab"]["visibility"] == "private"
    assert by_id["site"]["visibility"] == "public"
    assert by_id["vault"]["visibility"] == "local-only"

    # Expected files created cleanly
    assert (root / "projects.json").is_file()
    assert (root / "START_HERE.md").is_file()
    assert (root / "audit_lane").is_dir()
    assert (root / "human-project-management" / "routing.json").is_file()
    assert (root / "active-campaign-plans.txt").is_file()
    assert (vault / "README.txt").is_file()


def test_refuses_root_inside_git_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    git_repo = tmp_path / "some_repo"
    (git_repo / ".git").mkdir(parents=True)
    root = git_repo / "nested_cockpit"
    vault = tmp_path / "vault"
    monkeypatch.setattr(cockpit_hud, "_probe_nvidia_gpu", lambda: {"available": False})

    rc = cockpit_init.main(["--root", str(root), "--vault", str(vault), "--non-interactive"])
    assert rc == 2
    assert "inside Git repository" in capsys.readouterr().err


def test_refuses_private_inside_public_and_local_only_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "ws"
    vault = tmp_path / "vault"
    pub = tmp_path / "pub_site"
    pub.mkdir()
    leaked_priv = pub / "secret_notes"
    leaked_priv.mkdir()
    monkeypatch.setattr(cockpit_hud, "_probe_nvidia_gpu", lambda: {"available": False})

    rc = cockpit_init.main(
        [
            "--root",
            str(root),
            "--vault",
            str(vault),
            "--public-repo",
            str(pub),
            "--private-repo",
            str(leaked_priv),
            "--non-interactive",
        ]
    )
    assert rc == 2
    assert "Boundary leak" in capsys.readouterr().err

    # Also refuse local-only inside a git repository
    local_git = tmp_path / "sensitive_git"
    (local_git / ".git").mkdir(parents=True)
    rc2 = cockpit_init.main(
        [
            "--root",
            str(root),
            "--vault",
            str(vault),
            "--local-only",
            str(local_git),
            "--non-interactive",
        ]
    )
    assert rc2 == 2
    assert "local-only boundary" in capsys.readouterr().err


def test_refuses_vault_inside_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "ws"
    bad_vault = root / "secrets_inside_ws"
    monkeypatch.setattr(cockpit_hud, "_probe_nvidia_gpu", lambda: {"available": False})

    rc = cockpit_init.main(["--root", str(root), "--vault", str(bad_vault), "--non-interactive"])
    assert rc == 2
    assert "inside HZM_ROOT" in capsys.readouterr().err


def test_install_shims_windows_posix_and_idempotent_shell_rc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "ws"
    vault = tmp_path / "vault"
    win_bin = tmp_path / "win_bin"
    posix_bin = tmp_path / "posix_bin"
    monkeypatch.setattr(cockpit_hud, "_probe_nvidia_gpu", lambda: {"available": False})

    # Opt-in --install-shims with --no-persist-env (zero Registry / host rc mutation!)
    rc = cockpit_init.main(
        [
            "--root",
            str(root),
            "--vault",
            str(vault),
            "--install-shims",
            "--bin-dir",
            str(win_bin),
            "--no-persist-env",
            "--non-interactive",
            "--json",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert "hzm-hud" in payload["shims"]["commands"]
    assert "hzm-swarm" in payload["shims"]["commands"]
    assert ("hzm-menu-check", "menu_check.py") in cockpit_init.SHIM_MAP
    if (TOOLS_DIR / "menu_check.py").is_file():
        assert "hzm-menu-check" in payload["shims"]["commands"]
    assert "env_persisted" not in payload

    # Explicit POSIX shim generation check
    posix_res = cockpit_init.install_shims(
        tools_dir=TOOLS_DIR,
        root=root,
        vault=vault,
        bin_dir=posix_bin,
        platform_name="posix",
    )
    assert posix_res["platform"] == "posix"
    hud_sh = (posix_bin / "hzm-hud").read_text(encoding="utf-8")
    assert "--detach" in hud_sh and "cockpit_hud.py" in hud_sh
    if (TOOLS_DIR / "menu_check.py").is_file():
        assert "menu_check.py" in (posix_bin / "hzm-menu-check").read_text(encoding="utf-8")
    else:
        synth_tools = tmp_path / "synth_tools"
        synth_tools.mkdir()
        (synth_tools / "menu_check.py").write_text("# stub\n", encoding="utf-8")
        synth_bin = tmp_path / "synth_bin"
        synth_res = cockpit_init.install_shims(
            tools_dir=synth_tools,
            root=root,
            vault=vault,
            bin_dir=synth_bin,
            platform_name="posix",
        )
        assert "hzm-menu-check" in synth_res["commands"]
        assert "menu_check.py" in (synth_bin / "hzm-menu-check").read_text(encoding="utf-8")

    # Explicit Windows shim generation check
    win_res = cockpit_init.install_shims(
        tools_dir=TOOLS_DIR,
        root=root,
        vault=vault,
        bin_dir=win_bin,
        platform_name="nt",
    )
    assert win_res["platform"] == "windows"
    hud_cmd = (win_bin / "hzm-hud.cmd").read_text(encoding="utf-8")
    assert "--detach" in hud_cmd and "--stop" in hud_cmd
    if (TOOLS_DIR / "menu_check.py").is_file():
        assert "menu_check.py" in (win_bin / "hzm-menu-check.cmd").read_text(encoding="utf-8")
    else:
        synth_win = tmp_path / "synth_win"
        cockpit_init.install_shims(
            tools_dir=tmp_path / "synth_tools",
            root=root,
            vault=vault,
            bin_dir=synth_win,
            platform_name="nt",
        )
        assert "menu_check.py" in (synth_win / "hzm-menu-check.cmd").read_text(encoding="utf-8")

    # Refuse bin-dir inside a Git repository
    bad_git = tmp_path / "git_bin"
    (bad_git / ".git").mkdir(parents=True)
    with pytest.raises(ValueError, match="inside Git repository"):
        cockpit_init.install_shims(
            tools_dir=TOOLS_DIR,
            root=root,
            vault=vault,
            bin_dir=bad_git / "bin",
        )

    # Idempotent POSIX shell rc persistence (updating twice writes block once)
    rc_file = tmp_path / ".bashrc"
    rc_file.write_text("# user alias\nalias ll='ls -la'\n", encoding="utf-8")
    cockpit_init.persist_user_env(root=root, vault=vault, bin_dir=posix_bin, rc_file=rc_file)
    cockpit_init.persist_user_env(root=root, vault=vault, bin_dir=posix_bin, rc_file=rc_file)
    rc_text = rc_file.read_text(encoding="utf-8")
    assert rc_text.count("# >>> harmonizer-cockpit >>>") == 1
    assert "alias ll='ls -la'" in rc_text
    assert str(root) in rc_text


def test_lazy_imports_defer_publish_gate_and_cockpit_hud() -> None:
    import subprocess

    code = (
        f"import sys; sys.path.insert(0, {str(TOOLS_DIR)!r}); "
        "import cockpit_init; "
        "assert 'publish_gate' not in sys.modules, 'publish_gate eagerly imported'; "
        "assert 'cockpit_hud' not in sys.modules, 'cockpit_hud eagerly imported'; "
        "assert ('hzm-menu-check', 'menu_check.py') in cockpit_init.SHIM_MAP; "
        "print('LAZY_IMPORT_OK')"
    )
    proc = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True, check=True)
    assert "LAZY_IMPORT_OK" in proc.stdout


def test_default_local_only_vault_gets_a_clean_id_and_bad_folder_ids_need_id_eq_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cockpit_hud, "_probe_nvidia_gpu", lambda: {"available": False})
    root, vault = tmp_path / "cockpit", tmp_path / "vault"
    rc = cockpit_init.main(["--root", str(root), "--vault", str(vault), "--non-interactive", "--json"])
    assert rc == 0, capsys.readouterr().err
    capsys.readouterr()
    rows = json.loads((root / "projects.json").read_text(encoding="utf-8"))["projects"]
    local = [r for r in rows if str(r.get("visibility")).replace("-", "_") == "local_only"]
    assert [(r["id"], r["path"]) for r in local] == [("vault", "local_private")]
    # The bare folder name is a reserved word, so it cannot be an ID; the error says how to fix it.
    rc = cockpit_init.main(["--root", str(tmp_path / "c2"), "--vault", str(tmp_path / "v2"),
                            "--local-only", "local_private", "--non-interactive"])
    err = capsys.readouterr().err
    assert rc == 2 and "ID=PATH" in err and "local_private" not in err
