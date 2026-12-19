#!/usr/bin/env python3
"""Platform- and format-agnostic cross-seat invocation engine (harmonizer.invoke_receipt.v1).

Supports heterogeneous CLIs, local models, HTTP services, custom command templates, and
CLI-less web/desktop seats through one normalized envelope and receipt format.

Built-in drivers:
  claude_cli        Claude Code CLI (`claude -p --output-format json`)
  codex_cli         Native OpenAI Codex CLI (`codex exec --json -o <file> -`)
  wsl_codex_cli     OpenAI Codex CLI inside WSL (auto Windows <-> /mnt/<drive> translation)
  agy_cli           Antigravity CLI (`agy -p --output-format json`)
  agy_service       Antigravity local ConversationService HTTP+JSON API
  gemini_cli        Google Gemini CLI (`gemini -p "" --output-format json`)
  opencode_cli      OpenCode multi-provider CLI (`opencode run --format json`)
  aider_cli         Aider Git-native CLI (`aider --message-file <file> --yes-always`)
  openai_compat_api Direct OpenAI-compatible HTTP API (DeepSeek, OpenRouter, xAI Grok, Groq, Fireworks, Kimi, local Ollama)
  ollama_cli        Local Ollama CLI (`ollama run <model>`, hosting=local)
  command           Universal argv template for any future CLI/API wrapper (no shell=True)
  mailbox_bridge    CLI-less / web / desktop seat fallback via seat_bus copy-paste packet

Safety invariants:
- Explicit human direction required (`--authorized-by <human>` or `HZM_AUTHORIZED_BY`) for live runs.
- Defaults strictly to `--mode read-only`.
- Local-only repos (`visibility=local_only`) hard-block cloud/hosted drivers (exit 4).
- Auditor role (`--role auditor`) enforces read-only, `max_nested=0`, and cross-model family disjointness.
- Hard depth cap (`HZM_CALL_DEPTH` / `--max-depth`) prevents runaway recursion / ping-pong.
- All prompts travel over stdin or prompt files — zero `shell=True`, zero Windows argv truncation.

Usage:
  python -B tools/cross_invoke.py probe [--json]
  python -B tools/cross_invoke.py register --seat mira --driver wsl_codex_cli --model-family openai ...
  python -B tools/cross_invoke.py invoke --from neon --to claude --repo my-app \
      --authorized-by human --mode read-only --prompt "Audit tools/seat_bus.py" [--dry-run] [--json]
  python -B tools/cross_invoke.py runs [RUN_ID] [--active] [--limit N] [--json]

Live status: every live run writes .hzm/runs/<run_id>/status.json
(queued -> started -> working heartbeat -> done | timeout | failed) and threads a short
"received, started" system note onto the bus request; see run_status.py.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import alloc_watch
import hzm_paths
import project_guide
import run_status
import seat_bus
from hzm_paths import (
    GLOBAL_REPO_ID,
    FixedMessageError,
    InputRefusedError,
    OperationRefusedError,
    SafeArgumentParser,
    adapters_registry_path,
    atomic_write_json,
    check_safe_text,
    clean_channel,
    clean_repo_id,
    clean_seat,
    clean_slug,
    cli_error_text,
    discover_root,
    ensure_index,
    has_forbidden_text,
    is_local_only_path,
    load_projects_index,
    outbound_gate,
    outbound_repo_id,
    redact_clip,
    redact_secrets,
    redacting_output,
    refuse_forbidden_inputs,
    resolve_repo_in,
    runs_dir,
    use_utf8_output,
    utc_compact_str,
    utc_now_str,
    win_to_wsl_path,
)
from run_status import bounded_json_loads

REGISTRY_SCHEMA = "harmonizer.adapter_registry.v1"
_ALLOC_BLOCK_MESSAGES = {
    None: "Allocation guard blocked the target seat (see hzm-alloc).",
    "EXHAUSTED": "Allocation guard blocked the target seat: allocation is EXHAUSTED (see hzm-alloc).",
    "CRITICAL": "Allocation guard blocked the target seat: allocation is CRITICAL (see hzm-alloc).",
    "WARN": "Allocation guard blocked the target seat: allocation is WARN (see hzm-alloc).",
}
_ADAPTER_STRICT_FIELDS = ("seat", "model", "model_family", "base_url", "api_key_env", "notes", "hosting", "driver")
_PARENT_RUN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{3,159}$")


def _owned_form_refused(value: str) -> bool:
    """True for any form owned_files may not take: absolute, drive, UNC, a colon, or a leading ~."""
    unified = value.replace("\\", "/")
    return (_is_abs_any_path(value) or _is_abs_any_path(unified) or ":" in unified
            or unified.startswith("~"))


def _normalize_owned_files(files: list[Any] | None, repo_path: Path) -> list[str]:
    """Owned files are repository-relative POSIX paths that stay inside the repository.

    Each entry is stripped and normalized, and the refused forms (absolute, drive, UNC, ``~`` and
    any ``..`` segment) are checked on the raw entry AND on the normalized result. An explicitly
    supplied scope (including an empty list) that names nothing is refused; ``None`` means omitted.
    """
    from pathlib import PurePosixPath

    if files is None:
        return []
    out: list[str] = []
    base = repo_path.resolve()
    for item in files:
        raw = str(item).strip()
        if not raw:
            continue
        if _owned_form_refused(raw):
            raise InputRefusedError("owned_files must be repository-relative paths.")
        parts = PurePosixPath(raw.replace("\\", "/")).parts
        if any(p.strip() == ".." for p in parts):
            raise InputRefusedError("owned_files may not contain '..' segments.")
        rel = PurePosixPath(*[p for p in parts if p.strip() not in (".", "")])
        norm = rel.as_posix() if rel.parts else ""
        if not norm or _owned_form_refused(norm) or any(p.strip() == ".." for p in rel.parts):
            raise InputRefusedError("owned_files must be repository-relative paths.")
        if not (base / Path(*rel.parts)).resolve().is_relative_to(base):
            raise InputRefusedError("owned_files must stay inside the repository.")
        out.append(norm)
    if not out:
        # None means "no scope given"; an explicit list (even []) that names no file is refused,
        # because an empty scope would otherwise read as "unscoped".
        raise InputRefusedError("owned_files was given but names no file; omit it or name files.")
    return out


def _is_abs_any_path(raw: str) -> bool:
    from pathlib import PurePosixPath, PureWindowsPath

    return bool(raw) and (PurePosixPath(raw).is_absolute() or PureWindowsPath(raw).is_absolute()
                          or bool(PureWindowsPath(raw).drive) or raw.startswith(("\\", "/", "~")))
RECEIPT_SCHEMA = "harmonizer.invoke_receipt.v1"

VALID_DRIVERS = (
    "claude_cli",
    "codex_cli",
    "wsl_codex_cli",
    "agy_cli",
    "agy_service",
    "gemini_cli",
    "opencode_cli",
    "aider_cli",
    "openai_compat_api",
    "ollama_cli",
    "command",
    "mailbox_bridge",
)
VALID_MODES = ("read-only", "workspace-write")
VALID_ROLES = ("worker", "builder", "auditor", "third_man", "watchman", "advisor")
VALID_HOSTINGS = ("cloud", "local", "manual")
VALID_GUIDE_MODES = ("auto", "inline", "ref", "none")
PROMPT_BUDGET_WARN_BYTES = 16384
BUS_PROMPT_COMPACT_CHARS = 4096
BUS_PROMPT_PREVIEW_CHARS = 1500
DEFAULT_TIMEOUT_SEC = 300
INCURSION_DEPTH_PROFILES: dict[str, dict[str, Any]] = {
    "D0": {"timeout_sec": 60, "guide_mode": "none"},
    "D1": {"timeout_sec": 120, "guide_mode": "ref"},
    "D2": {"timeout_sec": 180, "guide_mode": "ref"},
    "D3": {"timeout_sec": 300, "guide_mode": "auto"},
}
VALID_INCURSION_DEPTHS = tuple(INCURSION_DEPTH_PROFILES.keys())
LOCAL_DISK_DRIVERS = frozenset(
    {"claude_cli", "codex_cli", "wsl_codex_cli", "agy_cli", "gemini_cli", "opencode_cli", "aider_cli"}
)
ENFORCEABLE_READ_ONLY_DRIVERS = frozenset(
    {"claude_cli", "codex_cli", "wsl_codex_cli", "agy_cli", "openai_compat_api", "ollama_cli", "mailbox_bridge"}
)
HARD_MAX_DEPTH = 4
DEFAULT_MAX_DEPTH = 2

BUILTIN_OPENAI_COMPAT_SEATS: tuple[tuple[str, str, str, str, str, str], ...] = (
    ("deepseek", "https://api.deepseek.com/v1", "DEEPSEEK_API_KEY", "deepseek-reasoner", "deepseek",
     "DeepSeek Direct API (read-only auditor; set DEEPSEEK_API_KEY)"),
    ("openrouter", "https://openrouter.ai/api/v1", "OPENROUTER_API_KEY", "deepseek/deepseek-r1", "openrouter",
     "OpenRouter multi-model gateway (read-only auditor; set OPENROUTER_API_KEY)"),
    ("openrouter-free", "https://openrouter.ai/api/v1", "OPENROUTER_API_KEY", "openrouter/free", "openrouter",
     "OpenRouter :free pool auto-router (set OPENROUTER_API_KEY)"),
    ("grok", "https://api.x.ai/v1", "XAI_API_KEY", "grok-4", "xai",
     "xAI Grok API (read-only auditor; set XAI_API_KEY)"),
    ("groq", "https://api.groq.com/openai/v1", "GROQ_API_KEY", "openai/gpt-oss-120b", "groq",
     "Groq LPU free/fast inference API (set GROQ_API_KEY)"),
    ("cerebras", "https://api.cerebras.ai/v1", "CEREBRAS_API_KEY", "gpt-oss-120b", "cerebras",
     "Cerebras wafer-scale free inference API (set CEREBRAS_API_KEY)"),
    ("gemini-free", "https://generativelanguage.googleapis.com/v1beta/openai", "GEMINI_API_KEY", "gemini-3.5-flash-lite", "google",
     "Google AI Studio free tier (public-safe tasks only; set GEMINI_API_KEY)"),
    ("nvidia-nim", "https://integrate.api.nvidia.com/v1", "NVIDIA_API_KEY", "meta/llama-3.3-70b-instruct", "nvidia",
     "NVIDIA NIM free developer prototyping API (set NVIDIA_API_KEY)"),
    ("huggingface", "https://router.huggingface.co/v1", "HF_TOKEN", "Qwen/Qwen2.5-Coder-32B-Instruct", "huggingface",
     "Hugging Face Inference Router free tier (set HF_TOKEN)"),
    ("mistral-free", "https://api.mistral.ai/v1", "MISTRAL_API_KEY", "mistral-small-latest", "mistral",
     "Mistral La Plateforme free Experiment tier (set MISTRAL_API_KEY)"),
    ("cohere-free", "https://api.cohere.ai/compatibility/v1", "COHERE_API_KEY", "command-a-03-2025", "cohere",
     "Cohere Trial OpenAI-compatible API (set COHERE_API_KEY)"),
    ("sambanova", "https://api.sambanova.ai/v1", "SAMBANOVA_API_KEY", "Meta-Llama-3.3-70B-Instruct", "sambanova",
     "SambaNova Cloud RDU inference API (set SAMBANOVA_API_KEY)"),
)
BUILTIN_OPENAI_COMPAT_BY_SEAT: dict[str, tuple[str, str, str, str, str, str]] = {
    row[0]: row for row in BUILTIN_OPENAI_COMPAT_SEATS
}


def _resolve_guide_mode(guide_mode: str, driver: str) -> str:
    if guide_mode == "auto":
        return "ref" if driver in LOCAL_DISK_DRIVERS else "inline"
    return guide_mode


def _resolve_repo_cached(
    root: Path,
    repo_arg: str | None,
    projects: dict[str, dict[str, Any]],
) -> tuple[str, Path, str]:
    """Resolve (repo_id, repo_path, visibility) using a preloaded projects index (canonical resolver)."""
    return resolve_repo_in(root, repo_arg, projects)


def workspace_binding() -> Path:
    return Path.home() / ".config" / "harmonizer" / "workspace.json"


def call_workspace(explicit: str | None) -> Path:
    value = explicit or os.environ.get("HZM_ROOT")
    if not value and workspace_binding().is_file():
        value = json.loads(workspace_binding().read_text(encoding="utf-8"))["root"]
    if not value:
        raise InputRefusedError("Select a trusted cockpit with hzm bind-workspace PATH, --root or HZM_ROOT.")
    root = Path(value).expanduser().resolve()
    if not (root / "projects.json").is_file():
        raise InputRefusedError("The selected cockpit needs a projects.json registry.")
    return root


def call_project(
    root: Path,
    explicit: str | None,
    *,
    projects: dict[str, dict[str, Any]] | None = None,
) -> str:
    idx = projects if projects is not None else load_projects_index(root)
    inherited = os.environ.get("HZM_PROJECT")
    if (os.environ.get("HZM_PARENT_RUN_ID") and inherited
            and (root != Path(os.environ["HZM_ROOT"]).resolve() or (explicit and explicit.lower() != inherited))):
        raise FixedPolicyRefusalError("Nested project calls must use their parent's workspace and project.")
    selected = explicit or inherited
    if selected:
        key = selected.strip().lower()
        if key not in idx:
            raise ValueError(f"Unregistered project {key!r}. Use a project ID from projects.json.")
        return key
    here = Path.cwd().resolve()
    for parent in (here, *here.parents):
        matches = [key for key, row in idx.items() if Path(row["path"]) == parent]
        if len(matches) == 1:
            return matches[0]
        if matches:
            break
    raise InputRefusedError("This prompt has no unique registered project. Specify --repo PROJECT.")


class PolicyRefusalError(PermissionError):
    """Raised when an invocation violates human-direction, privacy, audit, or depth rules (exit 4)."""


class FixedPolicyRefusalError(FixedMessageError, PolicyRefusalError):
    """A policy refusal raised by this module: its message is always a fixed literal, so the CLI may
    show it (a test checks every raise site)."""


@dataclass
class AdapterSpec:
    seat: str
    driver: str
    binary: str | None = None
    model: str | None = None
    effort: str | None = None
    model_family: str = "unknown"
    hosting: str = "cloud"
    supports_write: bool = True
    enforceable_read_only: bool = False
    cmd_template: list[str] = field(default_factory=list)
    extra_args: list[str] = field(default_factory=list)
    wsl_distro: str | None = None
    wsl_binary: str | None = None
    base_url: str | None = None
    api_key_env: str | None = None
    notes: str = ""

    def __post_init__(self) -> None:
        if not self.enforceable_read_only and self.driver in ENFORCEABLE_READ_ONLY_DRIVERS:
            self.enforceable_read_only = True
        if self.driver == "openai_compat_api":
            self.supports_write = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AdapterSpec:
        driver = str(data.get("driver") or "")
        if driver not in VALID_DRIVERS:
            raise ValueError(f"Unsupported driver {driver!r}; valid: {', '.join(VALID_DRIVERS)}")
        hosting = str(data.get("hosting") or ("local" if driver == "ollama_cli" else "manual" if driver == "mailbox_bridge" else "cloud"))
        if hosting not in VALID_HOSTINGS:
            raise ValueError(f"Unsupported hosting {hosting!r}")
        default_ero = driver in ENFORCEABLE_READ_ONLY_DRIVERS
        return cls(
            seat=clean_seat(str(data["seat"])),
            driver=driver,
            binary=str(data["binary"]) if data.get("binary") else None,
            model=str(data["model"]) if data.get("model") else None,
            effort=str(data["effort"]) if data.get("effort") else None,
            model_family=str(data.get("model_family") or "unknown").strip().lower(),
            hosting=hosting,
            supports_write=bool(data.get("supports_write", driver not in ("ollama_cli", "mailbox_bridge", "openai_compat_api"))),
            enforceable_read_only=bool(data.get("enforceable_read_only", default_ero)),
            cmd_template=[str(x) for x in (data.get("cmd_template") or [])],
            extra_args=[str(x) for x in (data.get("extra_args") or [])],
            wsl_distro=str(data["wsl_distro"]) if data.get("wsl_distro") else None,
            wsl_binary=str(data["wsl_binary"]) if data.get("wsl_binary") else None,
            base_url=str(data["base_url"]).rstrip("/") if data.get("base_url") else None,
            api_key_env=str(data["api_key_env"]).strip() if data.get("api_key_env") else None,
            notes=str(data.get("notes") or ""),
        )


def _probe_version(cmd: list[str], timeout_sec: float = 4.0) -> tuple[bool, str]:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            encoding="utf-8",
            errors="replace",
        )
        out = (proc.stdout or proc.stderr or "").strip().splitlines()
        first = redact_clip(out[0], 120, keep="head") if out else ""
        return proc.returncode == 0, first
    except (OSError, subprocess.SubprocessError) as exc:
        return False, cli_error_text(exc)


def _find_binary(names: list[str], extra_paths: list[Path] | None = None) -> str | None:
    for name in names:
        hit = shutil.which(name)
        if hit:
            return hit
    for cand in extra_paths or []:
        if cand.is_file():
            return str(cand)
    return None


CODEX_HELPER = "codex-code-mode-host.exe"


def _windows_codex_bin(home: Path, local_app: Path | None) -> tuple[str | None, bool]:
    """Pick a Codex Desktop CLI whose tool helpers sit beside it.

    The Desktop app keeps complete installs under LOCALAPPDATA/OpenAI/Codex/bin/<build>/
    and a bare copy in ~/.codex/.sandbox-bin/. Without codex-code-mode-host.exe next to
    codex.exe every tool call fails closed, so the worker cannot read a single file.
    Returns the binary and whether its helper is present.
    """
    builds: list[Path] = []
    if local_app:
        root = local_app / "OpenAI" / "Codex" / "bin"
        if root.is_dir():
            builds = sorted(root.glob("*/codex.exe"), key=lambda p: p.stat().st_mtime, reverse=True)
    candidates = [*builds, home / ".codex" / ".sandbox-bin" / "codex.exe"]
    present = [c for c in candidates if c.is_file()]
    for cand in present:
        if (cand.parent / CODEX_HELPER).is_file():
            return str(cand), True
    return (str(present[0]), False) if present else (None, False)


def _probe_wsl_binary(binary_name: str = "codex") -> str | None:
    if platform.system().lower() != "windows":
        return None
    wsl = shutil.which("wsl")
    if not wsl:
        return None
    try:
        proc = subprocess.run(
            [wsl, "bash", "-lc", f'command -v {binary_name} 2>/dev/null || ls -1 "$HOME/.local/bin/{binary_name}" 2>/dev/null || true'],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
            encoding="utf-8",
            errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        line = (proc.stdout or "").strip().splitlines()
        if proc.returncode == 0 and line and line[0].startswith("/"):
            return line[0].strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return None


def auto_discover_adapters(
    *,
    check_versions: bool = False,
    include_wsl: bool = True,
) -> dict[str, dict[str, Any]]:
    """Dynamically detect available local AI CLIs and interfaces on this host without spending tokens."""
    home = Path.home()
    local_app = Path(os.environ.get("LOCALAPPDATA", "")) if os.environ.get("LOCALAPPDATA") else None

    claude_bin = _find_binary(["claude", "claude.exe"], [home / ".local" / "bin" / "claude.exe", home / ".local" / "bin" / "claude"])
    agy_extras = [home / ".local" / "bin" / "agy"]
    if local_app:
        agy_extras.insert(0, local_app / "agy" / "bin" / "agy.exe")
    agy_bin = _find_binary(["agy", "agy.exe"], agy_extras)
    gemini_bin = _find_binary(["gemini", "gemini.exe"])
    codex_path_bin = _find_binary(["codex", "codex.exe"])
    codex_sandbox_bin, codex_helper_ok = _windows_codex_bin(home, local_app)
    # Never spawn WSL during discovery if explicitly disabled or if native Windows Codex is already present
    wsl_codex_bin = _probe_wsl_binary("codex") if (include_wsl and not (codex_path_bin or codex_sandbox_bin)) else None
    ollama_extras = [local_app / "Programs" / "Ollama" / "ollama.exe"] if local_app else []
    ollama_bin = _find_binary(["ollama", "ollama.exe"], ollama_extras)
    opencode_extras = [home / ".opencode" / "bin" / "opencode.exe", home / ".opencode" / "bin" / "opencode", home / ".local" / "bin" / "opencode.exe"]
    opencode_bin = _find_binary(["opencode", "opencode.exe"], opencode_extras)
    aider_extras = [home / ".local" / "bin" / "aider.exe", home / ".local" / "bin" / "aider"]
    aider_bin = _find_binary(["aider", "aider.exe"], aider_extras)
    agy_service_ready = bool(os.environ.get("ANTIGRAVITY_LS_ADDRESS") and os.environ.get("ANTIGRAVITY_CSRF_TOKEN"))

    discovered: dict[str, dict[str, Any]] = {}

    def record(spec: AdapterSpec, available: bool, version_cmd: list[str] | None = None) -> None:
        ver = ""
        if available and check_versions and version_cmd:
            ok, ver = _probe_version(version_cmd)
            if not ok and not ver:
                ver = "probe_failed"
        discovered[spec.seat] = {
            **spec.to_dict(),
            "enforceable_read_only": spec.driver in ENFORCEABLE_READ_ONLY_DRIVERS,
            "available": available,
            "version": ver,
            "source": "auto_probe",
        }

    # Claude
    record(
        AdapterSpec(
            seat="claude",
            driver="claude_cli" if claude_bin else "mailbox_bridge",
            binary=claude_bin,
            model_family="anthropic",
            hosting="cloud" if claude_bin else "manual",
            supports_write=bool(claude_bin),
            notes="Claude Code CLI" if claude_bin else "Fallback to seat_bus copy-paste bridge",
        ),
        available=bool(claude_bin),
        version_cmd=[claude_bin, "--version"] if claude_bin else None,
    )

    # Neon (Antigravity CLI -> Gemini CLI -> mailbox)
    if agy_bin:
        record(
            AdapterSpec(
                seat="neon",
                driver="agy_cli",
                binary=agy_bin,
                model_family="google",
                hosting="cloud",
                supports_write=True,
                notes="Antigravity CLI (agy -p)" + ("; agy_service also available in-session" if agy_service_ready else ""),
            ),
            available=True,
            version_cmd=[agy_bin, "--version"],
        )
    elif gemini_bin:
        record(
            AdapterSpec(
                seat="neon",
                driver="gemini_cli",
                binary=gemini_bin,
                model_family="google",
                hosting="cloud",
                supports_write=True,
                notes="Gemini CLI",
            ),
            available=True,
            version_cmd=[gemini_bin, "--version"],
        )
    else:
        record(
            AdapterSpec(
                seat="neon",
                driver="mailbox_bridge",
                model_family="google",
                hosting="manual",
                supports_write=False,
                notes="Fallback to seat_bus copy-paste bridge",
            ),
            available=False,
        )

    # Mira (native codex on PATH -> native Windows sandbox-bin -> WSL codex -> mailbox)
    if codex_path_bin:
        record(
            AdapterSpec(
                seat="mira",
                driver="codex_cli",
                binary=codex_path_bin,
                model_family="openai",
                hosting="cloud",
                supports_write=True,
                notes="Native Codex CLI on PATH",
            ),
            available=True,
            version_cmd=[codex_path_bin, "--version"],
        )
    elif codex_sandbox_bin:
        record(
            AdapterSpec(
                seat="mira",
                driver="codex_cli",
                binary=codex_sandbox_bin,
                model_family="openai",
                hosting="cloud",
                supports_write=True,
                notes="Native Windows Codex Desktop CLI"
                + ("" if codex_helper_ok else f"; WARNING: {CODEX_HELPER} missing beside codex.exe, tool calls will fail")
                + ("; WSL codex also available via mira-wsl" if wsl_codex_bin else ""),
            ),
            available=True,
            version_cmd=[codex_sandbox_bin, "--version"],
        )
    elif wsl_codex_bin:
        record(
            AdapterSpec(
                seat="mira",
                driver="wsl_codex_cli",
                binary=shutil.which("wsl"),
                wsl_binary=wsl_codex_bin,
                model_family="openai",
                hosting="cloud",
                supports_write=True,
                notes="Codex CLI via WSL bridge",
            ),
            available=True,
            version_cmd=[shutil.which("wsl") or "wsl", "--exec", wsl_codex_bin, "--version"],
        )
    else:
        record(
            AdapterSpec(
                seat="mira",
                driver="mailbox_bridge",
                model_family="openai",
                hosting="manual",
                supports_write=False,
                notes="Fallback to seat_bus copy-paste bridge",
            ),
            available=False,
        )

    # Optional aliases: agy-service, mira-wsl, gemini, local/pip, web-mira
    if agy_service_ready:
        record(
            AdapterSpec(
                seat="neon-service",
                driver="agy_service",
                model_family="google",
                hosting="cloud",
                supports_write=True,
                notes="Antigravity local ConversationService HTTP+JSON (async)",
            ),
            available=True,
        )
    if wsl_codex_bin and discovered["mira"]["driver"] != "wsl_codex_cli":
        record(
            AdapterSpec(
                seat="mira-wsl",
                driver="wsl_codex_cli",
                binary=shutil.which("wsl"),
                wsl_binary=wsl_codex_bin,
                model_family="openai",
                hosting="cloud",
                supports_write=True,
                notes="Codex CLI via WSL bridge (fallback if native Windows sandbox auth differs)",
            ),
            available=True,
            version_cmd=[shutil.which("wsl") or "wsl", "--exec", wsl_codex_bin, "--version"],
        )
    if gemini_bin:
        record(
            AdapterSpec(
                seat="gemini",
                driver="gemini_cli",
                binary=gemini_bin,
                model_family="google",
                hosting="cloud",
                supports_write=True,
                notes="Google Gemini CLI",
            ),
            available=True,
            version_cmd=[gemini_bin, "--version"],
        )
    record(
        AdapterSpec(
            seat="local",
            driver="ollama_cli" if ollama_bin else "mailbox_bridge",
            binary=ollama_bin,
            model="qwen3:8b",
            model_family="local_oss",
            hosting="local" if ollama_bin else "manual",
            supports_write=False,
            notes="100% local Ollama model (safe for local_only shards)" if ollama_bin else "Ollama not found",
        ),
        available=bool(ollama_bin),
        version_cmd=[ollama_bin, "--version"] if ollama_bin else None,
    )
    if opencode_bin:
        record(
            AdapterSpec(
                seat="opencode",
                driver="opencode_cli",
                binary=opencode_bin,
                model_family="multi_vendor",
                hosting="cloud",
                supports_write=True,
                notes="OpenCode multi-provider CLI (use --model provider/model; needs --readonly-snapshot for auditor)",
            ),
            available=True,
            version_cmd=[opencode_bin, "--version"],
        )
    if aider_bin:
        record(
            AdapterSpec(
                seat="aider",
                driver="aider_cli",
                binary=aider_bin,
                model_family="multi_vendor",
                hosting="cloud",
                supports_write=True,
                notes="Aider Git-native CLI (set DEEPSEEK_API_KEY / OPENROUTER_API_KEY / XAI_API_KEY; --model <provider/model>)",
            ),
            available=True,
            version_cmd=[aider_bin, "--version"],
        )
    for api_seat, base_url, key_env, default_model, family, note in BUILTIN_OPENAI_COMPAT_SEATS:
        has_key = bool(_resolve_api_key(key_env))
        record(
            AdapterSpec(
                seat=api_seat,
                driver="openai_compat_api",
                base_url=base_url,
                api_key_env=key_env,
                model=default_model,
                model_family=family,
                hosting="cloud",
                supports_write=False,
                notes=note if has_key else f"{note} [env/vault {key_env} not set]",
            ),
            available=has_key,
        )
    cf_acct = _resolve_api_key("CLOUDFLARE_ACCOUNT_ID")
    cf_tok = _resolve_api_key("CLOUDFLARE_API_TOKEN")
    record(
        AdapterSpec(
            seat="cloudflare-ai",
            driver="openai_compat_api",
            base_url=(
                f"https://api.cloudflare.com/client/v4/accounts/{urllib.parse.quote(cf_acct, safe='')}/ai/v1"
                if cf_acct
                else "https://api.cloudflare.com/client/v4/accounts/UNSET/ai/v1"
            ),
            api_key_env="CLOUDFLARE_API_TOKEN",
            model="@cf/openai/gpt-oss-20b",
            model_family="cloudflare",
            hosting="cloud",
            supports_write=False,
            notes=(
                "Cloudflare Workers AI free tier (10k Neurons/day)"
                if (cf_acct and cf_tok)
                else "Cloudflare Workers AI free tier [set CLOUDFLARE_ACCOUNT_ID + CLOUDFLARE_API_TOKEN]"
            ),
        ),
        available=bool(cf_acct and cf_tok),
    )
    if ollama_bin:
        record(
            AdapterSpec(
                seat="local-api",
                driver="openai_compat_api",
                base_url="http://127.0.0.1:11434/v1",
                model="qwen2.5-coder:32b",
                model_family="local_oss",
                hosting="local",
                supports_write=False,
                notes="Local Ollama OpenAI-compatible HTTP API (safe for local_only shards & read-only audits)",
            ),
            available=True,
        )
    record(
        AdapterSpec(
            seat="web-mira",
            driver="mailbox_bridge",
            model_family="openai",
            hosting="manual",
            supports_write=False,
            notes="Manual copy-paste packet bridge for ChatGPT Web / Desktop",
        ),
        available=True,
    )
    return discovered


def _validate_adapter_values(val: dict[str, Any]) -> None:
    """One check for adapter values, at registration and at load. Values that can reach a prompt,
    request or record must be clean; local binary paths may point into a home directory, but no field
    may carry a secret. The refusal names the field, never the value."""
    refuse_forbidden_inputs({f: val.get(f) for f in _ADAPTER_STRICT_FIELDS})
    refuse_forbidden_inputs({"adapter": json.dumps(val, ensure_ascii=False, default=str)},
                            allow_local_paths=True)


def load_custom_adapters(root: Path) -> dict[str, AdapterSpec]:
    reg_path = adapters_registry_path(root)
    if not reg_path.is_file():
        return {}
    data = json.loads(reg_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schema_version") != REGISTRY_SCHEMA:
        raise ValueError(f"Malformed adapter registry: {reg_path}")
    raw = data.get("adapters") or {}
    if not isinstance(raw, dict):
        raise TypeError("adapters must be a JSON object")
    out: dict[str, AdapterSpec] = {}
    skipped = 0
    for key, val in raw.items():
        try:
            if not isinstance(val, dict):
                raise TypeError("adapter entry must be an object")
            _validate_adapter_values(val)
            out[clean_seat(key)] = AdapterSpec.from_dict({**val, "seat": key})
        except (TypeError, ValueError):
            skipped += 1
    if skipped:
        print(f"hzm call: skipped {skipped} adapter registry entr{'y' if skipped == 1 else 'ies'} "
              "with invalid or forbidden values.", file=sys.stderr)
    return out


def register_adapter(root: Path, spec: AdapterSpec) -> dict[str, Any]:
    _validate_adapter_values({**spec.to_dict(), "seat": spec.seat})
    clean_seat(spec.seat)
    reg_path = adapters_registry_path(root)
    existing = load_custom_adapters(root) if reg_path.is_file() else {}
    existing[spec.seat] = spec
    payload = {
        "schema_version": REGISTRY_SCHEMA,
        "updated_utc": utc_now_str(),
        "adapters": {k: v.to_dict() for k, v in sorted(existing.items())},
    }
    atomic_write_json(reg_path, payload)
    return {
        "schema_version": REGISTRY_SCHEMA,
        "status": "PASS",
        "action": "register",
        "path": str(reg_path),
        "adapter": spec.to_dict(),
    }


def _build_openai_compat_spec(target: str, canonical_seat: str) -> AdapterSpec:
    _, base_url, key_env, default_model, family, note = BUILTIN_OPENAI_COMPAT_BY_SEAT[canonical_seat]
    has_key = bool(_resolve_api_key(key_env))
    return AdapterSpec(
        seat=target,
        driver="openai_compat_api",
        base_url=base_url,
        api_key_env=key_env,
        model=default_model,
        model_family=family,
        hosting="cloud",
        supports_write=False,
        notes=note if has_key else f"{note} [env/vault {key_env} not set]",
    )


def _resolve_builtin_adapter(target: str, *, driver_override: str | None = None) -> AdapterSpec:
    """Lazy per-seat probe: avoids spawning WSL or probing unrelated CLIs/keys."""
    home = Path.home()
    local_app = Path(os.environ.get("LOCALAPPDATA", "")) if os.environ.get("LOCALAPPDATA") else None

    if target == "web-mira":
        return AdapterSpec(
            seat="web-mira",
            driver="mailbox_bridge",
            model_family="openai",
            hosting="manual",
            supports_write=False,
            notes="Manual copy-paste packet bridge for ChatGPT Web / Desktop",
        )
    if target == "cloudflare-ai":
        cf_acct = _resolve_api_key("CLOUDFLARE_ACCOUNT_ID")
        cf_tok = _resolve_api_key("CLOUDFLARE_API_TOKEN")
        return AdapterSpec(
            seat="cloudflare-ai",
            driver="openai_compat_api",
            base_url=(
                f"https://api.cloudflare.com/client/v4/accounts/{urllib.parse.quote(cf_acct, safe='')}/ai/v1"
                if cf_acct
                else "https://api.cloudflare.com/client/v4/accounts/UNSET/ai/v1"
            ),
            api_key_env="CLOUDFLARE_API_TOKEN",
            model="@cf/openai/gpt-oss-20b",
            model_family="cloudflare",
            hosting="cloud",
            supports_write=False,
            notes=(
                "Cloudflare Workers AI free tier (10k Neurons/day)"
                if (cf_acct and cf_tok)
                else "Cloudflare Workers AI free tier [set CLOUDFLARE_ACCOUNT_ID + CLOUDFLARE_API_TOKEN]"
            ),
        )
    if target in BUILTIN_OPENAI_COMPAT_BY_SEAT:
        return _build_openai_compat_spec(target, target)

    if target == "neon-service" and os.environ.get("ANTIGRAVITY_LS_ADDRESS") and os.environ.get("ANTIGRAVITY_CSRF_TOKEN"):
        return AdapterSpec(
            seat="neon-service",
            driver="agy_service",
            model_family="google",
            hosting="cloud",
            supports_write=True,
            notes="Antigravity local ConversationService HTTP+JSON (async)",
        )
    if target == "mira-wsl":
        wsl_codex_bin = _probe_wsl_binary("codex")
        if wsl_codex_bin:
            return AdapterSpec(
                seat="mira-wsl",
                driver="wsl_codex_cli",
                binary=shutil.which("wsl"),
                wsl_binary=wsl_codex_bin,
                model_family="openai",
                hosting="cloud",
                supports_write=True,
                notes="Codex CLI via WSL bridge (fallback if native Windows sandbox auth differs)",
            )
    if target.startswith("mira"):
        if driver_override == "wsl_codex_cli":
            wsl_codex_bin = _probe_wsl_binary("codex")
            return AdapterSpec(
                seat=target,
                driver="wsl_codex_cli",
                binary=shutil.which("wsl"),
                wsl_binary=wsl_codex_bin,
                model_family="openai",
                hosting="cloud",
                supports_write=True,
                notes="Codex CLI via WSL bridge",
            )
        codex_path_bin = _find_binary(["codex", "codex.exe"])
        if codex_path_bin:
            return AdapterSpec(
                seat=target,
                driver="codex_cli",
                binary=codex_path_bin,
                model_family="openai",
                hosting="cloud",
                supports_write=True,
                notes="Native Codex CLI on PATH",
            )
        codex_sandbox_bin, codex_helper_ok = _windows_codex_bin(home, local_app)
        if codex_sandbox_bin:
            return AdapterSpec(
                seat=target,
                driver="codex_cli",
                binary=codex_sandbox_bin,
                model_family="openai",
                hosting="cloud",
                supports_write=True,
                notes="Native Windows Codex Desktop CLI"
                + ("" if codex_helper_ok else f"; WARNING: {CODEX_HELPER} missing beside codex.exe, tool calls will fail"),
            )
        wsl_codex_bin = _probe_wsl_binary("codex")
        if wsl_codex_bin:
            return AdapterSpec(
                seat=target,
                driver="wsl_codex_cli",
                binary=shutil.which("wsl"),
                wsl_binary=wsl_codex_bin,
                model_family="openai",
                hosting="cloud",
                supports_write=True,
                notes="Codex CLI via WSL bridge",
            )
        return AdapterSpec(
            seat=target,
            driver="mailbox_bridge",
            model_family="openai",
            hosting="manual",
            supports_write=False,
            notes="Fallback to seat_bus copy-paste bridge",
        )
    if target.startswith("claude"):
        claude_bin = _find_binary(
            ["claude", "claude.exe"],
            [home / ".local" / "bin" / "claude.exe", home / ".local" / "bin" / "claude"],
        )
        return AdapterSpec(
            seat=target,
            driver="claude_cli" if claude_bin else "mailbox_bridge",
            binary=claude_bin,
            model_family="anthropic",
            hosting="cloud" if claude_bin else "manual",
            supports_write=bool(claude_bin),
            notes="Claude Code CLI" if claude_bin else "Fallback to seat_bus copy-paste bridge",
        )
    if target.startswith("neon"):
        agy_extras = [home / ".local" / "bin" / "agy"]
        if local_app:
            agy_extras.insert(0, local_app / "agy" / "bin" / "agy.exe")
        agy_bin = _find_binary(["agy", "agy.exe"], agy_extras)
        if agy_bin:
            agy_service_ready = bool(os.environ.get("ANTIGRAVITY_LS_ADDRESS") and os.environ.get("ANTIGRAVITY_CSRF_TOKEN"))
            return AdapterSpec(
                seat=target,
                driver="agy_cli",
                binary=agy_bin,
                model_family="google",
                hosting="cloud",
                supports_write=True,
                notes="Antigravity CLI (agy -p)" + ("; agy_service also available in-session" if agy_service_ready else ""),
            )
        gemini_bin = _find_binary(["gemini", "gemini.exe"])
        if gemini_bin:
            return AdapterSpec(
                seat=target,
                driver="gemini_cli",
                binary=gemini_bin,
                model_family="google",
                hosting="cloud",
                supports_write=True,
                notes="Gemini CLI",
            )
        return AdapterSpec(
            seat=target,
            driver="mailbox_bridge",
            model_family="google",
            hosting="manual",
            supports_write=False,
            notes="Fallback to seat_bus copy-paste bridge",
        )
    if target == "gemini":
        gemini_bin = _find_binary(["gemini", "gemini.exe"])
        if gemini_bin:
            return AdapterSpec(
                seat="gemini",
                driver="gemini_cli",
                binary=gemini_bin,
                model_family="google",
                hosting="cloud",
                supports_write=True,
                notes="Google Gemini CLI",
            )
    if target == "local-api":
        ollama_extras = [local_app / "Programs" / "Ollama" / "ollama.exe"] if local_app else []
        if _find_binary(["ollama", "ollama.exe"], ollama_extras):
            return AdapterSpec(
                seat="local-api",
                driver="openai_compat_api",
                base_url="http://127.0.0.1:11434/v1",
                model="qwen2.5-coder:32b",
                model_family="local_oss",
                hosting="local",
                supports_write=False,
                notes="Local Ollama OpenAI-compatible HTTP API (safe for local_only shards & read-only audits)",
            )
    if target.startswith(("pip", "local")):
        ollama_extras = [local_app / "Programs" / "Ollama" / "ollama.exe"] if local_app else []
        ollama_bin = _find_binary(["ollama", "ollama.exe"], ollama_extras)
        return AdapterSpec(
            seat=target,
            driver="ollama_cli" if ollama_bin else "mailbox_bridge",
            binary=ollama_bin,
            model="qwen3:8b",
            model_family="local_oss",
            hosting="local" if ollama_bin else "manual",
            supports_write=False,
            notes="100% local Ollama model (safe for local_only shards)" if ollama_bin else "Ollama not found",
        )
    if target.startswith("deepseek"):
        return _build_openai_compat_spec(target, "deepseek")
    if target.startswith("openrouter"):
        return _build_openai_compat_spec(target, "openrouter")
    if target.startswith(("grok", "xai")):
        return _build_openai_compat_spec(target, "grok")
    if target.startswith("groq"):
        return _build_openai_compat_spec(target, "groq")
    if target.startswith("opencode"):
        opencode_extras = [
            home / ".opencode" / "bin" / "opencode.exe",
            home / ".opencode" / "bin" / "opencode",
            home / ".local" / "bin" / "opencode.exe",
        ]
        opencode_bin = _find_binary(["opencode", "opencode.exe"], opencode_extras)
        if opencode_bin:
            return AdapterSpec(
                seat=target,
                driver="opencode_cli",
                binary=opencode_bin,
                model_family="multi_vendor",
                hosting="cloud",
                supports_write=True,
                notes="OpenCode multi-provider CLI (use --model provider/model; needs --readonly-snapshot for auditor)",
            )
    if target.startswith("aider"):
        aider_extras = [home / ".local" / "bin" / "aider.exe", home / ".local" / "bin" / "aider"]
        aider_bin = _find_binary(["aider", "aider.exe"], aider_extras)
        if aider_bin:
            return AdapterSpec(
                seat=target,
                driver="aider_cli",
                binary=aider_bin,
                model_family="multi_vendor",
                hosting="cloud",
                supports_write=True,
                notes="Aider Git-native CLI (set DEEPSEEK_API_KEY / OPENROUTER_API_KEY / XAI_API_KEY; --model <provider/model>)",
            )
    return AdapterSpec(
        seat=target,
        driver="mailbox_bridge",
        model_family="unknown",
        hosting="manual",
        supports_write=False,
        notes="Unregistered seat; using platform-agnostic mailbox_bridge",
    )


def resolve_adapter(
    root: Path,
    seat: str,
    *,
    driver_override: str | None = None,
    model_override: str | None = None,
    custom_adapters: dict[str, AdapterSpec] | None = None,
) -> AdapterSpec:
    target = clean_seat(seat)
    custom = custom_adapters if custom_adapters is not None else load_custom_adapters(root)
    if target in custom:
        spec = custom[target]
    else:
        spec = _resolve_builtin_adapter(target, driver_override=driver_override)
    if driver_override:
        if driver_override not in VALID_DRIVERS:
            raise ValueError(f"Unknown driver {driver_override!r}")
        spec = AdapterSpec(**{**spec.to_dict(), "driver": driver_override})
    if model_override:
        spec = AdapterSpec(**{**spec.to_dict(), "model": model_override})
    return spec


def _caller_model_family(
    root: Path,
    from_seat: str,
    *,
    custom_adapters: dict[str, AdapterSpec] | None = None,
) -> str:
    try:
        return _effective_model_family(resolve_adapter(root, from_seat, custom_adapters=custom_adapters))
    except (OSError, ValueError, TypeError, KeyError):
        return "unknown"


AMBIGUOUS_FAMILIES = frozenset({"unknown", "multi_vendor", "openrouter"})
LOCAL_CLI_MODEL_PREFIXES = ("ollama/", "ollama_chat/", "local/")


def _infer_family_from_model(model: str | None) -> str | None:
    if not model:
        return None
    low = model.strip().lower()
    if low.startswith(("ollama/", "ollama_chat/", "local/")):
        return "local_oss"
    if low.startswith(("google/", "gemini/", "vertex_ai/gemini", "gemini-")):
        return "google"
    if low.startswith(("anthropic/", "claude/", "claude-")):
        return "anthropic"
    if low.startswith(("openai/", "azure/", "gpt-", "o1", "o3", "o4", "codex")):
        return "openai"
    if low.startswith(("deepseek/", "deepseek-")) or "/deepseek-" in low:
        return "deepseek"
    if low.startswith(("x-ai/", "xai/", "grok-")) or "/grok-" in low:
        return "xai"
    if low.startswith(("moonshot/", "moonshotai/", "kimi-")) or "/kimi-" in low:
        return "moonshot"
    if low.startswith(("mistral/", "mistralai/", "codestral", "mixtral")):
        return "mistral"
    if low.startswith(("qwen/", "alibaba/", "qwen-")) or "/qwen" in low:
        return "qwen"
    if low.startswith(("meta-llama/", "llama-", "groq/llama")):
        return "meta_llama"
    return None


def _effective_model_family(spec: AdapterSpec) -> str:
    fam = (spec.model_family or "unknown").strip().lower()
    if fam not in AMBIGUOUS_FAMILIES:
        return fam
    inferred = _infer_family_from_model(spec.model)
    return inferred or fam


def _build_cold_boot_context_lines(
    root: Path,
    *,
    repo_id: str,
    cwd: Path,
    prompt: str,
    session_id: str | None,
    vis: str,
    projects: dict[str, dict[str, Any]] | None = None,
) -> list[str]:
    """Build 1-2 workspace-relative lines naming project path, core dirs, and hierarchical AGENTS.md chain.

    ``projects`` is the call's own validated registry snapshot; reusing it means the privacy firewall
    and the boot context can never see two different registries.
    """
    if session_id or "[HZM COLD BOOT ::" in prompt:
        return []
    if vis.lower() in ("local-only", "local_only"):
        return []
    try:
        import cold_boot  # type: ignore[import-not-found]

        pkt = cold_boot.build_cold_boot_packet(
            root,
            repo_arg=repo_id,
            cwd=cwd,
            include_pickup=False,
            terse=True,
            rel_paths=True,
            registry_snapshot=projects,
            for_envelope=True,
        )
    except Exception as exc:  # noqa: BLE001 - optional context; logged so a broken install is visible.
        print(f"hzm call: cold-boot context skipped ({cli_error_text(exc)})", file=sys.stderr)
        return []

    out: list[str] = []
    proj = pkt.get("project") or {}
    core = pkt.get("core_dirs") or {}
    p_rel = str(proj.get("rel_path") or ".").strip()
    p_dirs = core.get("project") or []
    # Only the selected project's own layout travels; never fall back to workspace siblings,
    # whose names can reveal private or local-only projects to a public or cloud peer.
    if p_dirs:
        out.append(f"project_path={p_rel} | core_dirs={','.join(p_dirs[:10])}")
    chain = [str(c.get("rel_path") or "") for c in (pkt.get("agents_chain") or []) if c.get("rel_path")]
    if chain:
        out.append(f"agents_hierarchy={' -> '.join(chain)} (follow top->down; root invariants win)")
    return out


def build_prompt_envelope(
    *,
    from_seat: str,
    to_seat: str,
    repo_id: str,
    role: str,
    mode: str,
    authorized_by: str,
    prompt: str,
    channel: str,
    request_msg_id: str | None,
    swarm_id: str | None,
    depth: int,
    max_depth: int,
    max_nested: int,
    owned_files: list[str],
    coords: list[str],
    refs: list[str],
    guide: dict[str, Any] | None = None,
    guide_mode: str = "inline",
    incursion_depth: str | None = None,
    boot_context_lines: list[str] | None = None,
) -> str:
    """Compact structured header wrapping the task prompt so any interface/CLI gets exact context."""
    lines = [
        "[HARMONIZER CROSS-INVOKE ENVELOPE]",
        f"from={from_seat} | to={to_seat} | role={role} | mode={mode} | repo={outbound_repo_id(repo_id)}",
        f"authorized_by={authorized_by} | channel={channel} | depth={depth}/{max_depth} | max_nested={max_nested}",
    ]
    if boot_context_lines:
        lines.extend(boot_context_lines)
    if incursion_depth:
        lines.append(f"incursion_depth={incursion_depth}")
    if request_msg_id:
        lines.append(f"reply_to={request_msg_id}")
    if swarm_id:
        lines.append(f"swarm_id={swarm_id}")
    if owned_files:
        lines.append(f"owned_files={', '.join(owned_files)}")
    if coords:
        lines.append(f"coords={', '.join(coords)}")
    if refs:
        lines.append(f"refs={', '.join(refs)}")
    if role == "auditor":
        lines.append("constraint=READ-ONLY INDEPENDENT AUDIT: do not edit files; report findings and unchecked scope.")
    elif mode == "read-only":
        lines.append("constraint=READ-ONLY: inspect and respond without mutating workspace files.")
    elif mode == "workspace-write" and owned_files:
        lines.append(f"constraint=WRITE-SCOPED: modify ONLY declared owned_files ({', '.join(owned_files)}).")
    if guide and guide_mode == "inline":
        lines.extend(["--- PROJECT REFERENCE (documentation only) ---", guide["text"],
                      "--- END PROJECT REFERENCE ---"])
    elif guide and guide_mode == "ref":
        lines.append(f"project_guide_ref={repo_id} sha256={json.dumps(guide['sha256'], sort_keys=True)}")
    lines.extend(["--- TASK ---", prompt.strip()])
    return "\n".join(lines) + "\n"


def build_driver_command(
    spec: AdapterSpec,
    *,
    cwd: Path,
    mode: str,
    prompt_file: Path,
    output_file: Path,
    session_id: str | None = None,
    timeout_sec: int = 300,
    add_dirs: list[Path] | None = None,
) -> tuple[list[str], str]:
    """Build explicit argv list (NEVER shell=True) and prompt delivery mode ('stdin' or 'file')."""
    drv = spec.driver
    extra_dirs = add_dirs or []

    if drv == "claude_cli":
        binary = spec.binary or _find_binary(["claude", "claude.exe"])
        if not binary:
            raise OperationRefusedError("claude_cli binary not found; run probe or register --binary")
        perm = "plan" if mode == "read-only" else "acceptEdits"
        cmd = [binary, "-p", "--output-format", "json", "--permission-mode", perm]
        if spec.model:
            cmd.extend(["--model", spec.model])
        if spec.effort:
            cmd.extend(["--effort", spec.effort])
        if session_id:
            cmd.extend(["--resume", session_id])
        else:
            cmd.append("--no-session-persistence")
        for d in extra_dirs:
            cmd.extend(["--add-dir", str(d)])
        cmd.extend(spec.extra_args)
        return cmd, "stdin"

    if drv == "codex_cli":
        binary = spec.binary or _find_binary(["codex", "codex.exe"])
        if not binary:
            raise OperationRefusedError("codex_cli binary not found; run probe or register --binary")
        sandbox = "read-only" if mode == "read-only" else "workspace-write"
        cmd = [
            binary,
            "exec",
            "-s",
            sandbox,
            "-C",
            str(cwd),
            "--json",
            "-o",
            str(output_file),
            "--skip-git-repo-check",
            "--ephemeral",
        ]
        if spec.model:
            cmd.extend(["-m", spec.model])
        for d in extra_dirs:
            cmd.extend(["--add-dir", str(d)])
        cmd.extend(spec.extra_args)
        cmd.append("-")
        return cmd, "stdin"

    if drv == "wsl_codex_cli":
        wsl_exe = spec.binary or shutil.which("wsl")
        wsl_codex = spec.wsl_binary or _probe_wsl_binary("codex")
        if not wsl_exe or not wsl_codex:
            raise OperationRefusedError("wsl_codex_cli requires wsl and codex inside WSL")
        sandbox = "read-only" if mode == "read-only" else "workspace-write"
        cmd = [wsl_exe]
        if spec.wsl_distro:
            cmd.extend(["-d", spec.wsl_distro])
        cmd.extend(
            [
                "--exec",
                wsl_codex,
                "exec",
                "-s",
                sandbox,
                "-C",
                win_to_wsl_path(cwd),
                "--json",
                "-o",
                win_to_wsl_path(output_file),
                "--skip-git-repo-check",
                "--ephemeral",
            ]
        )
        if spec.model:
            cmd.extend(["-m", spec.model])
        for d in extra_dirs:
            cmd.extend(["--add-dir", win_to_wsl_path(d)])
        cmd.extend(spec.extra_args)
        cmd.append("-")
        return cmd, "stdin"

    if drv == "agy_cli":
        binary = spec.binary or _find_binary(["agy", "agy.exe"])
        if not binary:
            raise OperationRefusedError("agy_cli binary not found; run probe or register --binary")
        agy_mode = "plan" if mode == "read-only" else "accept-edits"
        cmd = [binary, "--input-format", "stream-json", "--output-format", "stream-json",
               "--mode", agy_mode, "--print-timeout", f"{int(timeout_sec)}s"]
        if mode == "read-only":
            cmd.append("--sandbox")
        if spec.model:
            cmd.extend(["--model", spec.model])
        if spec.effort:
            cmd.extend(["--effort", spec.effort])
        if session_id:
            cmd.extend(["--conversation", session_id])
        for d in extra_dirs:
            cmd.extend(["--add-dir", str(d)])
        cmd.extend(spec.extra_args)
        return cmd, "agy-stream"

    if drv == "gemini_cli":
        binary = spec.binary or _find_binary(["gemini", "gemini.exe"])
        if not binary:
            raise OperationRefusedError("gemini_cli binary not found; run probe or register --binary")
        cmd = [binary, "-p", "", "--output-format", "json"]
        if spec.model:
            cmd.extend(["-m", spec.model])
        cmd.extend(spec.extra_args)
        return cmd, "stdin"

    if drv == "opencode_cli":
        binary = spec.binary or _find_binary(["opencode", "opencode.exe"])
        if not binary:
            raise OperationRefusedError("opencode_cli binary not found; install OpenCode or register --binary")
        cmd = [binary, "run", "--format", "json"]
        if spec.model:
            cmd.extend(["--model", spec.model])
        if session_id:
            cmd.extend(["--session", session_id])
        cmd.extend(spec.extra_args)
        return cmd, "stdin"

    if drv == "aider_cli":
        binary = spec.binary or _find_binary(["aider", "aider.exe"])
        if not binary:
            raise OperationRefusedError("aider_cli binary not found; install aider or register --binary")
        cmd = [
            binary,
            "--message-file",
            str(prompt_file),
            "--yes-always",
            "--no-auto-commits",
            "--no-stream",
            "--exit",
        ]
        if mode == "read-only":
            cmd.extend(["--chat-mode", "ask", "--dry-run"])
        if spec.model:
            cmd.extend(["--model", spec.model])
        cmd.extend(spec.extra_args)
        return cmd, "file"

    if drv == "ollama_cli":
        binary = spec.binary or _find_binary(["ollama", "ollama.exe"])
        if not binary:
            raise OperationRefusedError("ollama_cli binary not found")
        model = spec.model or "qwen3:8b"
        return [binary, "run", model, *spec.extra_args], "stdin"

    if drv == "command":
        if not spec.cmd_template:
            raise InputRefusedError("command driver requires a non-empty cmd_template")
        subs = {
            "python": sys.executable,
            "cwd": str(cwd),
            "prompt_file": str(prompt_file),
            "output_file": str(output_file),
            "mode": mode,
            "model": spec.model or "",
            "seat": spec.seat,
        }
        cmd = []
        for tok in spec.cmd_template:
            out_tok = tok
            for k, v in subs.items():
                out_tok = out_tok.replace("{" + k + "}", v)
            cmd.append(out_tok)
        cmd.extend(spec.extra_args)
        return cmd, "stdin"

    raise ValueError(f"Driver {drv!r} does not use subprocess argv")


def _guarded_parse(driver: str, stdout: str, output_file: Path) -> tuple[str, str | None, dict[str, Any]] | None:
    """parse_driver_output that cannot strand a run: any exception (bounded numbers make the common
    ones impossible, but deep nesting or odd encodings can still raise) returns None, and the caller
    settles the run as failed (driver_error) with a receipt."""
    try:
        return parse_driver_output(driver, stdout, output_file)
    except Exception:  # noqa: BLE001 - untrusted driver output; the run must still settle.
        return None


def parse_driver_output(driver: str, stdout: str, output_file: Path) -> tuple[str, str | None, dict[str, Any]]:
    """Normalize heterogeneous CLI outputs into (reply_text, remote_session_id, meta)."""
    meta: dict[str, Any] = {}
    session_id: str | None = None

    if output_file.is_file():
        file_text = output_file.read_text(encoding="utf-8", errors="replace").strip()
        if file_text:
            # Codex JSONL stdout may still carry thread_id metadata
            for line in stdout.splitlines():
                line = line.strip()
                if not line.startswith("{"):
                    continue
                try:
                    ev = bounded_json_loads(line)
                    if isinstance(ev, dict):
                        sid = ev.get("thread_id") or ev.get("session_id")
                        if isinstance(sid, str):
                            session_id = sid
                except json.JSONDecodeError:
                    continue
            return file_text, session_id, meta

    raw = stdout.strip()
    if not raw:
        return "", None, meta

    if driver == "agy_cli":
        for line in reversed(raw.splitlines()):
            try:
                event = bounded_json_loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(event, dict) and event.get("event") == "result":
                result = event.get("result")
                if isinstance(result, dict):
                    failed = result.get("status") != "SUCCESS"
                    reply = result.get("error") if failed else result.get("response")
                    return str(reply or "").strip(), result.get("conversation_id"), {"is_error": failed}
        # Older adapters may still emit a single non-streaming result object.
        try:
            result = bounded_json_loads(raw)
        except json.JSONDecodeError:
            result = None
        if not isinstance(result, dict) or "event" in result:
            return "", None, meta

    if driver in ("claude_cli", "agy_cli", "gemini_cli", "command"):
        try:
            obj = bounded_json_loads(raw)
            if isinstance(obj, dict):
                sid = obj.get("session_id") or obj.get("conversationId") or obj.get("conversation_id") or obj.get("handle")
                if isinstance(sid, str):
                    session_id = sid
                for key in ("total_cost_usd", "is_error", "duration_ms", "num_turns", "model", "async", "handle"):
                    if key in obj:
                        meta[key] = obj[key]
                for text_key in ("result", "response", "text", "output", "message"):
                    val = obj.get(text_key)
                    if isinstance(val, str):
                        return val.strip(), session_id, meta
                if obj.get("async") is True:
                    return f"Accepted async job {session_id or '(pending)'}", session_id, meta
        except json.JSONDecodeError:
            pass

    if driver == "opencode_cli":
        texts: list[str] = []
        for line in raw.splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                ev = bounded_json_loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(ev, dict):
                continue
            sid = ev.get("sessionID") or ev.get("session_id")
            if isinstance(sid, str):
                session_id = sid
            part = ev.get("part")
            if isinstance(part, dict) and isinstance(part.get("text"), str) and ev.get("type") in ("text", "message", "assistant"):
                texts.append(part["text"].strip())
            elif isinstance(ev.get("text"), str) and ev.get("type") in ("text", "message", "result", "final"):
                texts.append(ev["text"].strip())
            elif isinstance(ev.get("result"), str):
                texts.append(ev["result"].strip())
        if texts:
            return "\n\n".join(t for t in texts if t), session_id, meta

    if driver in ("codex_cli", "wsl_codex_cli"):
        texts: list[str] = []
        for line in raw.splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                ev = bounded_json_loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(ev, dict):
                continue
            sid = ev.get("thread_id") or ev.get("session_id")
            if isinstance(sid, str):
                session_id = sid
            item = ev.get("item")
            if isinstance(item, dict) and item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                texts.append(item["text"].strip())
            elif isinstance(ev.get("text"), str) and ev.get("type") in ("message", "result", "final"):
                texts.append(ev["text"].strip())
        return "\n\n".join(texts), session_id, meta

    return raw, session_id, meta


def _validate_api_base_url(base_url: str, hosting: str) -> str:
    parsed = urllib.parse.urlparse(base_url)
    if parsed.username or parsed.password:
        raise FixedPolicyRefusalError("openai_compat_api base_url must not contain embedded URL credentials.")
    host = (parsed.hostname or "").lower()
    is_loopback = host in ("127.0.0.1", "localhost", "::1")
    if hosting == "local":
        if parsed.scheme not in ("http", "https") or not is_loopback:
            raise FixedPolicyRefusalError(
                "Local openai_compat_api adapter requires a loopback base_url (127.0.0.1, localhost or ::1)."
            )
    else:
        if parsed.scheme != "https" or not host:
            raise FixedPolicyRefusalError("Cloud openai_compat_api adapter requires an https:// base_url.")
    return base_url.rstrip("/")


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP redirects on API calls so Bearer tokens cannot leak across hosts or downgrade to HTTP."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise FixedPolicyRefusalError(
            "Refusing an HTTP redirect on an openai_compat_api endpoint to protect API credentials."
        )


def _resolve_api_key(key_env: str) -> str:
    """Read an API key from environment first, then locked ~/.config/hzm-auth/free_compute.json."""
    direct = os.environ.get(key_env, "").strip()
    if direct:
        return direct
    vault_raw = os.environ.get("HZM_AUTH_DIR")
    vault = Path(vault_raw).expanduser() if vault_raw else (Path.home() / ".config" / "hzm-auth")
    store_path = vault / "free_compute.json"
    if not store_path.is_file() or store_path.is_symlink():
        return ""
    try:
        data = json.loads(store_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return ""
    if not isinstance(data, dict):
        return ""
    env_map = data.get("env")
    if isinstance(env_map, dict):
        val = str(env_map.get(key_env) or "").strip()
        if val:
            return val
    return ""


def _resolve_api_endpoint(base_url: str, hosting: str) -> str:
    clean_base = _validate_api_base_url(base_url, hosting)
    return clean_base if clean_base.endswith("/chat/completions") else f"{clean_base}/chat/completions"


def _dispatch_openai_compat_api(prompt: str, spec: AdapterSpec, timeout_sec: int) -> tuple[str, str | None, dict[str, Any]]:
    if not spec.base_url:
        raise RuntimeError(f"openai_compat_api adapter {spec.seat!r} requires base_url")
    if not spec.model:
        raise RuntimeError(f"openai_compat_api adapter {spec.seat!r} requires model")
    endpoint = _resolve_api_endpoint(spec.base_url, spec.hosting)
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if spec.api_key_env:
        token = _resolve_api_key(spec.api_key_env)
        if not token:
            raise OperationRefusedError(
                "Missing API key: set the adapter's api_key_env variable or the free_compute auth file."
            )
        headers["Authorization"] = f"Bearer {token}"
    body = {
        "model": spec.model,
        "messages": [{"role": "user", "content": prompt}],
    }
    try:
        parsed = _post_json(endpoint, body, headers, timeout_sec,
                            allow_local_paths=(spec.hosting == "local"), follow_redirects=False)
    except PolicyRefusalError:
        raise
    except urllib.error.HTTPError as exc:
        # Fixed message: only the integer status code is kept (the body and endpoint never are).
        kind = str(exc.code) if isinstance(exc.code, int) else "error"  # an integer status, nothing else
        raise OperationRefusedError(f"openai_compat_api request failed: HTTP {kind}.") from exc
    except urllib.error.URLError as exc:
        raise OperationRefusedError("openai_compat_api request failed: the endpoint was unreachable.") from exc
    choices = parsed.get("choices") if isinstance(parsed, dict) else None
    if not isinstance(choices, list) or not choices:
        raise RuntimeError(f"Malformed response from {spec.seat}: missing choices")
    msg = choices[0].get("message") if isinstance(choices[0], dict) else None
    text = ""
    if isinstance(msg, dict):
        content = msg.get("content")
        reasoning = msg.get("reasoning_content")
        text = str(content or reasoning or "").strip()
    meta: dict[str, Any] = {}
    if isinstance(parsed, dict):
        for k in ("model", "usage"):
            if k in parsed:
                meta[k] = parsed[k]
    return text, (str(parsed.get("id")) if isinstance(parsed, dict) and parsed.get("id") else None), meta


def _http_open(req: urllib.request.Request, timeout: float, *, follow_redirects: bool = True):
    """The ONLY place that opens an HTTP connection (a test asserts no other code does). A request
    with a body is refused here unless it came through _post_json, which gates the body."""
    if req.data is not None and not getattr(req, "_hzm_gated", False):
        raise FixedPolicyRefusalError("HTTP request body did not pass the outbound gate.")
    if follow_redirects:
        return urllib.request.build_opener().open(req, timeout=timeout)
    return urllib.request.build_opener(_NoRedirectHandler()).open(req, timeout=timeout)


def _post_json(url: str, body: dict[str, Any], headers: dict[str, str], timeout: float, *,
               allow_local_paths: bool = False, follow_redirects: bool = True) -> Any:
    """Every adapter's HTTP POST: the whole body passes outbound_gate, then the reply is parsed with
    bounded numbers."""
    outbound_gate(body, "HTTP request", allow_local_paths=allow_local_paths)
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), method="POST", headers=headers)
    req._hzm_gated = True  # type: ignore[attr-defined]
    with _http_open(req, timeout, follow_redirects=follow_redirects) as resp:
        return bounded_json_loads(resp.read().decode("utf-8", errors="replace"))


_ASYNC_HANDLE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")


def _valid_async_handle(handle: Any) -> bool:
    return isinstance(handle, str) and bool(_ASYNC_HANDLE_RE.fullmatch(handle)) and not has_forbidden_text(handle)


def _dispatched_async_status(handle: Any) -> str:
    """The ONLY way a run becomes DISPATCHED_ASYNC, for every adapter: an async job is accepted only
    with a valid handle (conversation or session id) to follow it up. A test checks that this
    status is produced nowhere else."""
    if not _valid_async_handle(handle):
        raise OperationRefusedError("The adapter accepted an async job without a valid handle.")
    return "DISPATCHED_ASYNC"


def _dispatch_agy_service(prompt: str, spec: AdapterSpec, title: str) -> tuple[str, str | None, dict[str, Any]]:
    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS")
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN")
    if not addr or not csrf:
        raise OperationRefusedError("agy_service requires ANTIGRAVITY_LS_ADDRESS and ANTIGRAVITY_CSRF_TOKEN in environment")
    body: dict[str, Any] = {
        "title": redact_clip(title, 100, keep="head"),
        "tags": ["hzm-cross-invoke", f"seat:{spec.seat}"],
        "prompt": [{"text": prompt}],
    }
    if spec.model:
        body["model"] = spec.model
    proj = os.environ.get("ANTIGRAVITY_PROJECT_ID")
    if proj:
        body["projectId"] = proj
    try:
        parsed = _post_json(f"http://{addr}/product.v1.ConversationService/CreateConversation", body,
                            {"Content-Type": "application/json", "Connect-Protocol-Version": "1",
                             "x-antigravity-csrf-token": csrf}, 15)
    except urllib.error.URLError as exc:
        raise OperationRefusedError("ConversationService request failed.") from exc
    # Response structure is untrusted: every level is type-checked before use.
    conv = parsed.get("conversation") if isinstance(parsed, dict) else None
    conv_id = conv.get("id") if isinstance(conv, dict) else None
    conv_id = conv_id if isinstance(conv_id, str) and conv_id else None
    state = conv.get("state") if isinstance(conv, dict) else None
    run_state = state.get("runState") if isinstance(state, dict) else None
    run_state = run_state if isinstance(run_state, str) and _ASYNC_HANDLE_RE.fullmatch(run_state) else None
    conv_id = conv_id if _valid_async_handle(conv_id) else None  # the async gate refuses a missing id
    return (
        f"Dispatched Antigravity conversation {conv_id or '(none)'} (state={run_state or 'unknown'})",
        conv_id,
        {"run_state": run_state},
    )


def query_agy_service_status(conversation_id: str) -> dict[str, Any]:
    """Check status of a previously dispatched Antigravity ConversationService job."""
    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS")
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN")
    if not addr or not csrf:
        return {"reachable": False, "run_state": None, "summary": "ConversationService env unavailable"}
    try:
        parsed = _post_json(f"http://{addr}/product.v1.ConversationService/GetConversation",
                            {"conversationId": conversation_id},
                            {"Content-Type": "application/json", "Connect-Protocol-Version": "1",
                             "x-antigravity-csrf-token": csrf}, 10)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return {"reachable": False, "run_state": None, "summary": type(exc).__name__}
    state = parsed.get("state") if isinstance(parsed, dict) else None
    state = state if isinstance(state, dict) else {}
    run_state = state.get("runState")
    summary = state.get("summary")
    return {
        "reachable": True,
        "run_state": run_state if isinstance(run_state, str) else None,
        "summary": redact_clip(summary, 500, keep="head") if isinstance(summary, str) else "",
    }


def invoke_seat(
    root: Path,
    *,
    from_seat: str,
    to_seat: str,
    repo_arg: str | None,
    prompt: str,
    subject: str | None = None,
    mode: str = "read-only",
    role: str = "worker",
    authorized_by: str | None = None,
    channel: str | None = None,
    driver_override: str | None = None,
    model_override: str | None = None,
    cwd_override: Path | None = None,
    session_id: str | None = None,
    timeout_sec: int | None = None,
    swarm_id: str | None = None,
    parent_run_id: str | None = None,
    depth: int | None = None,
    max_depth: int | None = None,
    max_nested: int = 0,
    owned_files: list[str] | None = None,
    isolated_readonly_snapshot: bool = False,
    coords: list[str] | None = None,
    refs: list[str] | None = None,
    post_to_bus: bool = True,
    dry_run: bool = False,
    ignore_alloc: bool = False,
    guide_mode: str | None = None,
    incursion_depth: str | None = None,
    projects: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    # Every original caller value is checked before it is normalized, truncated or composed into an
    # ID, path, envelope or message. Identifiers never get the local-path allowance.
    refuse_forbidden_inputs({
        "from_seat": from_seat, "to_seat": to_seat, "repo": repo_arg, "channel": channel,
        "swarm_id": swarm_id, "parent_run_id": parent_run_id, "session_id": session_id,
        "authorized_by": authorized_by if authorized_by is not None else os.environ.get("HZM_AUTHORIZED_BY"),
        "owned_files": owned_files or [], "driver": driver_override, "model": model_override,
    })
    if swarm_id is not None:
        swarm_id = clean_slug(swarm_id, "swarm id")
    if parent_run_id is not None and not _PARENT_RUN_RE.fullmatch(parent_run_id):
        raise InputRefusedError("Invalid parent_run_id (pattern).")
    caller = clean_seat(from_seat)
    target = clean_seat(to_seat)
    if mode not in VALID_MODES:
        raise ValueError(f"Invalid mode {mode!r}; expected one of {', '.join(VALID_MODES)}")
    if role not in VALID_ROLES:
        raise ValueError(f"Invalid role {role!r}; expected one of {', '.join(VALID_ROLES)}")

    eff_incursion_depth: str | None = None
    if incursion_depth is not None:
        norm_depth = incursion_depth.strip().upper()
        if norm_depth not in INCURSION_DEPTH_PROFILES:
            raise ValueError(
                f"Invalid incursion_depth {incursion_depth!r}; expected one of {', '.join(VALID_INCURSION_DEPTHS)}"
            )
        eff_incursion_depth = norm_depth
    profile = INCURSION_DEPTH_PROFILES[eff_incursion_depth] if eff_incursion_depth else None
    eff_timeout_sec = (
        int(timeout_sec)
        if timeout_sec is not None
        else (int(profile["timeout_sec"]) if profile else DEFAULT_TIMEOUT_SEC)
    )
    if eff_timeout_sec <= 0:
        raise ValueError(f"timeout_sec must be > 0, got {eff_timeout_sec}")
    raw_guide_mode = (
        guide_mode
        if guide_mode is not None
        else (str(profile["guide_mode"]) if profile else "auto")
    )
    if raw_guide_mode not in VALID_GUIDE_MODES:
        raise ValueError(f"Invalid guide_mode {raw_guide_mode!r}; expected one of {', '.join(VALID_GUIDE_MODES)}")
    if not prompt.strip():
        raise InputRefusedError("Invocation prompt must be non-empty")

    # 1. Resolve repo visibility & privacy boundaries (load projects.json at most once)
    projects_idx = projects if projects is not None else load_projects_index(root)
    repo_id, repo_path, vis = _resolve_repo_cached(root, repo_arg, projects_idx)
    # Public disclosure keys on the public-checkout fact, not the merged visibility: a restricted alias
    # at the same path moves storage outside the repo but never makes the checkout less public.
    disclose_public = vis == "public" or ensure_index(projects_idx).is_public_checkout(repo_path)
    if repo_id != GLOBAL_REPO_ID and not (vis == "local_only" and repo_id in projects_idx):
        # Refuse before any ID, path or message is composed from it. A registered local-only
        # project may carry a reserved-word ID: it never leaves the machine, and outbound
        # writers (status, bus, envelope) withhold it.
        repo_id = clean_repo_id(repo_id)
    eff_cwd = cwd_override.resolve() if cwd_override else repo_path
    if not eff_cwd.is_dir():
        raise ValueError(f"Working directory does not exist: {eff_cwd}")

    # 2. Enforce depth and nesting ceilings
    env_depth = int(os.environ.get("HZM_CALL_DEPTH", "0"))
    eff_depth = env_depth + 1 if depth is None else int(depth)
    env_max_depth = int(os.environ.get("HZM_MAX_DEPTH", str(DEFAULT_MAX_DEPTH)))
    eff_max_depth = min(HARD_MAX_DEPTH, env_max_depth if max_depth is None else int(max_depth))
    if env_depth:
        eff_max_depth = min(eff_max_depth, env_max_depth)
    env_allowed_nested = os.environ.get("HZM_ALLOWED_NESTED")
    if env_allowed_nested is not None and int(env_allowed_nested) <= 0 and not dry_run:
        raise FixedPolicyRefusalError("Nested cross-invocation is disabled for this worker (HZM_ALLOWED_NESTED=0).")
    if eff_depth > eff_max_depth:
        raise FixedPolicyRefusalError(
            "Call depth exceeds max_depth (anti-recursion circuit breaker)."
        )

    # 3. Resolve adapter spec (load custom registry once, lazy per-seat probe)
    custom_adapters = load_custom_adapters(root)
    spec = resolve_adapter(
        root,
        target,
        driver_override=driver_override,
        model_override=model_override,
        custom_adapters=custom_adapters,
    )
    eff_guide_mode = _resolve_guide_mode(raw_guide_mode, spec.driver)

    # 4. Human-direction authorization gate (mandatory for live non-mailbox runs)
    auth = (authorized_by or os.environ.get("HZM_AUTHORIZED_BY") or "").strip()
    if not auth and not dry_run and spec.driver != "mailbox_bridge":
        raise FixedPolicyRefusalError(
            "Live cross-seat invocation requires explicit human direction (--authorized-by <name> or HZM_AUTHORIZED_BY)."
        )
    auth_label = auth or "(dry-run-unauthorized)"

    # 5. Privacy & local-only firewall
    if vis != "local_only" and cwd_override is not None and is_local_only_path(eff_cwd, projects_idx):
        raise FixedPolicyRefusalError("A local_only working directory requires a local_only project for its receipts.")
    if vis == "local_only" and spec.hosting != "local":
        raise FixedPolicyRefusalError(
            "Privacy firewall: this project is local_only; refusing a non-local driver. "
            "Route local_only shards to a hosting='local' adapter (e.g. ollama_cli)."
        )
    if vis == "local_only" and spec.driver in ("opencode_cli", "aider_cli"):
        model_low = (spec.model or "").strip().lower()
        if not model_low.startswith(LOCAL_CLI_MODEL_PREFIXES):
            raise FixedPolicyRefusalError(
                "Privacy firewall: this driver on a local_only project requires an explicit local model prefix "
                "(see LOCAL_CLI_MODEL_PREFIXES)."
            )
    if disclose_public and "private-voice" in prompt.lower():
        raise FixedPolicyRefusalError("Privacy firewall: refusing to pass private voice reference on a public repo.")
    check_safe_text([subject or "", prompt, *(coords or []), *(refs or [])], allow_local_paths=(vis == "local_only"))

    # 6. Auditor role hard invariants (BEAST_MODE_SWARM_PROTOCOL)
    eff_target_family = _effective_model_family(spec)
    if role == "auditor":
        if mode != "read-only":
            raise FixedPolicyRefusalError("Auditor role must run in mode='read-only'.")
        if max_nested != 0:
            raise FixedPolicyRefusalError("Auditor role must enforce max_nested=0.")
        if target == caller:
            raise FixedPolicyRefusalError("Auditor seat cannot equal caller seat (no self-audit).")
        if not spec.enforceable_read_only and not isolated_readonly_snapshot:
            raise FixedPolicyRefusalError(
                "The auditor adapter does not enforce read-only isolation at launch. "
                "Use an enforceable read-only adapter or run inside an isolated read-only snapshot."
            )
        if spec.model_family in ("multi_vendor", "openrouter") and eff_target_family in AMBIGUOUS_FAMILIES:
            raise FixedPolicyRefusalError(
                "Cross-model audit disjointness requires a concrete provider model family for a gateway/multi-vendor "
                "adapter; pass --model <provider/model>."
            )
        caller_family = _caller_model_family(root, caller, custom_adapters=custom_adapters)
        if caller_family != "unknown" and eff_target_family not in AMBIGUOUS_FAMILIES and caller_family == eff_target_family:
            raise FixedPolicyRefusalError(
                "Cross-model audit disjointness violated: caller and auditor share a model_family."
            )

    if mode == "workspace-write" and not spec.supports_write:
        raise FixedPolicyRefusalError("The target adapter does not support workspace-write mode.")

    # 7. Prepare deterministic run ID, channel, and envelope
    run_id = f"run_{utc_compact_str()}_{caller}_to_{target}_{uuid.uuid4().hex[:8]}"
    prompt_sha256 = hashlib.sha256(prompt.encode("utf-8")).hexdigest()

    ch_name = clean_channel(channel if channel else (
        f"swarm--{swarm_id}" if swarm_id else f"dm--{'--'.join(sorted((caller, target)))}"
    ))
    eff_subject = (subject or f"{role}: {redact_clip(prompt.strip().splitlines()[0], 72, keep='head')}").strip()
    owned_list = _normalize_owned_files(owned_files, repo_path)
    coords_list = list(coords or [])
    refs_list = list(refs or [])
    guide = None
    if eff_guide_mode != "none" and repo_id != GLOBAL_REPO_ID and repo_id in projects_idx:
        guide = project_guide.load_project_guide(root, repo_id, projects_idx)
    guide_hashes = guide["sha256"] if guide else None

    run_dir = runs_dir(root) / run_id
    prompt_file = run_dir / "prompt.txt"
    output_file = run_dir / "last_message.txt"

    cmd_preview: list[str] | None = None
    planned_request: dict[str, Any] | None = None
    input_format = "stdin"
    if spec.driver == "openai_compat_api":
        if not spec.base_url:
            raise ValueError(f"openai_compat_api adapter {spec.seat!r} requires base_url")
        endpoint_preview = _resolve_api_endpoint(spec.base_url, spec.hosting)
        planned_request = {
            "method": "POST",
            "endpoint": endpoint_preview,
            "model": spec.model,
            "effective_model_family": eff_target_family,
            "api_key_env": spec.api_key_env,
            "redirects": "disabled",
        }
    elif spec.driver not in ("agy_service", "mailbox_bridge"):
        cmd_preview, input_format = build_driver_command(
            spec,
            cwd=eff_cwd,
            mode=mode,
            prompt_file=prompt_file,
            output_file=output_file,
            session_id=session_id,
            timeout_sec=eff_timeout_sec,
        )

    boot_ctx_lines = _build_cold_boot_context_lines(
        root,
        repo_id=repo_id,
        cwd=eff_cwd,
        prompt=prompt,
        session_id=session_id,
        vis=vis,
        projects=projects_idx,
    )
    envelope_text = build_prompt_envelope(
        from_seat=caller,
        to_seat=target,
        repo_id=repo_id,
        role=role,
        mode=mode,
        authorized_by=auth_label,
        prompt=prompt,
        channel=ch_name,
        request_msg_id=None,
        swarm_id=swarm_id,
        depth=eff_depth,
        max_depth=eff_max_depth,
        max_nested=max_nested,
        owned_files=owned_list,
        coords=coords_list,
        refs=refs_list,
        guide=guide,
        guide_mode=eff_guide_mode,
        incursion_depth=eff_incursion_depth,
        boot_context_lines=boot_ctx_lines,
    )
    outbound_gate(envelope_text, "envelope", allow_local_paths=(vis == "local_only"))
    prompt_bytes = len(envelope_text.encode("utf-8"))
    prompt_budget_warning: str | None = None
    if prompt_bytes > PROMPT_BUDGET_WARN_BYTES and spec.driver in LOCAL_DISK_DRIVERS:
        prompt_budget_warning = (
            f"Prompt envelope is {prompt_bytes} bytes (>{PROMPT_BUDGET_WARN_BYTES}) for disk-enabled "
            f"driver {spec.driver!r}; consider file references or --guide-mode ref."
        )

    if dry_run:
        return {
            "schema_version": RECEIPT_SCHEMA,
            "status": "DRY_RUN",
            "run_id": run_id,
            "from_seat": caller,
            "to_seat": target,
            "repo_id": repo_id,
            "visibility": vis,
            "cwd": str(eff_cwd),
            "role": role,
            "mode": mode,
            "owned_files": owned_list,
            "isolated_readonly_snapshot": isolated_readonly_snapshot,
            "authorized_by": auth_label,
            "channel": ch_name,
            "depth": eff_depth,
            "max_depth": eff_max_depth,
            "max_nested": max_nested,
            "incursion_depth": eff_incursion_depth,
            "timeout_sec": eff_timeout_sec,
            "adapter": spec.to_dict(),
            "planned_cmd": cmd_preview,
            "planned_request": planned_request,
            "envelope_preview": envelope_text,
            "guide_mode": eff_guide_mode,
            "prompt_bytes": prompt_bytes,
            "prompt_sha256": prompt_sha256,
            "prompt_budget_warning": prompt_budget_warning,
            "project_guide_sha256": guide_hashes,
            "timestamp_utc": utc_now_str(),
        }

    metered = spec.driver != "mailbox_bridge" and spec.model_family != "unknown"
    alloc_warning = None
    if metered:
        decision = alloc_watch.reserve_run(root, platform=spec.model_family, run_id=run_id, ignore_floor=ignore_alloc)
        if decision["decision"] == "BLOCK" and not ignore_alloc:
            state = decision.get("status")
            raise FixedPolicyRefusalError(_ALLOC_BLOCK_MESSAGES.get(state, _ALLOC_BLOCK_MESSAGES[None]))
        if decision["decision"] != "ALLOW":
            alloc_warning = decision["reason"]

    try:
        # 8. Live dispatch: write request to seat_bus first (if enabled) so reply threads cleanly
        request_msg_id: str | None = None
        if post_to_bus:
            req_kind = "audit_request" if role == "auditor" else "request"
            bus_body = prompt
            bus_refs = list(refs_list)
            bus_pin_artifact: str | None = None
            if spec.driver != "mailbox_bridge" and len(prompt) > BUS_PROMPT_COMPACT_CHARS:
                prompt_raw_bytes = len(prompt.encode("utf-8"))
                prompt_ref = f".hzm/runs/{run_id}/prompt.txt"
                preview = redact_clip(prompt, BUS_PROMPT_PREVIEW_CHARS, keep="head").rstrip()
                header_lines = [
                    f"[COMPACT PROMPT SUMMARY — full prompt ({len(prompt)} chars / {prompt_raw_bytes} bytes) stored locally]",
                    f"run_id={run_id} | driver={spec.driver} | prompt_sha256={prompt_sha256}",
                ]
                if not disclose_public:
                    header_lines.append(f"prompt_ref={prompt_ref}")
                    if prompt_ref not in bus_refs:
                        bus_refs.append(prompt_ref)
                header_lines.extend(["--- PREVIEW (first 1500 chars) ---", preview, "... [truncated]"])
                bus_body = "\n".join(header_lines)
                bus_pin_artifact = prompt_sha256
            sent = seat_bus.send_message(
                root,
                repo_arg=repo_id,
                from_seat=caller,
                to_seats=[target],
                subject=eff_subject,
                body=bus_body,
                channel=ch_name,
                kind=req_kind,
                swarm_id=swarm_id,
                parent_run_id=parent_run_id,
                depth=eff_depth,
                coords=coords_list,
                refs=bus_refs,
                pin_artifact_sha=bus_pin_artifact,
                allow_local_paths=(vis == "local_only"),
                resolved=(repo_id, repo_path, vis),
            )
            request_msg_id = sent["message"]["id"]

        if request_msg_id is not None:
            envelope_text = build_prompt_envelope(
                from_seat=caller,
                to_seat=target,
                repo_id=repo_id,
                role=role,
                mode=mode,
                authorized_by=auth_label,
                prompt=prompt,
                channel=ch_name,
                request_msg_id=request_msg_id,
                swarm_id=swarm_id,
                depth=eff_depth,
                max_depth=eff_max_depth,
                max_nested=max_nested,
                owned_files=owned_list,
                coords=coords_list,
                refs=refs_list,
                guide=guide,
                guide_mode=eff_guide_mode,
                incursion_depth=eff_incursion_depth,
                boot_context_lines=boot_ctx_lines,
            )
            outbound_gate(envelope_text, "envelope", allow_local_paths=(vis == "local_only"))
            prompt_bytes = len(envelope_text.encode("utf-8"))
            prompt_budget_warning = (
                f"Prompt envelope is {prompt_bytes} bytes (>{PROMPT_BUDGET_WARN_BYTES}) for disk-enabled "
                f"driver {spec.driver!r}; consider file references or --guide-mode ref."
                if prompt_bytes > PROMPT_BUDGET_WARN_BYTES and spec.driver in LOCAL_DISK_DRIVERS
                else None
            )

        run_dir.mkdir(parents=True, exist_ok=True)
        prompt_file.write_text(envelope_text, encoding="utf-8", newline="\n")
        request_record = {
            "project_guide_sha256": guide_hashes,
            "guide_mode": eff_guide_mode,
            "incursion_depth": eff_incursion_depth,
            "timeout_sec": eff_timeout_sec,
            "prompt_bytes": prompt_bytes,
            "prompt_sha256": prompt_sha256,
            "prompt_budget_warning": prompt_budget_warning,
            "schema_version": RECEIPT_SCHEMA,
            "run_id": run_id,
            "from_seat": caller,
            "to_seat": target,
            "repo_id": repo_id,
            "visibility": vis,
            "cwd": str(eff_cwd),
            "role": role,
            "mode": mode,
            "authorized_by": auth_label,
            "channel": ch_name,
            "request_msg_id": request_msg_id,
            "swarm_id": swarm_id,
            "parent_run_id": parent_run_id,
            "depth": eff_depth,
            "max_depth": eff_max_depth,
            "max_nested": max_nested,
            "adapter": spec.to_dict(),
            "started_utc": utc_now_str(),
        }
        atomic_write_json(run_dir / "request.json", request_record)
        tracker = run_status.RunTracker(
            run_dir,
            {
                "run_id": run_id,
                "from_seat": caller,
                "to_seat": target,
                "repo_id": repo_id,
                "role": role,
                "mode": mode,
                "driver": spec.driver,
                "channel": ch_name,
                "request_msg_id": request_msg_id,
                "timeout_sec": eff_timeout_sec,
                "started_utc": request_record["started_utc"],
            },
        )
        tracker.set("queued")
    except BaseException:
        # No adapter has been called yet. Return this reservation to the account.
        if metered:
            alloc_watch.release_reservation(root, spec.model_family, run_id)
        raise

    # Launch to receipt: guarded, so ANY exception still leaves a terminal status and a receipt.
    cleanup: dict[str, Any] | None = None
    driver_meta: dict[str, Any] = {}
    try:
        t0 = time.monotonic()
        parse_failed = False
        status = "COMPLETED"
        exit_code: int | None = 0
        reply_text = ""
        remote_session_id: str | None = None
        packet_text: str | None = None
        error_text = ""
        interrupted: BaseException | None = None

        if spec.driver == "mailbox_bridge":
            status = "QUEUED_MANUAL"
            if request_msg_id:
                packet_text = seat_bus.export_packet(root, repo_arg=repo_id, msg_id=request_msg_id, channel=ch_name,
                                                     resolved=(repo_id, repo_path, vis))
                if guide and eff_guide_mode == "inline":
                    packet_text += "\n\nProject reference (documentation only)\n" + guide["text"]
                elif guide and eff_guide_mode == "ref":
                    packet_text += f"\n\nproject_guide_ref={repo_id} sha256={json.dumps(guide['sha256'], sort_keys=True)}"
            else:
                packet_text = envelope_text
            reply_text = f"Queued manual bridge packet for {target} on channel {ch_name}."
        elif spec.driver == "agy_service":
            try:
                reply_text, remote_session_id, driver_meta = _dispatch_agy_service(envelope_text, spec, eff_subject)
                status = _dispatched_async_status(remote_session_id)
            except (OSError, RuntimeError, ValueError, json.JSONDecodeError) as exc:
                status = "FAILED"
                exit_code = 1
                error_text = cli_error_text(exc)
                reply_text = ""
                parse_failed = True  # settled as failed / driver_error
        elif spec.driver == "openai_compat_api":
            tracker.set("started")
            _post_started_note(root, post_to_bus=post_to_bus, request_msg_id=request_msg_id, repo_id=repo_id, repo_path=repo_path,
                               caller=caller, target=target, subject=eff_subject, channel=ch_name, run_id=run_id,
                               driver=spec.driver, timeout_sec=eff_timeout_sec, swarm_id=swarm_id, depth=eff_depth,
                               vis=vis)
            tracker.start_heartbeat([])
            try:
                reply_text, remote_session_id, driver_meta = _dispatch_openai_compat_api(envelope_text, spec, eff_timeout_sec)
                if not reply_text:
                    status = "FAILED"
                    exit_code = 1
                    error_text = "The API endpoint returned an empty reply."
            except PolicyRefusalError:
                tracker.stop_heartbeat()
                tracker.set("failed", error_kind="policy_refusal")
                if metered:
                    alloc_watch.release_reservation(root, spec.model_family, run_id)
                raise
            except (OSError, RuntimeError, ValueError, json.JSONDecodeError) as exc:
                status = "FAILED"
                exit_code = 1
                error_text = cli_error_text(exc)
            finally:
                tracker.stop_heartbeat()
        else:
            assert cmd_preview is not None
            child_env = os.environ.copy()
            child_env.update(
                {
                    "HZM_ROOT": str(root),
                    "HZM_PROJECT": repo_id,
                    "HZM_CALL_MODE": mode,
                    "HZM_SEAT": target,
                    "HZM_CALL_DEPTH": str(eff_depth),
                    "HZM_MAX_DEPTH": str(eff_max_depth),
                    "HZM_ALLOWED_NESTED": str(max_nested),
                    "HZM_PARENT_RUN_ID": run_id,
                    "HZM_AUTHORIZED_BY": auth_label,
                    "HZM_ROLE": role,
                }
            )
            if eff_incursion_depth:
                child_env["HZM_INCURSION_DEPTH"] = eff_incursion_depth
            if swarm_id:
                child_env["HZM_SWARM_ID"] = swarm_id
            if spec.driver == "wsl_codex_cli":
                # WSL does not inherit arbitrary Windows environment variables. Translate the
                # cockpit path, and carry seat, project and nesting context into Linux.
                exports = ["HZM_ROOT/p", "HZM_PROJECT", "HZM_SEAT", "HZM_CALL_MODE", "HZM_CALL_DEPTH", "HZM_MAX_DEPTH",
                           "HZM_ALLOWED_NESTED", "HZM_PARENT_RUN_ID", "HZM_AUTHORIZED_BY", "HZM_SWARM_ID",
                           "HZM_ROLE", "HZM_INCURSION_DEPTH"]
                names = {item.split("/")[0] for item in exports}
                previous = [item for item in child_env.get("WSLENV", "").split(":")
                            if item and item.split("/")[0] not in names]
                child_env["WSLENV"] = ":".join(previous + exports)
            stdout_log = run_dir / "stdout.log"
            stderr_log = run_dir / "stderr.log"
            try:
                wire_input: str | None = envelope_text
                if input_format == "agy-stream":
                    wire_input = json.dumps({"event": "user", "message": {"content": envelope_text}}) + "\n"
                elif input_format == "file":
                    wire_input = None
                timed_out = False
                exc_note = ""
                with stdout_log.open("wb") as out_f, stderr_log.open("wb") as err_f:
                    proc, group = _start_contained(
                        cmd_preview,
                        stdin=subprocess.PIPE if wire_input is not None else subprocess.DEVNULL,
                        stdout=out_f,
                        stderr=err_f,
                        cwd=str(eff_cwd),
                        env=child_env,
                    )
                    writer: threading.Thread | None = None
                    # This try owns the process from the line after it started: ANY exception or
                    # BaseException in setup or the wait (status write, Started note, heartbeat, stdin
                    # writer, Ctrl-C) kills and verifies the tree and closes the handles; the run is
                    # then settled with a receipt and the exception re-raised (see `interrupted`).
                    try:
                        tracker.set("started", pid=proc.pid, kill_scope=group.scope, contained=group.contained)
                        _post_started_note(root, post_to_bus=post_to_bus, request_msg_id=request_msg_id,
                                           repo_id=repo_id, repo_path=repo_path, caller=caller, target=target,
                                           subject=eff_subject, channel=ch_name, run_id=run_id, driver=spec.driver,
                                           timeout_sec=eff_timeout_sec, swarm_id=swarm_id, depth=eff_depth, vis=vis)
                        tracker.start_heartbeat([stdout_log, stderr_log, output_file])
                        if wire_input is not None and proc.stdin is not None:
                            # Match text-mode subprocess.run: UTF-8 with platform newlines on stdin.
                            payload = wire_input.replace("\n", os.linesep).encode("utf-8", errors="replace")
                            writer = threading.Thread(target=_feed_stdin, args=(proc.stdin, payload), daemon=True)
                            writer.start()
                        proc.wait(timeout=eff_timeout_sec)
                    except subprocess.TimeoutExpired as exc:
                        timed_out = True
                        exc_note = cli_error_text(exc)
                        cleanup = _kill_tree(group)
                    except BaseException as exc:  # noqa: BLE001 - kill the driver first; re-raised after the receipt.
                        interrupted = exc  # the original is kept; no cleanup step below can replace it
                        cleanup = _kill_tree(group)
                    finally:
                        # Independent cleanup steps: each one runs whatever the others did, and a
                        # failure is recorded (by type) instead of raised.
                        steps: list[tuple[str, Any]] = [("stop heartbeat", tracker.stop_heartbeat),
                                                        ("close job", group.close)]
                        if writer is None or writer.ident is None:
                            # The writer never took ownership of stdin: close it here.
                            if proc.stdin is not None:
                                steps.append(("close stdin", proc.stdin.close))
                        elif writer.is_alive():
                            steps.append(("join stdin writer", lambda: writer.join(timeout=5)))
                        cleanup_errors = _run_cleanup_steps(steps)
                        if cleanup_errors:
                            driver_meta["cleanup_errors"] = cleanup_errors
                raw_out = _read_log_text(stdout_log)
                raw_err = _read_log_text(stderr_log)
                stdout_log.write_text(raw_out, encoding="utf-8", newline="\n")
                stderr_log.write_text(raw_err, encoding="utf-8", newline="\n")
                if interrupted is not None:
                    status = "FAILED"
                    exit_code = 130 if not isinstance(interrupted, Exception) else 1
                    error_text = f"The driver was stopped: the call was interrupted ({type(interrupted).__name__})."
                    reply_text = ""
                elif not timed_out:
                    exit_code = proc.returncode
                    parsed_out = _guarded_parse(spec.driver, raw_out, output_file)
                    if parsed_out is None:
                        parse_failed = True
                        status = "FAILED"
                        exit_code = proc.returncode or 1
                        error_text = "The driver output could not be parsed."
                    else:
                        reply_text, remote_session_id, driver_meta = parsed_out
                    if parse_failed:
                        pass  # settled below as failed / driver_error
                    elif proc.returncode != 0 or driver_meta.get("is_error") is True:
                        status = "FAILED"
                        exit_code = proc.returncode or 1
                        error_text = redact_clip(reply_text if driver_meta.get("is_error") else
                                                 (raw_err or raw_out or "").strip(), 1200)
                    elif driver_meta.get("async") is True:
                        try:
                            status = _dispatched_async_status(remote_session_id)
                        except OperationRefusedError as exc:
                            status = "FAILED"
                            exit_code = 1
                            error_text = cli_error_text(exc)
                            reply_text = ""
                            parse_failed = True  # settled as failed / driver_error
                    elif not reply_text:
                        status = "FAILED"
                        exit_code = 1
                        error_text = "The adapter exited without returning a reply."
                else:
                    status = "TIMEOUT"
                    exit_code = 124
                    salvaged, remote_session_id, partial_meta = (
                        _guarded_parse(spec.driver, raw_out, output_file) or ("", None, {}))
                    if partial_meta:
                        driver_meta.update(partial_meta)
                    if not salvaged and raw_out.strip():
                        salvaged = raw_out.strip()
                    if not salvaged and output_file.is_file():
                        try:
                            salvaged = output_file.read_text(encoding="utf-8", errors="replace").strip()
                        except OSError:
                            salvaged = ""
                    if salvaged:
                        salvaged_tail = redact_clip(salvaged, 8000)
                        driver_meta["partial_output"] = salvaged_tail
                        reply_text = f"[PARTIAL OUTPUT BEFORE TIMEOUT]\n{salvaged_tail}"
                        error_text = f"Timed out after {eff_timeout_sec}s (salvaged {len(salvaged)} chars): {exc_note}"
                    else:
                        error_text = f"Timed out after {eff_timeout_sec}s: {exc_note}"
            except OSError as exc:
                status = "FAILED"
                exit_code = 1
                error_text = cli_error_text(exc)
            if cleanup is not None:
                driver_meta["cleanup"] = cleanup
                if not cleanup["ok"]:
                    error_text = (f"{error_text}\n" if error_text else "") + f"Driver cleanup FAILED: {cleanup['detail']}"

        elapsed_ms = int((time.monotonic() - t0) * 1000)

        # 8b. Idempotently settle per-platform allocation reservation & auto-detect rate-limit hits
        # Settlement can never strand a run: any failure here still ends in a terminal status and a receipt.
        settle_failed = False
        if metered and status != "DISPATCHED_ASYNC":
            try:
                raw_cost = driver_meta.get("total_cost_usd")
                bounded = run_status.bounded_number(raw_cost)
                cost_val: float | None = float(bounded) if bounded is not None else None
                rl_hit = status != "COMPLETED" and alloc_watch.detect_rate_limit_text(f"{error_text}\n{reply_text}")
                alloc_watch.settle_run(
                    root,
                    platform=spec.model_family,
                    run_id=run_id,
                    cost_usd=cost_val,
                    rate_limited=rl_hit,
                    detail=redact_clip(error_text, 200, keep="head") if rl_hit else "",
                )
            except Exception as exc:  # noqa: BLE001 - settlement is bookkeeping; the run must still settle.
                status = "FAILED"
                exit_code = exit_code or 1
                settle_failed = True
                error_text = (f"{error_text}\n" if error_text else "") + (
                    f"Allocation settlement failed: {redact_clip(type(exc).__name__, 60, keep='head')}")
        if "total_cost_usd" in driver_meta and run_status.bounded_number(driver_meta["total_cost_usd"]) is None:
            del driver_meta["total_cost_usd"]  # out-of-range numbers are dropped, never carried into records

        receipt: dict[str, Any] = {
            "project_guide_sha256": guide_hashes,
            "schema_version": RECEIPT_SCHEMA,
            "status": status,
            "run_id": run_id,
            "from_seat": caller,
            "to_seat": target,
            "repo_id": repo_id,
            "visibility": vis,
            "cwd": str(eff_cwd),
            "role": role,
            "mode": mode,
            "owned_files": owned_list,
            "isolated_readonly_snapshot": isolated_readonly_snapshot,
            "authorized_by": auth_label,
            "channel": ch_name,
            "request_msg_id": request_msg_id,
            "reply_msg_id": None,
            "swarm_id": swarm_id,
            "parent_run_id": parent_run_id,
            "depth": eff_depth,
            "max_depth": eff_max_depth,
            "max_nested": max_nested,
            "incursion_depth": eff_incursion_depth,
            "timeout_sec": eff_timeout_sec,
            "driver": spec.driver,
            "model": spec.model,
            "model_family": spec.model_family,
            "hosting": spec.hosting,
            "exit_code": exit_code,
            "elapsed_ms": elapsed_ms,
            "remote_session_id": remote_session_id,
            "provider_handle": remote_session_id,
            "driver_meta": driver_meta,
            "guide_mode": eff_guide_mode,
            "prompt_bytes": prompt_bytes,
            "prompt_sha256": prompt_sha256,
            "prompt_budget_warning": prompt_budget_warning,
            "partial_output": driver_meta.get("partial_output") or None,
            "alloc_warning": alloc_warning,
            "reply_text": reply_text,
            "error": error_text,
            "packet_text": packet_text,
            "receipt_path": str(run_dir / "receipt.json"),
            "finished_utc": utc_now_str(),
            "cleanup": cleanup,
        }
        receipt = _finalize_receipt(receipt)
        atomic_write_json(run_dir / "receipt.json", receipt)
        tracker.set(
            run_status.RECEIPT_TO_STATE.get(status, status.lower()),
            receipt_status=status,
            exit_code=exit_code,
            cleanup=cleanup,
            driver_elapsed_ms=elapsed_ms,
            finished_utc=receipt["finished_utc"],
            error_kind=("driver_error" if (settle_failed or parse_failed) else _error_kind(status, exit_code, interrupted, reply_text))
            if status in ("FAILED", "TIMEOUT") else None,
        )
    except BaseException as exc:  # any failure from launch to receipt still settles the run (re-raised below)
        receipt = _settle_crashed_run(run_dir, tracker, exc, run_id=run_id, caller=caller, target=target,
                                      repo_id=repo_id, metered=metered, root=root, spec=spec,
                                      cleanup=cleanup, cleanup_errors=driver_meta.get("cleanup_errors"))
        if isinstance(exc, PolicyRefusalError) or not isinstance(exc, Exception):
            raise  # settled on disk; a policy refusal or Ctrl-C still reaches the caller
        return receipt
    # 9. Post the response into the seat_bus thread only after the receipt and terminal state are on disk,
    # so a rejected bus message can never strand a finished run in 'started' without a receipt.
    reply_msg_id: str | None = None
    bus_error = ""
    if post_to_bus and status in ("COMPLETED", "FAILED", "TIMEOUT") and (reply_text or error_text):
        reply_kind = "audit_verdict" if (role == "auditor" and status == "COMPLETED") else ("escalation" if status != "COMPLETED" else "reply")
        if status == "COMPLETED":
            body_to_post = reply_text
        elif status == "TIMEOUT" and reply_text:
            body_to_post = f"[{status} exit={exit_code}]\n{error_text}\n\n{reply_text}"
        else:
            body_to_post = f"[{status} exit={exit_code}]\n{error_text}"
        safe_body = _bus_safe(body_to_post, vis)
        try:
            posted = seat_bus.send_message(
                root,
                repo_arg=repo_id,
                from_seat=target,
                to_seats=[caller],
                subject=_bus_safe(f"Re: {eff_subject}", vis),
                body=safe_body,
                channel=ch_name,
                kind=reply_kind,
                reply_to=request_msg_id,
                swarm_id=swarm_id,
                parent_run_id=run_id,
                depth=eff_depth,
                coords=coords_list,
                refs=[f".hzm/runs/{run_id}/receipt.json"] if not disclose_public else [],
                allow_local_paths=(vis == "local_only"),
                resolved=(repo_id, repo_path, vis),
            )
            reply_msg_id = posted["message"]["id"]
        except Exception as exc:  # noqa: BLE001 - the bus is a notification; the receipt is the record.
            bus_error = cli_error_text(exc)
        receipt["reply_msg_id"] = reply_msg_id
        if bus_error:
            receipt["bus_error"] = bus_error
        atomic_write_json(run_dir / "receipt.json", receipt)
        tracker.set(reply_msg_id=reply_msg_id, bus_rejected=bool(bus_error))
    if interrupted is not None:
        raise interrupted
    return receipt


def _kill_tree(group: Any) -> dict[str, Any]:
    """Kill and verify the driver's tree; a kill that raises is reported, never raised."""
    try:
        return group.kill()
    except BaseException as exc:  # noqa: BLE001 - cleanup must not replace the original exception.
        return {"ok": False, "detail": f"kill raised {type(exc).__name__}", "tree_verified": False}


