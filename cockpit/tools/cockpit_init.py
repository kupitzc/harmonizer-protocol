#!/usr/bin/env python3
"""One-command Human AI Cockpit workspace bootstrapper (cockpit_init.py).

Sets up a clean, boundary-safe local cockpit workspace in under a minute:
  1. Validates ``HZM_ROOT`` is outside any existing Git repository (no accidental leaks).
  2. Declares ``private``, ``public``, and ``local-only`` boundaries in ``projects.json``
     and verifies no ``local-only`` directory is a Git repo and no ``private`` target sits
     inside a ``public`` target.
  3. Scaffolds ``audit_lane/``, ``START_HERE.md``, and the human campaign drop-box hub
     (``campaign_inbox.py init-hub``).
  4. Initializes the out-of-repo shared auth vault (``publish_gate.py init-vault``).
  5. Probes locally installed AI CLIs, GPU, and armed free-compute swarmers (zero tokens).
  6. Prints your exact copy-paste next steps: launch the Live RGB HUD, optional private
     Knowledge Mapper & Codify Your Cognition prompts, and public-push leak check.

Commands:
  python -B tools/cockpit_init.py                              # Interactive guided setup
  python -B tools/cockpit_init.py --root ~/my-cockpit --non-interactive
  python -B tools/cockpit_init.py --root ~/my-cockpit --private-repo ~/code/lab --public-repo ~/code/site --non-interactive
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import io
import json
import os
import shutil
import stat
import sys
from pathlib import Path
from typing import Any

import campaign_inbox
import free_swarm
import hzm_paths

SCHEMA_INIT = "harmonizer.cockpit_init.v1"

SHIM_MAP: tuple[tuple[str, str], ...] = (
    ("hzm-hud", "cockpit_hud.py"),
    ("hzm-init", "cockpit_init.py"),
    ("hzm-flag", "seat_flag.py"),
    ("hzm-where", "where.py"),
    ("hzm-bus", "seat_bus.py"),
    ("hzm-alloc", "alloc_watch.py"),
    ("hzm-freeze", "matrix_freeze.py"),
    ("hzm-commit", "seat_commit.py"),
    ("hzm-campaign", "campaign.py"),
    ("hzm-sync", "sync_tools.py"),
    ("hzm-bundle", "handoff_bundle.py"),
    ("hzm-invoke", "cross_invoke.py"),
    ("hzm-swarm", "free_swarm.py"),
    ("hzm-lean-verify", "lean_verify.py"),
    ("hzm-menu-check", "menu_check.py"),
    ("hzm-publish", "publish_gate.py"),
    ("hzm-inbox", "campaign_inbox.py"),
)

CLI_CANDIDATES: tuple[tuple[str, str], ...] = (
    ("claude", "Claude Code (Anthropic)"),
    ("codex", "Codex CLI (OpenAI)"),
    ("gemini", "Gemini CLI (Google)"),
    ("agy", "Antigravity CLI (Google)"),
    ("opencode", "OpenCode CLI (Multi-provider)"),
    ("ollama", "Ollama (Local GPU models)"),
    ("gh", "GitHub CLI (repo / release auth)"),
    ("git", "Git (version control & history checks)"),
)

START_HERE_TEMPLATE = """# Cockpit Start Here

This directory is your private `HZM_ROOT` workspace. Keep it outside every public Git
repository and outside public cloud sync folders.

## Boundaries (`projects.json`)
- **`private`**: working code, drafts, notes. Never copy secrets or `local-only` records here.
- **`public`**: public sites, packages, papers. Run `check_public_history.py` before pushing.
- **`local-only`**: personal/legal/medical/client records. Never initialize Git here.
- **Auth vault**: stored separately at `{vault}` (never inside `HZM_ROOT` or Git).
- **Personal profile**: keep Knowledge Mapper (`knowledge-map.md`, `knowledge-graph.json`)
  and Codify Your Cognition profiles strictly in your private OS account / private space.