def _run_cleanup_steps(steps: list[tuple[str, Any]]) -> list[str]:
    """Run every step in its own try; return '<step>: <ExceptionType>' for each that raised."""
    errors: list[str] = []
    for name, fn in steps:
        try:
            fn()
        except BaseException as exc:  # noqa: BLE001 - suppress and record; the original is re-raised later.
            errors.append(f"{name}: {type(exc).__name__}")
    return errors


def _finalize_receipt(receipt: dict[str, Any]) -> dict[str, Any]:
    """The receipt builder's last step: the document must serialize as JSON (ASCII-escaped, so a lone
    surrogate cannot fail the write). Runs inside the launch-to-receipt guard."""
    json.dumps(receipt, ensure_ascii=True, sort_keys=True)
    return receipt


def _settle_crashed_run(run_dir: Path, tracker: Any, exc: BaseException, *, run_id: str, caller: str,
                        target: str, repo_id: str, metered: bool, root: Path, spec: Any,
                        cleanup: dict[str, Any] | None = None, cleanup_errors: list[str] | None = None) -> dict[str, Any]:
    """Write a terminal status and a minimal receipt for a run that raised between launch and receipt.
    Each step is best effort and independent, so one failing write cannot block the others."""
    kind = ("policy_refusal" if isinstance(exc, PolicyRefusalError)
            else "driver_error" if isinstance(exc, Exception) else "interrupted")
    receipt: dict[str, Any] = {
        "schema_version": RECEIPT_SCHEMA,
        "status": "FAILED",
        "run_id": run_id,
        "from_seat": caller,
        "to_seat": target,
        "repo_id": repo_id,
        "error": cli_error_text(exc),
        "error_kind": kind,
        "receipt_path": str(run_dir / "receipt.json"),
        "finished_utc": utc_now_str(),
        "cleanup": cleanup,  # kill/verify evidence, kept in the fallback receipt
        "cleanup_errors": cleanup_errors or None,
    }
    try:
        atomic_write_json(run_dir / "receipt.json", receipt)
    except Exception:  # noqa: BLE001, S110 - best effort; the other settlement writes still run.
        pass
    try:
        tracker.stop_heartbeat()
    except Exception:  # noqa: BLE001, S110 - best effort; the other settlement writes still run.
        pass
    try:
        tracker.set("failed", receipt_status="FAILED", error_kind=kind, finished_utc=receipt["finished_utc"])
    except Exception:  # noqa: BLE001, S110 - best effort; the other settlement writes still run.
        pass
    if metered:
        try:
            alloc_watch.settle_run(root, platform=spec.model_family, run_id=run_id, cost_usd=None,
                                   rate_limited=False, detail="")
        except Exception:  # noqa: BLE001, S110 - best effort; the other settlement writes still run.
            pass
    return receipt


def _error_kind(status: str, exit_code: int | None, interrupted: BaseException | None, reply_text: str) -> str:
    """Classify a failure as an enum; status.json carries this instead of any error text."""
    if interrupted is not None:
        return "interrupted" if not isinstance(interrupted, Exception) else "driver_error"
    if status == "TIMEOUT":
        return "timeout"
    if exit_code not in (None, 0, 1):
        return "driver_exit"
    if not reply_text:
        return "no_reply"
    return "driver_error"


def _feed_stdin(stream: Any, payload: bytes) -> None:
    try:
        stream.write(payload)
        stream.flush()
    except (BrokenPipeError, OSError, ValueError):
        pass
    finally:
        try:
            stream.close()
        except (BrokenPipeError, OSError, ValueError):
            pass


_CREATE_SUSPENDED = 0x00000004
_JOB_LIMIT_BREAKAWAY_FLAGS = 0x00000800 | 0x00001000  # BREAKAWAY_OK | SILENT_BREAKAWAY_OK


def _start_contained(cmd: list[str], **popen_kwargs: Any) -> tuple[subprocess.Popen[Any], _ProcessGroup]:
    """Start a driver so its whole tree is contained before it runs a single instruction.

    Windows: create the process suspended, assign it to a fresh Job Object, then resume it, so no
    descendant can exist outside the job. POSIX: a new session/process group.
    """
    if os.name == "nt":
        no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        popen_kwargs["creationflags"] = int(popen_kwargs.get("creationflags", 0)) | _CREATE_SUSPENDED | no_win
    else:
        popen_kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, **popen_kwargs)
    try:
        group = _ProcessGroup(proc)
    except BaseException:
        proc.kill()
        proc.wait(timeout=15)
        raise
    return proc, group