## 30-Second Seat Scale-Up Loop (Every Prompt)
1. Align vocabulary via [Harmonizer Lexicon](https://github.com/kupitzc/harmonizer-lexicon) (`brief --terse`).
2. Read this file and fetch live state in one call (`hzm boot` or `seat_flag.py pickup --packet`):
   `python -B tools/seat_flag.py pickup --repo <project-id> --seat <seat> --packet`
3. For routine solo `gsd` edits (`D0`–`D1`) on uncontested files, edit, test, and commit directly. For multi-file, shared-file, `do-it-right`, or `beast` runs (`D2`–`D4`), plant an active run flag with declared `--depth`:
   `python -B tools/seat_flag.py start --repo <project-id> --seat <seat> --task "<task>" --mode gsd --role builder --depth D2 --json`
4. Read `audit_lane/LIVE_ALLOC.md` on big runs; build, test, thaw any freeze, and close the flag (pass `--alloc-pct <0-100>` if you observed a fresh quota reading):
   `python -B tools/seat_flag.py stop --repo <project-id> --seat <seat> --run-id <run_id> --knows "<verified>" --last-action "<done>"`
5. Commit named files with a record of who did what (any seat may commit for another; never self-audit):
   `python -B tools/seat_commit.py commit --repo <project-id> --by <seat> --built <seat> --files <paths> -m "<message>"`

## Daily Human Flow
- Drop rough ideas or seat directives (`For Claude: ...`, `@codex ...`) into `{inbox_file}`, then run:
  `python -B tools/campaign_inbox.py dispatch --purge`
- Launch your live RGB allocation, CPU/GPU, and campaign HUD anytime:
  `python -B tools/cockpit_hud.py --detach`
- Arm optional free-tier worker models for parallel sub-tasks:
  `python -B tools/free_swarm.py add-key --vendor groq`
"""


def _has_git_ancestor(path: Path) -> Path | None:
    cur = path.resolve()
    while True:
        if (cur / ".git").exists():
            return cur
        if cur.parent == cur:
            return None
        cur = cur.parent


def _reject_symlink_chain(path: Path) -> None:
    cur = path
    seen: set[Path] = set()
    while cur not in seen:
        seen.add(cur)
        if cur.exists() and (cur.is_symlink() or getattr(os.path, "isjunction", lambda _: False)(cur)):
            raise ValueError(f"Refusing symlink/junction path: {cur}")
        if cur.parent == cur:
            break
        cur = cur.parent


def _parse_project_spec(raw: str, root: Path, visibility: str) -> dict[str, Any]:
    """Parse ``PATH`` or ``ID=PATH`` into a normalized ``projects.json`` entry."""
    text = raw.strip()
    if not text:
        raise ValueError("Empty project path specification.")
    if "=" in text and not Path(text).exists():
        raw_id, raw_path = text.split("=", 1)
        pid = hzm_paths.clean_slug(raw_id.strip(), "project")
        path_text = raw_path.strip()
    else:
        path_text = text
        try:
            pid = hzm_paths.clean_slug(Path(path_text).name or "project", "project")
        except ValueError:
            # The folder name itself is not a usable ID (pattern or forbidden content, e.g. a
            # reserved word); the value is not echoed.
            raise ValueError("Folder name cannot be used as a project ID; pass ID=PATH instead.") from None

    p = Path(path_text).expanduser()
    resolved = (root / p).resolve() if not p.is_absolute() else p.resolve()
    _reject_symlink_chain(resolved)

    try:
        stored_path = resolved.relative_to(root.resolve()).as_posix()
    except ValueError:
        stored_path = resolved.as_posix()

    return {
        "id": pid,
        "path": stored_path,
        "resolved": resolved,
        "visibility": visibility,
    }


def _validate_boundaries(root: Path, entries: list[dict[str, Any]], vault: Path) -> list[str]:
    errors: list[str] = []
    root_res = root.resolve()
    git_parent = _has_git_ancestor(root_res)
    if git_parent is not None:
        errors.append(
            f"Refusing HZM_ROOT inside Git repository ({git_parent}). "
            "Place your cockpit workspace outside every Git repository."
        )

    vault_res = vault.resolve()
    if vault_res == root_res or vault_res.is_relative_to(root_res):
        errors.append(f"Refusing auth vault ({vault_res}) inside HZM_ROOT ({root_res}).")
    vault_git = _has_git_ancestor(vault_res)
    if vault_git is not None:
        errors.append(f"Refusing auth vault ({vault_res}) inside Git repository ({vault_git}).")

    public_paths = [e["resolved"] for e in entries if e["visibility"] == "public"]
    for e in entries:
        rp: Path = e["resolved"]
        vis = e["visibility"]
        if vis == "local-only":
            git_dir = _has_git_ancestor(rp)
            if git_dir is not None:
                errors.append(
                    f"Refusing local-only boundary {e['id']!r} ({rp}) inside Git repository ({git_dir})."
                )
        if vis in ("private", "local-only"):
            for pub in public_paths:
                if rp == pub or rp.is_relative_to(pub):
                    errors.append(
                        f"Boundary leak: {vis} target {e['id']!r} ({rp}) sits inside public target ({pub})."
                    )
    return errors


def _probe_environment(root: Path, vault: Path) -> dict[str, Any]:
    clis: dict[str, dict[str, Any]] = {}
    for cmd, desc in CLI_CANDIDATES:
        found = shutil.which(cmd)
        clis[cmd] = {"installed": bool(found), "description": desc}

    import cockpit_hud

    gpu = cockpit_hud._probe_nvidia_gpu()
    armed_free: list[str] = []
    for spec in sorted(free_swarm.VENDOR_CATALOG.values(), key=lambda s: s.priority):
        rv = free_swarm.resolve_vendor(spec.vendor_id, vault, probe_ollama=False)
        if rv.ready:
            armed_free.append(spec.vendor_id)
    return {
        "clis": clis,
        "installed_cli_count": sum(1 for c in clis.values() if c["installed"]),
        "gpu": gpu,
        "armed_free_vendors": armed_free,
    }


def _prompt_line(prompt: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    try:
        ans = input(f"{prompt}{suffix}: ").strip()
    except EOFError:
        return default
    return ans or default


def _render_hud_cmd(tool_path: Path, root: Path, vault: Path) -> str:
    return (
        "@echo off\r\n"
        "setlocal\r\n"
        f'if not defined HZM_ROOT set "HZM_ROOT={root}"\r\n'
        f'if not defined HZM_AUTH_DIR set "HZM_AUTH_DIR={vault}"\r\n'
        'if /I "%~1"=="stop" (\r\n'
        f'    python -B "{tool_path}" --stop\r\n'
        "    exit /b %ERRORLEVEL%\r\n"
        ")\r\n"
        'if /I "%~1"=="restart" (\r\n'
        "    shift\r\n"
        f'    python -B "{tool_path}" --restart %1 %2 %3 %4 %5 %6 %7 %8 %9\r\n'
        "    exit /b %ERRORLEVEL%\r\n"
        ")\r\n"
        'set "PASSTHROUGH=0"\r\n'
        "for %%A in (%*) do (\r\n"
        '    if /I "%%~A"=="--once" set "PASSTHROUGH=1"\r\n'
        '    if /I "%%~A"=="--fg" set "PASSTHROUGH=1"\r\n'
        '    if /I "%%~A"=="--foreground" set "PASSTHROUGH=1"\r\n'
        '    if /I "%%~A"=="--stop" set "PASSTHROUGH=1"\r\n'
        '    if /I "%%~A"=="--restart" set "PASSTHROUGH=1"\r\n'
        '    if /I "%%~A"=="--detach" set "PASSTHROUGH=1"\r\n'
        '    if /I "%%~A"=="-h" set "PASSTHROUGH=1"\r\n'
        '    if /I "%%~A"=="--help" set "PASSTHROUGH=1"\r\n'
        ")\r\n"
        'if "%PASSTHROUGH%"=="1" (\r\n'
        f'    python -B "{tool_path}" %*\r\n'
        "    exit /b %ERRORLEVEL%\r\n"
        ")\r\n"
        f'python -B "{tool_path}" --detach %*\r\n'
        "exit /b %ERRORLEVEL%\r\n"
    )


def _render_std_cmd(tool_path: Path, root: Path, vault: Path) -> str:
    return (
        "@echo off\r\n"
        f'if not defined HZM_ROOT set "HZM_ROOT={root}"\r\n'
        f'if not defined HZM_AUTH_DIR set "HZM_AUTH_DIR={vault}"\r\n'
        f'python -B "{tool_path}" %*\r\n'
        "exit /b %ERRORLEVEL%\r\n"
    )


def _render_hud_sh(tool_path: Path, root: Path, vault: Path) -> str:
    return (
        "#!/usr/bin/env sh\n"
        f': "${{HZM_ROOT:={root}}}"\n'
        f': "${{HZM_AUTH_DIR:={vault}}}"\n'
        "export HZM_ROOT HZM_AUTH_DIR\n"
        'if [ "$1" = "stop" ]; then shift; exec python3 -B "' + str(tool_path) + '" --stop "$@"; fi\n'
        'if [ "$1" = "restart" ]; then shift; exec python3 -B "' + str(tool_path) + '" --restart "$@"; fi\n'
        'for arg in "$@"; do\n'
        '  case "$arg" in\n'
        '    --once|--fg|--foreground|--stop|--restart|--detach|-h|--help)\n'
        f'      exec python3 -B "{tool_path}" "$@"\n'
        "      ;;\n"
        "  esac\n"
        "done\n"
        f'exec python3 -B "{tool_path}" --detach "$@"\n'
    )


def _render_std_sh(tool_path: Path, root: Path, vault: Path) -> str:
    return (
        "#!/usr/bin/env sh\n"
        f': "${{HZM_ROOT:={root}}}"\n'
        f': "${{HZM_AUTH_DIR:={vault}}}"\n'
        "export HZM_ROOT HZM_AUTH_DIR\n"
        f'exec python3 -B "{tool_path}" "$@"\n'
    )


def install_shims(
    *,
    tools_dir: Path,
    root: Path,
    vault: Path,
    bin_dir: Path,
    platform_name: str | None = None,
) -> dict[str, Any]:
    """Install global ``hzm-*`` wrapper commands into ``bin_dir`` (default ``~/.local/bin``)."""
    _reject_symlink_chain(bin_dir)
    bin_res = bin_dir.resolve()
    git_parent = _has_git_ancestor(bin_res)
    if git_parent is not None:
        raise ValueError(f"Refusing shim bin-dir inside Git repository ({git_parent}).")
    bin_res.mkdir(parents=True, exist_ok=True)
    is_win = (platform_name or os.name) == "nt"

    installed: list[str] = []
    for cmd_name, script_name in SHIM_MAP:
        tool_path = (tools_dir / script_name).resolve()
        if not tool_path.is_file():
            continue
        if is_win:
            target = bin_res / f"{cmd_name}.cmd"
            content = (
                _render_hud_cmd(tool_path, root, vault)
                if cmd_name == "hzm-hud"
                else _render_std_cmd(tool_path, root, vault)
            )
            target.write_bytes(content.encode("utf-8"))
        else:
            target = bin_res / cmd_name
            content = (
                _render_hud_sh(tool_path, root, vault)
                if cmd_name == "hzm-hud"
                else _render_std_sh(tool_path, root, vault)
            )
            target.write_text(content, encoding="utf-8", newline="\n")
            mode = target.stat().st_mode
            target.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        installed.append(cmd_name)
    return {"bin_dir": str(bin_res), "platform": "windows" if is_win else "posix", "commands": installed}


def persist_user_env(
    *,
    root: Path,
    vault: Path,
    bin_dir: Path,
    rc_file: Path | None = None,
) -> dict[str, Any]:
    """Persist ``HZM_ROOT``, ``HZM_AUTH_DIR``, and ``bin_dir`` on user PATH."""
    if os.name == "nt" and rc_file is None:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment", 0, winreg.KEY_READ | winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, "HZM_ROOT", 0, winreg.REG_SZ, str(root))
            winreg.SetValueEx(key, "HZM_AUTH_DIR", 0, winreg.REG_SZ, str(vault))
            try:
                cur_path, reg_type = winreg.QueryValueEx(key, "Path")
            except FileNotFoundError:
                cur_path, reg_type = "", winreg.REG_EXPAND_SZ
            parts = [p for p in str(cur_path).split(";") if p.strip()]
            bin_str = str(bin_dir.resolve())
            lower_parts = {p.rstrip("\\/").lower() for p in parts}
            path_added = False
            if bin_str.rstrip("\\/").lower() not in lower_parts:
                parts.append(bin_str)
                winreg.SetValueEx(key, "Path", 0, reg_type, ";".join(parts))
                path_added = True
        try:
            ctypes.windll.user32.SendMessageTimeoutW(0xFFFF, 0x001A, 0, "Environment", 0x0002, 1000, None)
        except (AttributeError, OSError):
            pass
        return {"backend": "winreg_hkcu", "path_added": path_added, "target": r"HKCU\Environment"}

    target = rc_file
    if target is None:
        shell = os.environ.get("SHELL", "").lower()
        if "zsh" in shell:
            target = Path.home() / ".zshrc"
        elif "bash" in shell:
            target = Path.home() / ".bashrc"
        else:
            target = Path.home() / ".profile"
    _reject_symlink_chain(target)
    marker_start = "# >>> harmonizer-cockpit >>>"
    marker_end = "# <<< harmonizer-cockpit <<<"
    block = (
        f"{marker_start}\n"
        f'export HZM_ROOT="{root}"\n'
        f'export HZM_AUTH_DIR="{vault}"\n'
        f'case ":$PATH:" in *":{bin_dir.resolve()}:"*) ;; *) export PATH="{bin_dir.resolve()}:$PATH" ;; esac\n'
        f"{marker_end}\n"
    )
    existing = target.read_text(encoding="utf-8") if target.is_file() else ""
    if marker_start in existing and marker_end in existing:
        pre = existing.split(marker_start, 1)[0]
        post = existing.split(marker_end, 1)[1].lstrip("\r\n")
        updated = pre.rstrip("\n") + ("\n\n" if pre.strip() else "") + block + post
    else:
        updated = existing.rstrip("\n") + ("\n\n" if existing.strip() else "") + block
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(updated, encoding="utf-8", newline="\n")
    return {"backend": "shell_rc", "path_added": True, "target": str(target)}


def _collect_interactive_args(
    args: argparse.Namespace,
) -> tuple[Path, Path, list[str], list[str], list[str], bool, bool]:
    print("\n=== Human AI Cockpit — 60-Second Setup ===\n")
    default_root = args.root or os.environ.get("HZM_ROOT") or str(Path.home() / "hzm-cockpit")
    root_raw = _prompt_line("1) Private cockpit workspace root (HZM_ROOT, outside Git)", default_root)
    root = Path(root_raw).expanduser().resolve()

    default_vault = args.vault or os.environ.get("HZM_AUTH_DIR") or str(Path.home() / ".config" / "hzm-auth")
    vault_raw = _prompt_line("2) Out-of-repo auth vault path (HZM_AUTH_DIR)", default_vault)
    vault = Path(vault_raw).expanduser().resolve()

    priv = list(args.private_repo or [])
    if not priv:
        p_raw = _prompt_line(
            "3) Private project repo/folder path (comma-separated, or Enter for starter 'projects/private-lab')",
            "projects/private-lab",
        )
        priv = [x.strip() for x in p_raw.split(",") if x.strip()]

    pub = list(args.public_repo or [])
    if not pub:
        pub_raw = _prompt_line(
            "4) Public repo/site path (comma-separated, or 'none' to skip)",
            "projects/public-site",
        )
        if pub_raw.lower() != "none":
            pub = [x.strip() for x in pub_raw.split(",") if x.strip()]

    loc = list(args.local_only or [])
    if not loc:
        loc_raw = _prompt_line(
            "5) Local-only sensitive vault folder (never Git; or 'none' to skip)",
            "vault=local_private",
        )
        if loc_raw.lower() != "none":
            loc = [x.strip() for x in loc_raw.split(",") if x.strip()]

    install_flag = bool(args.install_shims or args.floodgates)
    launch_hud = bool(args.floodgates and not args.no_launch_hud)
    if not install_flag:
        mode_raw = _prompt_line(
            "6) Setup style: [1] Manual copy-paste (zero shell/PATH edits) or "
            "[2] Open the floodgates (install global hzm-* commands + persist env vars + launch HUD)",
            "1",
        )
        if mode_raw.strip().lower() in ("2", "y", "yes", "floodgates", "auto"):
            install_flag = True
            launch_hud = not args.no_launch_hud

    return root, vault, priv, pub, loc, install_flag, launch_hud


def bootstrap_workspace(
    *,
    root: Path,
    vault: Path,
    private_specs: list[str],
    public_specs: list[str],
    local_only_specs: list[str],
    owner_seat: str = "owner",
    inbox_file: str = campaign_inbox.DEFAULT_INBOX_FILENAME,
    create_missing_dirs: bool = True,
    force_start_here: bool = False,
) -> dict[str, Any]:
    _reject_symlink_chain(root)
    _reject_symlink_chain(vault)

    entries: list[dict[str, Any]] = []
    for raw in private_specs:
        entries.append(_parse_project_spec(raw, root, "private"))
    for raw in public_specs:
        entries.append(_parse_project_spec(raw, root, "public"))
    for raw in local_only_specs:
        entries.append(_parse_project_spec(raw, root, "local-only"))

    # Deduplicate IDs deterministically
    seen_ids: dict[str, int] = {}
    for e in entries:
        base = e["id"]
        n = seen_ids.get(base, 0)
        seen_ids[base] = n + 1
        if n > 0:
            e["id"] = f"{base}-{n + 1}"

    errors = _validate_boundaries(root, entries, vault)
    if errors:
        raise ValueError("; ".join(errors))

    root.mkdir(parents=True, exist_ok=True)
    (root / "audit_lane").mkdir(parents=True, exist_ok=True)

    created_dirs: list[str] = []
    for e in entries:
        rp: Path = e["resolved"]
        if create_missing_dirs and not rp.exists():
            rp.mkdir(parents=True, exist_ok=True)
            created_dirs.append(str(rp))

    # Merge into projects.json without dropping existing entries
    pjson = root / "projects.json"
    existing_rows: list[dict[str, Any]] = []
    if pjson.is_file():
        try:
            loaded = json.loads(pjson.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("projects"), list):
                existing_rows = [r for r in loaded["projects"] if isinstance(r, dict)]
        except ValueError:
            existing_rows = []
    by_id: dict[str, dict[str, Any]] = {str(r.get("id")): r for r in existing_rows if r.get("id")}
    for e in entries:
        by_id[e["id"]] = {"id": e["id"], "path": e["path"], "visibility": e["visibility"]}
    hzm_paths.atomic_write_json(pjson, {"projects": list(by_id.values())})

    # Write START_HERE.md if missing or forced
    start_here = root / "START_HERE.md"
    start_here_created = False
    if force_start_here or not start_here.exists():
        start_here.write_text(
            START_HERE_TEMPLATE.format(vault=vault.as_posix(), inbox_file=inbox_file),
            encoding="utf-8",
            newline="\n",
        )
        start_here_created = True

    # Initialize human campaign drop-box hub quietly
    with contextlib.redirect_stdout(io.StringIO()):
        campaign_inbox.main(
            [
                "--root",
                str(root),
                "--inbox",
                inbox_file,
                "init-hub",
                "--owner-seat",
                owner_seat,
                "--json",
            ]
        )

    # Initialize locked auth vault outside HZM_ROOT and outside Git
    import publish_gate

    with contextlib.redirect_stdout(io.StringIO()):
        publish_gate.main(
            [
                "--root",
                str(root),
                "--vault",
                str(vault),
                "init-vault",
                "--json",
            ]
        )

    probe = _probe_environment(root, vault)
    return {
        "schema": SCHEMA_INIT,
        "status": "READY",
        "root": str(root),
        "vault": str(vault),
        "projects_json": str(pjson),
        "project_count": len(by_id),
        "projects": list(by_id.values()),
        "start_here": str(start_here),
        "start_here_created": start_here_created,
        "inbox_file": str(root / inbox_file),
        "created_dirs": created_dirs,
        "probe": probe,
    }


def _print_activation_guide(result: dict[str, Any]) -> None:
    root = result["root"]
    vault = result["vault"]
    probe = result["probe"]
    is_win = os.name == "nt"

    print("\n=== Cockpit Initialized & Boundary-Checked ===")
    print(f"  HZM_ROOT     : {root}")
    print(f"  HZM_AUTH_DIR : {vault} (locked outside workspace & Git)")
    print(f"  Projects     : {result['project_count']} registered in projects.json")
    for row in result["projects"]:
        print(f"    - {row['id']:20s} [{row['visibility']:10s}] -> {row['path']}")

    installed = [k for k, v in probe["clis"].items() if v["installed"]]
    missing = [k for k, v in probe["clis"].items() if not v["installed"]]
    print(f"\nDetected local CLIs ({len(installed)}/{len(probe['clis'])}): {', '.join(installed) or 'none'}")
    if missing:
        print(f"  Optional not on PATH: {', '.join(missing)}")
    gpu = probe["gpu"]
    if gpu.get("available"):
        print(f"Detected GPU: {gpu['name']} ({gpu['vram_total_mib'] // 1024} GB VRAM)")
    print(f"Armed free-compute swarmers: {', '.join(probe['armed_free_vendors']) or 'none yet'}")

    print("\n=== Next Steps — Activate the Science Machine ===")
    shims = result.get("shims")
    env_persisted = result.get("env_persisted")
    if shims:
        print(f"1. Global shims installed in {shims['bin_dir']}: {', '.join(shims['commands'])}")
        if env_persisted:
            print(f"   Environment persisted via {env_persisted['backend']} ({env_persisted['target']}). Open a new shell to use them anywhere.")
        print("\n2. Live RGB Alloc, CPU/GPU & Campaign HUD:")
        if result.get("hud_launched"):
            print("   Already launched silently at http://127.0.0.1:8787/  (run `hzm-hud stop` anytime)")
        else:
            print("   hzm-hud")
        print("\n3. (Optional) Arm free-tier worker models & publish domains:")
        print("   hzm-swarm add-key --vendor groq")
        print("   hzm-publish probe")
    else:
        if is_win:
            print("1. Persist environment variables (PowerShell) — or re-run with `--floodgates` to automate:")
            print(f'   [Environment]::SetEnvironmentVariable("HZM_ROOT", "{root}", "User")')
            print(f'   [Environment]::SetEnvironmentVariable("HZM_AUTH_DIR", "{vault}", "User")')
        else:
            print("1. Add to ~/.bashrc or ~/.zshrc — or re-run with `--floodgates` to automate:")
            print(f'   export HZM_ROOT="{root}"')
            print(f'   export HZM_AUTH_DIR="{vault}"')

        print("\n2. Launch your live RGB Alloc, CPU/GPU & Campaign HUD:")
        print("   python -B tools/cockpit_hud.py --detach")

        print("\n3. (Optional) Arm free-tier worker models & publish domains:")
        print("   python -B tools/free_swarm.py add-key --vendor groq")
        print("   python -B tools/publish_gate.py probe")

    print("\n4. (Optional, PRIVATE session only) Calibrate your personal Knowledge Map & Cognition:")
    print("   Paste into a private AI chat with access to skills/knowledge-mapper/SKILL.md:")
    print('   > "Read skills/knowledge-mapper/SKILL.md and skills/codify-your-cognition/SKILL.md.')
    print('   >  Interview me in Build Mode to map what I know, what is rusty, and what I take')
    print('   >  on trust. Confirm each claim with me and save ONLY in my private space."')

    print("\n5. Before any public repo push, verify zero private paths leaked into Git history:")
    print("   python -B tools/check_public_history.py /path/to/your-public-repo")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="cockpit_init.py",
        description="One-command Human AI Cockpit workspace setup (manual copy-paste OR --floodgates full auto).",
    )
    ap.add_argument("--root", default=None, help="Target private cockpit workspace root (HZM_ROOT).")
    ap.add_argument("--vault", default=None, help="Out-of-repo auth vault directory (HZM_AUTH_DIR).")
    ap.add_argument(
        "--private-repo",
        action="append",
        default=[],
        help="Private repo/folder path (or id=path). Repeatable.",
    )
    ap.add_argument(
        "--public-repo",
        action="append",
        default=[],
        help="Public repo/folder path (or id=path). Repeatable.",
    )
    ap.add_argument(
        "--local-only",
        action="append",
        default=[],
        help="Local-only sensitive folder path (never Git). Repeatable.",
    )
    ap.add_argument("--owner-seat", default="owner", help="Human owner label for campaign_inbox (default: owner).")
    ap.add_argument(
        "--inbox-file",
        default=campaign_inbox.DEFAULT_INBOX_FILENAME,
        help="Root human drop-box filename.",
    )
    ap.add_argument(
        "--install-shims",
        action="store_true",
        help="Opt-in: install global hzm-* commands into --bin-dir and persist HZM_ROOT/HZM_AUTH_DIR.",
    )
    ap.add_argument(
        "--floodgates",
        action="store_true",
        help="Opt-in full automation: install global hzm-* shims, persist env/PATH, and launch silent HUD.",
    )
    ap.add_argument(
        "--bin-dir",
        default=None,
        help="Target bin directory for --install-shims (default: ~/.local/bin).",
    )
    ap.add_argument(
        "--no-persist-env",
        action="store_true",
        help="With --install-shims, write shims only without modifying shell rc or Windows Registry.",
    )
    ap.add_argument(
        "--no-launch-hud",
        action="store_true",
        help="With --floodgates, skip auto-launching the background HUD.",
    )
    ap.add_argument("--non-interactive", action="store_true", help="Do not prompt; use flags and safe defaults.")
    ap.add_argument("--no-create-dirs", action="store_true", help="Do not create missing project directories.")
    ap.add_argument("--force-start-here", action="store_true", help="Overwrite existing START_HERE.md.")
    ap.add_argument("--json", action="store_true", help="Emit structured JSON output.")
    return ap


def main(argv: list[str] | None = None) -> int:
    hzm_paths.use_utf8_output()
    ap = build_parser()
    args = ap.parse_args(argv)

    if args.non_interactive or args.json:
        root_raw = args.root or os.environ.get("HZM_ROOT") or str(Path.home() / "hzm-cockpit")
        vault_raw = args.vault or os.environ.get("HZM_AUTH_DIR") or str(Path.home() / ".config" / "hzm-auth")
        root = Path(root_raw).expanduser().resolve()
        vault = Path(vault_raw).expanduser().resolve()
        priv = list(args.private_repo or []) or (["projects/private-lab"] if not (args.public_repo or args.local_only) else [])
        pub = list(args.public_repo or [])
        loc = list(args.local_only or []) or (["vault=local_private"] if not (args.private_repo or args.public_repo) else [])
        do_shims = bool(args.install_shims or args.floodgates)
        do_hud = bool(args.floodgates and not args.no_launch_hud and not args.json)
    else:
        root, vault, priv, pub, loc, do_shims, do_hud = _collect_interactive_args(args)

    try:
        result = bootstrap_workspace(
            root=root,
            vault=vault,
            private_specs=priv,
            public_specs=pub,
            local_only_specs=loc,
            owner_seat=args.owner_seat,
            inbox_file=args.inbox_file,
            create_missing_dirs=not args.no_create_dirs,
            force_start_here=args.force_start_here,
        )
        if do_shims:
            bin_dir = Path(args.bin_dir).expanduser().resolve() if args.bin_dir else (Path.home() / ".local" / "bin")
            result["shims"] = install_shims(
                tools_dir=Path(__file__).resolve().parent,
                root=root,
                vault=vault,
                bin_dir=bin_dir,
            )
            if not args.no_persist_env:
                result["env_persisted"] = persist_user_env(root=root, vault=vault, bin_dir=bin_dir)
        if do_hud:
            import cockpit_hud

            with contextlib.redirect_stdout(io.StringIO()):
                rc_hud = cockpit_hud._spawn_detached(
                    root, cockpit_hud.DEFAULT_HOST, cockpit_hud.DEFAULT_PORT, open_browser=True
                )
            result["hud_launched"] = rc_hud == 0
    except ValueError as exc:
        if args.json:
            print(json.dumps({"schema": SCHEMA_INIT, "status": "FAIL", "error": str(exc)}, indent=2))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        _print_activation_guide(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