class _ProcessGroup:
    """Owns a driver's whole process tree so a timeout or interrupt can kill it and verify it is gone.

    Windows: a Job Object attached while the driver is still suspended (see ``_start_contained``);
    TerminateJobObject + ActiveProcesses check. ``tree_verified`` is reported only when containment
    was guaranteed from the first instruction and the job is empty after the kill.
    Fallback: ``taskkill /T /F`` (never verified). POSIX: a process group (group checked, tree unverified,
    since a descendant can leave the group with setsid).
    """

    _JOB_BASIC_ACCOUNTING = 1
    _JOB_BASIC_LIMITS = 2

    def __init__(self, proc: subprocess.Popen[Any]) -> None:
        self.proc = proc
        self._job: int | None = None
        self.contained = False
        if os.name == "nt":
            self._job = self._attach_job(proc)
            self.scope = "job" if self._job else "taskkill"
            # Attached while suspended: nothing has run yet, so every descendant inherits the job.
            # Our job never sets a breakaway limit, and Windows resolves breakaway from the child's
            # immediate job upward, stopping at the first job that forbids it, so an enclosing job's
            # (silent) breakaway permission cannot pull a descendant out of ours.
            self.contained = bool(self._job)
            try:
                self._resume(proc)
            except BaseException:
                self.close()  # Never leak the job handle when the driver cannot start.
                raise
        else:
            self.scope = "pgid"

    @staticmethod
    def _resume(proc: subprocess.Popen[Any]) -> None:
        import ctypes

        ntdll = ctypes.WinDLL("ntdll")
        status = ntdll.NtResumeProcess(ctypes.c_void_p(int(proc._handle)))  # type: ignore[attr-defined]
        if status != 0:
            raise OSError(f"Could not resume suspended driver (NTSTATUS {status & 0xFFFFFFFF:#010x})")

    @classmethod
    def _job_breakaway_flags(cls, k32: Any, job: int) -> int:
        """Return our job's breakaway limit bits (expected 0); a failed query counts as unsafe."""
        import ctypes

        class _BasicLimits(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", ctypes.c_uint32), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", ctypes.c_uint32),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", ctypes.c_uint32),
                        ("SchedulingClass", ctypes.c_uint32)]

        info = _BasicLimits()
        if not k32.QueryInformationJobObject(ctypes.c_void_p(job), cls._JOB_BASIC_LIMITS, ctypes.byref(info),
                                             ctypes.sizeof(info), None):
            return -1
        return int(info.LimitFlags) & _JOB_LIMIT_BREAKAWAY_FLAGS

    @staticmethod
    def _attach_job(proc: subprocess.Popen[Any]) -> int | None:
        try:
            import ctypes

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CreateJobObjectW.restype = ctypes.c_void_p
            job = k32.CreateJobObjectW(None, None)
            if not job:
                return None
            if _ProcessGroup._job_breakaway_flags(k32, int(job)) != 0:
                k32.CloseHandle(ctypes.c_void_p(job))
                return None
            handle = getattr(proc, "_handle", None)
            if handle is None or not k32.AssignProcessToJobObject(ctypes.c_void_p(job), ctypes.c_void_p(int(handle))):
                k32.CloseHandle(ctypes.c_void_p(job))
                return None
            return int(job)
        except (OSError, AttributeError, ValueError):
            return None

    def _job_active(self) -> int | None:
        import ctypes

        class _Acct(ctypes.Structure):
            _fields_ = [("t", ctypes.c_int64 * 4), ("TotalPageFaultCount", ctypes.c_uint32),
                        ("TotalProcesses", ctypes.c_uint32), ("ActiveProcesses", ctypes.c_uint32),
                        ("TotalTerminatedProcesses", ctypes.c_uint32)]

        info = _Acct()
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        ok = k32.QueryInformationJobObject(ctypes.c_void_p(self._job), self._JOB_BASIC_ACCOUNTING,
                                           ctypes.byref(info), ctypes.sizeof(info), None)
        return int(info.ActiveProcesses) if ok else None

    def kill(self, wait_sec: float = 10.0) -> dict[str, Any]:
        detail: list[str] = []
        tree_dead: bool | None = None
        if self.scope == "job":
            import ctypes

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            if not k32.TerminateJobObject(ctypes.c_void_p(self._job), 1):
                detail.append(f"TerminateJobObject failed (winerror {ctypes.get_last_error()})")
            deadline = time.monotonic() + wait_sec
            active = self._job_active()
            while active and time.monotonic() < deadline:
                time.sleep(0.1)
                active = self._job_active()
            tree_dead = active == 0
            if not tree_dead:
                detail.append(f"{active if active is not None else 'unknown'} process(es) still active in job")
        elif self.scope == "taskkill":
            try:
                tk = subprocess.run(["taskkill", "/PID", str(self.proc.pid), "/T", "/F"],
                                    capture_output=True, text=True, timeout=15, check=False,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                if tk.returncode != 0:
                    detail.append(f"taskkill exit {tk.returncode}: "
                                  f"{redact_clip((tk.stderr or tk.stdout).strip(), 160, keep='head')}")
            except (OSError, subprocess.SubprocessError) as exc:
                detail.append(f"taskkill error ({type(exc).__name__})")
            tree_dead = None if not detail else False  # Without a job, children cannot be verified.
        else:
            import signal

            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except OSError as exc:
                detail.append(f"killpg failed ({type(exc).__name__})")
        try:
            self.proc.kill()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=wait_sec)
        except subprocess.TimeoutExpired:
            detail.append(f"driver pid {self.proc.pid} still running after kill")
        main_dead = self.proc.poll() is not None
        if self.scope == "pgid":
            try:
                os.killpg(self.proc.pid, 0)
                tree_dead = False
                detail.append("process group still has live members")
            except ProcessLookupError:
                tree_dead = None  # Group is empty, but a setsid descendant cannot be ruled out.
            except OSError:
                tree_dead = False
                detail.append("process group could not be checked")
        ok = main_dead and tree_dead is not False
        verified = bool(tree_dead) and self.scope == "job" and self.contained
        if ok and not verified:
            if self.scope == "pgid":
                detail.append("process group emptied; descendants that left the group are not verifiable")
            else:
                detail.append("children not verifiable without a job object")
        return {"ok": bool(ok), "scope": self.scope, "contained": self.contained, "main_exited": main_dead,
                "tree_verified": verified, "detail": "; ".join(detail) or "tree terminated and verified"}

    def close(self) -> None:
        if self._job:
            import ctypes

            ctypes.WinDLL("kernel32").CloseHandle(ctypes.c_void_p(self._job))
            self._job = None


def _read_log_text(path: Path) -> str:
    try:
        raw = path.read_bytes()
    except OSError:
        return ""
    # Same universal-newline normalization as text-mode subprocess.run.
    return raw.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")


def _post_started_note(
    root: Path,
    *,
    post_to_bus: bool,
    request_msg_id: str | None,
    repo_id: str,
    caller: str,
    target: str,
    subject: str,
    channel: str,
    run_id: str,
    driver: str,
    timeout_sec: int,
    swarm_id: str | None,
    depth: int,
    vis: str,
    repo_path: Path | None = None,
) -> None:
    """Thread a short 'received, started' system note onto the request so bus/HUD show the call is live."""
    if not post_to_bus or not request_msg_id:
        return
    body = (
        f"Received and started. run_id={run_id} | target={target} | driver={driver} | timeout={timeout_sec}s\n"
        f"Live status: hzm runs {run_id}"
    )
    try:
        seat_bus.send_message(
            root,
            repo_arg=repo_id,
            from_seat=target,
            to_seats=[caller],
            subject=_bus_safe(f"Started: {subject}", vis)[:200],
            body=_bus_safe(body, vis),
            channel=channel,
            kind="system",
            priority="low",
            reply_to=request_msg_id,
            swarm_id=swarm_id,
            parent_run_id=run_id,
            depth=depth,
            allow_local_paths=(vis == "local_only"),
            resolved=(repo_id, repo_path, vis) if repo_path is not None else None,
        )
    except (OSError, ValueError):
        pass  # A status note must never fail the call itself.


def _bus_safe(text: str, vis: str) -> str:
    """The one choke point for driver-derived text posted to a channel.

    Uses the same pattern table and escape folding as the bus write gate, so anything the gate would
    refuse is masked instead (for every visibility; local-only stores keep home paths, as the gate allows).
    """
    return redact_secrets(text, keep_local_paths=(vis == "local_only"))


def _emit(payload: dict[str, Any], as_json: bool, code: int = 0) -> int:
    if as_json:
        print(hzm_paths.dumps_redacted(payload))
        return code
    if payload.get("status") == "FAIL":
        print(f"[FAIL] {payload.get('error')}", file=sys.stderr)
        return code
    if payload.get("action") == "probe":
        print(f"Harmonizer Cross-Invoke Probe ({platform.system()} {platform.release()}):")
        for seat, info in sorted(payload["adapters"].items()):
            avail = "READY" if info.get("available") else "FALLBACK"
            ver = f" ({info['version']})" if info.get("version") else ""
            print(
                f"  - {seat:12s} [{avail:8s}] driver={info['driver']:14s} "
                f"family={info['model_family']:10s} hosting={info['hosting']:6s}{ver}"
            )
            if info.get("notes"):
                print(f"      {info['notes']}")
        return code
    if payload.get("action") == "register":
        a = payload["adapter"]
        print(f"[REGISTERED] seat={a['seat']} driver={a['driver']} family={a['model_family']} -> {payload['path']}")
        return code
    if payload.get("action") == "health":
        print("Harmonizer Vendor Seat Wake & Local Server Health:")
        for seat, info in (payload.get("seats") or {}).items():
            print(
                f"  - {seat:8s} [{info['state']:17s}] active={info['active_driver']:16s} "
                f"chain={' -> '.join(info['fallback_chain'])}"
            )
            if info.get("needs_human_recovery") and info.get("human_recovery_hint"):
                print(f"      recover: {info['human_recovery_hint']}")
        svcs = payload.get("services") or {}
        if svcs:
            print("Local Loopback Services:")
            for name, sinfo in svcs.items():
                st_lbl = "ONLINE" if sinfo.get("online") else "OFFLINE"
                print(f"  - {name:10s} [{st_lbl:7s}] {sinfo['url']}  ({sinfo.get('recover_cmd', '')})")
        if payload.get("recovered"):
            print(f"  recovered: {', '.join(payload['recovered'])}")
        return code
    st = payload.get("status")
    inc = f", incursion={payload['incursion_depth']}" if payload.get("incursion_depth") else ""
    print(
        f"[{st}] {payload.get('run_id')} | {payload.get('from_seat')} -> {payload.get('to_seat')} "
        f"({payload.get('driver') or payload.get('adapter', {}).get('driver')}, mode={payload.get('mode')}, "
        f"depth={payload.get('depth')}/{payload.get('max_depth')}{inc})"
    )
    if payload.get("prompt_budget_warning"):
        print(f"  [PROMPT BUDGET WARN] {payload['prompt_budget_warning']}")
    if st == "DRY_RUN":
        if payload.get("planned_request"):
            print(f"  planned_request: {payload.get('planned_request')}")
        else:
            print(f"  planned_cmd: {payload.get('planned_cmd')}")
    elif st == "QUEUED_MANUAL" and payload.get("packet_text"):
        print(payload["packet_text"])
    elif payload.get("reply_text"):
        print("--- REPLY ---")
        print(redact_clip(payload["reply_text"], 2000, keep="head"))
    if payload.get("error"):
        print(f"  error: {payload['error']}", file=sys.stderr)
    return code


HEALTH_SCHEMA = "harmonizer.seat_health.v1"

VENDOR_WAKE_SPECS: dict[str, dict[str, Any]] = {
    "neon": {
        "vendor": "google",
        "label": "Google / Antigravity",
        "fallback_chain": ("agy_service", "agy_cli", "gemini_cli", "mailbox_bridge"),
        "human_recovery_hint": "Run 'agy login' or reopen the Antigravity host app to restore agy_service / CLI auth.",
    },
    "mira": {
        "vendor": "openai",
        "label": "OpenAI / Codex",
        "fallback_chain": ("codex_cli", "wsl_codex_cli", "mailbox_bridge"),
        "human_recovery_hint": "Re-probe after Codex Desktop updates (cross_invoke.py probe), run 'codex login', or reopen Codex Desktop.",
    },
    "claude": {
        "vendor": "anthropic",
        "label": "Anthropic / Claude Code",
        "fallback_chain": ("claude_cli", "mailbox_bridge"),
        "human_recovery_hint": "Run 'claude auth login', reopen Claude Desktop, or re-attach 'claude remote-control'.",
    },
    "local": {
        "vendor": "local_oss",
        "label": "Local OSS / Ollama",
        "fallback_chain": ("openai_compat_api", "ollama_cli", "mailbox_bridge"),
        "human_recovery_hint": "Start local Ollama daemon ('ollama serve') or open the Ollama app.",
    },
}

ALLOWLISTED_LOCAL_RECOVERIES = frozenset({"ollama", "goldwave", "hud", "reprobe"})


def _probe_loopback_http(url: str, timeout: float = 0.35) -> bool:
    """Read-only loopback HTTP health check (refuses non-loopback URLs)."""
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or "").lower()
    if host not in ("127.0.0.1", "localhost", "::1"):
        return False
    try:
        with _http_open(urllib.request.Request(url, method="GET"), timeout) as resp:
            return 200 <= int(resp.status) < 400
    except (OSError, urllib.error.URLError, TimeoutError, ValueError):
        return False


def _probe_agy_service_live() -> bool:
    addr = (os.environ.get("ANTIGRAVITY_LS_ADDRESS") or "").strip()
    tok = (os.environ.get("ANTIGRAVITY_CSRF_TOKEN") or "").strip()
    if not addr or not tok:
        return False
    url = addr if addr.startswith(("http://", "https://")) else f"http://{addr}"
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or "").lower()
    return host in ("127.0.0.1", "localhost", "::1")


def probe_seat_health(
    root: Path,
    *,
    include_services: bool = True,
    include_wsl: bool = False,
) -> dict[str, Any]:
    """Zero-token health & sanctioned wake-chain probe across major vendor seats and local servers.

    Defaults to ``include_wsl=False`` so periodic HUD/cockpit polling never spawns ``wsl.exe``.
    """
    discovered = auto_discover_adapters(check_versions=False, include_wsl=include_wsl)
    custom = load_custom_adapters(root)
    merged: dict[str, dict[str, Any]] = dict(discovered)
    for seat_name, spec in custom.items():
        merged[seat_name] = {**spec.to_dict(), "available": True, "source": "registry"}

    ollama_url = (os.environ.get("HZM_OLLAMA_URL") or "http://127.0.0.1:11434").rstrip("/")
    hud_url = (os.environ.get("HZM_HUD_URL") or "http://127.0.0.1:8787").rstrip("/")
    gw_url = (os.environ.get("HZM_GOLDWAVE_URL") or "http://127.0.0.1:8788").rstrip("/")

    ollama_online = _probe_loopback_http(f"{ollama_url}/api/tags") if include_services else False
    agy_live = _probe_agy_service_live()

    seats_out: dict[str, dict[str, Any]] = {}
    for seat_id, meta in VENDOR_WAKE_SPECS.items():
        primary = merged.get(seat_id) or {}
        chain = list(meta["fallback_chain"])
        ready_drivers: list[str] = []

        if seat_id == "neon":
            if agy_live:
                ready_drivers.append("agy_service")
            if primary.get("driver") == "agy_cli" and primary.get("available"):
                ready_drivers.append("agy_cli")
            gem = merged.get("gemini") or {}
            if gem.get("driver") == "gemini_cli" and gem.get("available"):
                ready_drivers.append("gemini_cli")
        elif seat_id == "mira":
            if primary.get("driver") == "codex_cli" and primary.get("available"):
                ready_drivers.append("codex_cli")
            mira_wsl = merged.get("mira-wsl") or {}
            if (primary.get("driver") == "wsl_codex_cli" and primary.get("available")) or (
                mira_wsl.get("driver") == "wsl_codex_cli" and mira_wsl.get("available")
            ):
                ready_drivers.append("wsl_codex_cli")
        elif seat_id == "claude":
            if primary.get("driver") == "claude_cli" and primary.get("available"):
                ready_drivers.append("claude_cli")
        elif seat_id == "local":
            if ollama_online:
                ready_drivers.append("openai_compat_api")
            if primary.get("driver") == "ollama_cli" and primary.get("available"):
                ready_drivers.append("ollama_cli")

        ready_drivers.append("mailbox_bridge")
        active_driver = ready_drivers[0]
        if active_driver in ("agy_service", "openai_compat_api"):
            state = "ONLINE"
        elif active_driver in ("agy_cli", "codex_cli", "claude_cli", "ollama_cli"):
            state = "CLI_READY"
        elif active_driver != "mailbox_bridge":
            state = "DEGRADED_FALLBACK"
        else:
            state = "OFFLINE"

        needs_human = state == "OFFLINE"
        auto_recoverable = seat_id == "local" and not ollama_online and bool(primary.get("binary"))
        seats_out[seat_id] = {
            "seat": seat_id,
            "vendor": meta["vendor"],
            "label": meta["label"],
            "state": state,
            "active_driver": active_driver,
            "ready_drivers": ready_drivers,
            "fallback_chain": chain,
            "binary": primary.get("binary"),
            "auto_recoverable": auto_recoverable,
            "needs_human_recovery": needs_human,
            "human_recovery_hint": meta["human_recovery_hint"],
        }

    services_out: dict[str, dict[str, Any]] = {}
    if include_services:
        hud_online = _probe_loopback_http(f"{hud_url}/api/health")
        gw_online = _probe_loopback_http(f"{gw_url}/api/status")
        services_out = {
            "hud": {
                "online": hud_online,
                "url": hud_url,
                "auto_recoverable": True,
                "recover_cmd": "python -B tools/cockpit_hud.py --detach --no-browser",
            },
            "goldwave": {
                "online": gw_online,
                "url": gw_url,
                "auto_recoverable": (root / "tools" / "gw_recall.py").is_file(),
                "recover_cmd": "python -B tools/gw_recall.py --start",
            },
            "ollama": {
                "online": ollama_online,
                "url": ollama_url,
                "auto_recoverable": bool((merged.get("local") or {}).get("binary")),
                "recover_cmd": "ollama serve",
            },
        }

    return {
        "schema_version": HEALTH_SCHEMA,
        "status": "PASS",
        "action": "health",
        "utc": utc_now_str(),
        "seats": seats_out,
        "services": services_out,
        "needs_human_count": sum(1 for v in seats_out.values() if v["needs_human_recovery"]),
    }


def recover_local_service(root: Path, target: str) -> dict[str, Any]:
    """Execute one strictly allowlisted, sanctioned local recovery action (never touches auth/credentials)."""
    clean = (target or "").strip().lower()
    if clean not in ALLOWLISTED_LOCAL_RECOVERIES:
        raise ValueError(
            f"Unknown recovery target {target!r}; allowed: {sorted(ALLOWLISTED_LOCAL_RECOVERIES)}"
        )

    if clean == "reprobe":
        return {"target": "reprobe", "ok": True, "health": probe_seat_health(root)}

    flags = (0x08000000 | 0x00000008) if os.name == "nt" else 0
    if clean == "ollama":
        ollama_url = (os.environ.get("HZM_OLLAMA_URL") or "http://127.0.0.1:11434").rstrip("/")
        if _probe_loopback_http(f"{ollama_url}/api/tags"):
            return {"target": "ollama", "ok": True, "already_online": True}
        discovered = auto_discover_adapters(check_versions=False)
        ollama_bin = (discovered.get("local") or {}).get("binary")
        if not ollama_bin:
            return {"target": "ollama", "ok": False, "error": "ollama binary not found on PATH"}
        subprocess.Popen(
            [str(ollama_bin), "serve"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            creationflags=flags,
            close_fds=True,
        )
        for _ in range(20):
            time.sleep(0.2)
            if _probe_loopback_http(f"{ollama_url}/api/tags"):
                return {"target": "ollama", "ok": True, "restarted": True}
        return {"target": "ollama", "ok": False, "error": "ollama serve did not answer /api/tags within 4s"}

    if clean == "goldwave":
        gw_url = (os.environ.get("HZM_GOLDWAVE_URL") or "http://127.0.0.1:8788").rstrip("/")
        if _probe_loopback_http(f"{gw_url}/api/status"):
            return {"target": "goldwave", "ok": True, "already_online": True}
        cli = root / "tools" / "gw_recall.py"
        if not cli.is_file() or cli.is_symlink():
            return {"target": "goldwave", "ok": False, "error": "tools/gw_recall.py not found in workspace"}
        subprocess.run(
            [sys.executable, "-B", str(cli), "--start"],
            capture_output=True,
            timeout=20,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        ok = _probe_loopback_http(f"{gw_url}/api/status")
        return {"target": "goldwave", "ok": ok, "restarted": ok}

    # clean == "hud"
    hud_url = (os.environ.get("HZM_HUD_URL") or "http://127.0.0.1:8787").rstrip("/")
    if _probe_loopback_http(f"{hud_url}/api/health"):
        return {"target": "hud", "ok": True, "already_online": True}
    hud_cli = root / "tools" / "cockpit_hud.py"
    if not hud_cli.is_file() or hud_cli.is_symlink():
        hud_cli = Path(__file__).resolve().with_name("cockpit_hud.py")
    if not hud_cli.is_file():
        return {"target": "hud", "ok": False, "error": "cockpit_hud.py not found"}
    subprocess.run(
        [sys.executable, "-B", str(hud_cli), "--root", str(root), "--detach", "--no-browser"],
        capture_output=True,
        timeout=15,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    ok = _probe_loopback_http(f"{hud_url}/api/health")
    return {"target": "hud", "ok": ok, "restarted": ok}


def wake_seat(
    root: Path,
    *,
    from_seat: str,
    to_seat: str,
    repo_arg: str,
    prompt: str,
    authorized_by: str | None = None,
    mode: str = "read-only",
    role: str = "worker",
    recover: bool = False,
    dry_run: bool = False,
    ignore_alloc: bool = False,
    timeout_sec: int | None = None,
    incursion_depth: str | None = None,
    subject: str | None = None,
) -> dict[str, Any]:
    """Wake a peer seat via its sanctioned health/recovery chain (preserving all invoke_seat guards)."""
    target = clean_seat(to_seat)
    recovery_trace: list[dict[str, Any]] = []
    health = probe_seat_health(root, include_services=True)
    seat_info = (health.get("seats") or {}).get(target)

    if recover and seat_info and seat_info.get("auto_recoverable") and target == "local":
        if dry_run:
            # A preview must never start or restart a local daemon.
            recovery_trace.append({"target": "ollama", "action": "skipped", "reason": "dry_run"})
        else:
            rec = recover_local_service(root, "ollama")
            recovery_trace.append(rec)
            health = probe_seat_health(root, include_services=True)
            seat_info = (health.get("seats") or {}).get(target)

    candidates: list[str | None] = [None]
    if seat_info:
        candidates = list(seat_info.get("ready_drivers") or ["mailbox_bridge"])
    last_res: dict[str, Any] | None = None

    for drv in candidates:
        res = invoke_seat(
            root,
            from_seat=from_seat,
            to_seat=target,
            repo_arg=repo_arg,
            prompt=prompt,
            subject=subject or f"Wake {target} ({repo_arg})",
            mode=mode,
            role=role,
            authorized_by=authorized_by,
            driver_override=drv,
            timeout_sec=timeout_sec,
            dry_run=dry_run,
            ignore_alloc=ignore_alloc,
            incursion_depth=incursion_depth,
        )
        last_res = res
        if res.get("status") in ("COMPLETED", "DRY_RUN", "QUEUED_MANUAL", "DISPATCHED_ASYNC"):
            res["wake_recovery_trace"] = recovery_trace
            if seat_info:
                res["seat_health_state"] = seat_info["state"]
                res["human_recovery_hint"] = seat_info["human_recovery_hint"]
            return res
        recovery_trace.append({"driver_failed": drv, "status": res.get("status"), "error": res.get("error")})

    assert last_res is not None
    last_res["wake_recovery_trace"] = recovery_trace
    if seat_info:
        last_res["human_recovery_hint"] = seat_info["human_recovery_hint"]
    return last_res


def build_parser() -> argparse.ArgumentParser:
    p = SafeArgumentParser(description="Harmonizer platform-agnostic cross-seat invocation engine.")
    p.add_argument("--root", help="Workspace root containing projects.json")
    p.add_argument("--json", action="store_true")
    common = SafeArgumentParser(add_help=False)
    common.add_argument("--root", default=argparse.SUPPRESS)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    sub = p.add_subparsers(dest="cmd", required=True)
    pb = sub.add_parser("bind-workspace", help="Remember a trusted cockpit for project calls")
    pb.add_argument("path")

    pp = sub.add_parser("probe", parents=[common], help="Discover installed local AI CLIs and registered adapters")
    pp.add_argument("--versions", action="store_true", help="Run --version checks on discovered CLIs (zero tokens)")

    ph = sub.add_parser("health", parents=[common], help="Probe vendor seat wake readiness & local server health (zero tokens)")
    ph.add_argument(
        "--recover-local",
        nargs="*",
        choices=sorted(ALLOWLISTED_LOCAL_RECOVERIES),
        help="Optionally recover allowlisted local loopback services (ollama, goldwave, hud, reprobe)",
    )

    pw = sub.add_parser("wake", parents=[common], help="Wake a peer seat via its sanctioned driver/fallback chain")
    pw.add_argument("--from", dest="from_seat", default=os.environ.get("HZM_SEAT"), required=not os.environ.get("HZM_SEAT"))
    pw.add_argument("--to", dest="to_seat", required=True)
    pw.add_argument("--repo", default=GLOBAL_REPO_ID)
    pw.add_argument("--subject")
    pw_grp = pw.add_mutually_exclusive_group(required=True)
    pw_grp.add_argument("--prompt")
    pw_grp.add_argument("--prompt-file")
    pw.add_argument("--mode", default="read-only", choices=VALID_MODES)
    pw.add_argument("--role", default="worker", choices=VALID_ROLES)
    pw.add_argument("--authorized-by", help="Human directing this wake call (required for live non-mailbox wakes)")
    pw.add_argument("--recover", action="store_true", help="Attempt allowlisted local daemon recovery before waking")
    pw.add_argument("--dry-run", action="store_true")
    pw.add_argument("--ignore-alloc", action="store_true")
    pw.add_argument("--depth", dest="incursion_depth", type=str.upper, choices=VALID_INCURSION_DEPTHS, default=None)
    pw.add_argument("--timeout", type=int, default=None)

    pr = sub.add_parser("register", parents=[common], help="Register or override a seat adapter in .hzm/adapters.json")
    pr.add_argument("--seat", required=True)
    pr.add_argument("--driver", required=True, choices=VALID_DRIVERS)
    pr.add_argument("--binary")
    pr.add_argument("--model")
    pr.add_argument("--effort")
    pr.add_argument("--model-family", default="unknown")
    pr.add_argument("--hosting", choices=VALID_HOSTINGS)
    pr.add_argument("--read-only-only", action="store_true")
    pr.add_argument("--enforceable-read-only", action="store_true", help="Mark custom command driver as enforcing read-only isolation")
    pr.add_argument("--cmd-template", nargs="+", help="Argv template tokens for driver=command")
    pr.add_argument("--extra-args", nargs="*", default=[])
    pr.add_argument("--wsl-distro")
    pr.add_argument("--wsl-binary")
    pr.add_argument("--base-url", help="Base URL for driver=openai_compat_api (https:// for cloud, loopback for local)")
    pr.add_argument("--api-key-env", help="Env var name holding Bearer token for driver=openai_compat_api (never raw secret)")
    pr.add_argument("--notes", default="")

    pru = sub.add_parser("runs", parents=[common], help="List recent cross-seat runs with live state (read-only)")
    pru.add_argument("run_id", nargs="?", help="Show one run's status and state history")
    pru.add_argument("--limit", type=int, default=15)
    pru.add_argument("--active", action="store_true", help="Only queued/started/working runs")

    pi = sub.add_parser("invoke", aliases=["call"], parents=[common], help="Invoke a target seat through its registered/discovered adapter")
    pi.add_argument("--from", dest="from_seat", default=os.environ.get("HZM_SEAT"), required=not os.environ.get("HZM_SEAT"))
    pi.add_argument("--to", dest="to_seat", required=True)
    pi.add_argument("--repo", help="Project ID. Project calls inherit or infer it from a registered checkout.")
    pi.add_argument("--subject")
    prompt_grp = pi.add_mutually_exclusive_group(required=True)
    prompt_grp.add_argument("--prompt")
    prompt_grp.add_argument("--prompt-file")
    pi.add_argument("--mode", default="read-only", choices=VALID_MODES)
    pi.add_argument("--role", default="worker", choices=VALID_ROLES)
    pi.add_argument("--authorized-by", help="Human directing this invocation (required for live non-mailbox calls)")
    pi.add_argument("--channel")
    pi.add_argument("--driver", choices=VALID_DRIVERS)
    pi.add_argument("--model")
    pi.add_argument("--cwd", type=Path)
    pi.add_argument("--session-id")
    pi.add_argument(
        "--depth",
        dest="incursion_depth",
        type=str.upper,
        choices=VALID_INCURSION_DEPTHS,
        default=None,
        help="Dynamic incursion depth profile (D0=60s/none, D1=120s/ref, D2=180s/ref, D3=300s/auto)",
    )
    pi.add_argument(
        "--timeout",
        type=int,
        default=None,
        help="Timeout in seconds (defaults to 300, or calibrated by --depth)",
    )
    pi.add_argument("--swarm", dest="swarm_id")
    pi.add_argument("--parent-run")
    pi.add_argument("--max-depth", type=int)
    pi.add_argument("--max-nested", type=int, default=0)
    pi.add_argument("--owned-files", nargs="*")
    pi.add_argument("--readonly-snapshot", action="store_true", help="Caller affirms execution runs inside an isolated read-only snapshot")
    pi.add_argument("--coords", nargs="*")
    pi.add_argument("--refs", nargs="*")
    pi.add_argument("--no-bus", action="store_true")
    pi.add_argument("--dry-run", action="store_true")
    pi.add_argument("--ignore-alloc", action="store_true", help="Bypass per-platform allocation floor check")
    pi.add_argument(
        "--guide-mode",
        default=None,
        choices=VALID_GUIDE_MODES,
        help="Project guide delivery: auto (default: ref for disk CLIs, inline otherwise), inline, ref, or none",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    use_utf8_output()
    with redacting_output():  # every stdout/stderr write of the CLI is redacted (one choke point)
        return _main(argv)


def _main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.cmd == "bind-workspace":
            root = call_workspace(args.path)
            if not load_projects_index(root):
                raise InputRefusedError("Register at least one project before binding this workspace.")
            atomic_write_json(workspace_binding(), {"root": str(root)})
            print(f"Bound project calls to {root}")
            return 0
        if args.cmd == "runs":
            # Same cockpit as `hzm call` (bind-workspace, --root, HZM_ROOT), so a run is never missing.
            try:
                root = call_workspace(args.root)
            except ValueError:
                root = discover_root(args.root)
        else:
            root = call_workspace(args.root) if args.cmd == "call" else discover_root(args.root)
        if args.cmd == "runs":
            if args.run_id:
                row, status_doc = run_status.read_status(root, args.run_id)
                if args.json:
                    print(hzm_paths.dumps_redacted({"run": row, "status": status_doc}))
                else:
                    print(run_status.format_run_detail(row, status_doc))
                return 0
            rows = run_status.list_runs(root, limit=max(1, args.limit), active_only=args.active)
            if args.json:
                print(hzm_paths.dumps_redacted({"runs": rows}))
            else:
                print(run_status.format_runs_table(rows))
            return 0
        if args.cmd == "health":
            recovered: list[str] = []
            if args.recover_local is not None:
                targets = args.recover_local or ["reprobe", "ollama", "goldwave", "hud"]
                for tgt in targets:
                    r = recover_local_service(root, tgt)
                    if r.get("ok"):
                        recovered.append(tgt)
            res = probe_seat_health(root, include_services=True)
            if recovered:
                res["recovered"] = recovered
            return _emit(res, args.json)
        if args.cmd == "wake":
            prompt_text = (
                sys.stdin.read()
                if args.prompt_file == "-"
                else Path(args.prompt_file).read_text(encoding="utf-8")
                if args.prompt_file
                else args.prompt
            )
            res = wake_seat(
                root,
                from_seat=args.from_seat,
                to_seat=args.to_seat,
                repo_arg=args.repo,
                prompt=prompt_text,
                authorized_by=args.authorized_by,
                mode=args.mode,
                role=args.role,
                recover=args.recover,
                dry_run=args.dry_run,
                ignore_alloc=args.ignore_alloc,
                timeout_sec=args.timeout,
                incursion_depth=args.incursion_depth,
                subject=args.subject,
            )
            code = 0 if res["status"] in ("COMPLETED", "DRY_RUN", "QUEUED_MANUAL", "DISPATCHED_ASYNC") else 1
            return _emit(res, args.json, code=code)
        if args.cmd == "probe":
            discovered = auto_discover_adapters(check_versions=args.versions)
            custom = load_custom_adapters(root)
            merged = dict(discovered)
            for seat, spec in custom.items():
                merged[seat] = {**spec.to_dict(), "available": True, "version": "", "source": "registry"}
            return _emit(
                {
                    "schema_version": REGISTRY_SCHEMA,
                    "status": "PASS",
                    "action": "probe",
                    "registry_path": str(adapters_registry_path(root)),
                    "adapters": merged,
                },
                args.json,
            )
        if args.cmd == "register":
            spec = AdapterSpec.from_dict(
                {
                    "seat": args.seat,
                    "driver": args.driver,
                    "binary": args.binary,
                    "model": args.model,
                    "effort": args.effort,
                    "model_family": args.model_family,
                    "hosting": args.hosting,
                    "supports_write": not args.read_only_only and args.driver not in ("ollama_cli", "mailbox_bridge"),
                    "enforceable_read_only": args.enforceable_read_only or (args.driver in ENFORCEABLE_READ_ONLY_DRIVERS),
                    "cmd_template": args.cmd_template or [],
                    "extra_args": args.extra_args or [],
                    "wsl_distro": args.wsl_distro,
                    "wsl_binary": args.wsl_binary,
                    "base_url": args.base_url,
                    "api_key_env": args.api_key_env,
                    "notes": args.notes,
                }
            )
            return _emit(register_adapter(root, spec), args.json)
        if args.cmd in ("invoke", "call"):
            projects_idx = load_projects_index(root)
            project = args.repo or GLOBAL_REPO_ID
            if args.cmd == "call":
                project = call_project(root, args.repo, projects=projects_idx)
                if args.cwd and args.cwd.resolve() != _resolve_repo_cached(root, project, projects_idx)[1]:
                    raise InputRefusedError("Project calls run in the selected checkout. Omit --cwd.")
                if os.environ.get("HZM_PARENT_RUN_ID") and os.environ.get("HZM_CALL_MODE") == "read-only" and args.mode != "read-only":
                    raise FixedPolicyRefusalError("Nested project calls inherit the parent's read-only mode.")
            prompt_text = (
                sys.stdin.read()
                if args.prompt_file == "-"
                else Path(args.prompt_file).read_text(encoding="utf-8")
                if args.prompt_file
                else args.prompt
            )
            if args.owned_files is not None and not [f for f in args.owned_files if str(f).strip()]:
                raise InputRefusedError("--owned-files was given but names no file; omit it or name files.")
            res = invoke_seat(
                root,
                from_seat=args.from_seat,
                to_seat=args.to_seat,
                repo_arg=project,
                prompt=prompt_text,
                subject=args.subject,
                mode=args.mode,
                role=args.role,
                authorized_by=args.authorized_by,
                channel=args.channel,
                driver_override=args.driver,
                model_override=args.model,
                cwd_override=args.cwd,
                session_id=args.session_id,
                timeout_sec=args.timeout,
                swarm_id=args.swarm_id,
                parent_run_id=args.parent_run or os.environ.get("HZM_PARENT_RUN_ID"),
                max_depth=args.max_depth,
                max_nested=args.max_nested,
                owned_files=args.owned_files,
                isolated_readonly_snapshot=args.readonly_snapshot,
                coords=args.coords,
                refs=args.refs,
                post_to_bus=not args.no_bus,
                dry_run=args.dry_run,
                ignore_alloc=args.ignore_alloc,
                guide_mode=args.guide_mode,
                incursion_depth=args.incursion_depth,
                projects=projects_idx,
            )
            code = 0 if res["status"] in ("COMPLETED", "DRY_RUN", "QUEUED_MANUAL", "DISPATCHED_ASYNC") else 1
            if args.cmd == "call" and res["status"] in ("QUEUED_MANUAL", "DISPATCHED_ASYNC"):
                code = 3  # Accepted but no peer answer yet.
            return _emit(res, args.json, code=code)
        raise ValueError(f"Unknown command: {args.cmd}")
    except PolicyRefusalError as exc:
        return _emit({"status": "FAIL", "error": cli_error_text(exc), "code": "POLICY_REFUSAL"}, args.json, code=4)
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, json.JSONDecodeError) as exc:
        return _emit({"status": "FAIL", "error": cli_error_text(exc)}, args.json, code=1)


if __name__ == "__main__":
    raise SystemExit(main())
