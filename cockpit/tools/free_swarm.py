#!/usr/bin/env python3
"""Zero-cost & free-tier multi-vendor execution swarmer for Human AI Cockpit.

Dispatches clearly specified, immediately implementable subtasks ("execution
swarms") across all armed free-compute LLM providers (local Ollama GPU + free
cloud OpenAI-compatible tiers: Groq, Cerebras, Google AI Studio Gemini,
OpenRouter `:free`, NVIDIA NIM, Cloudflare Workers AI, Hugging Face Inference
Router, Mistral Experiment, Cohere Trial, SambaNova) with:

1. Unified locked secret vault outside all git checkouts and outside HZM_ROOT:
   ``~/.config/hzm-auth/free_compute.json`` (shared with ``cross_invoke.py``).
2. Fail-closed privacy firewall: scans every prompt and attached input file for
   paths, secrets, and optional operator blocklist terms before ANY cloud call;
   ``--privacy local_only`` routes strictly to local loopback Ollama.
3. Automatic cross-vendor failover + 429 cooldown rotation: if one free tier
   hits RPM/TPM/RPD limits (HTTP 429) or transient 5xx errors, the task spills
   seamlessly to the next armed free vendor.
4. Optional verification-and-retry loop: when a fanout task specifies an
   ``output_file`` and shell-free ``verify_cmd`` (e.g. ``python -m py_compile``
   or ``pytest``), a failing draft is automatically retried on a different free
   vendor with the exact failure output.

Commands:
  python -B tools/free_swarm.py catalog [--json]
  python -B tools/free_swarm.py probe [--live] [--json]
  python -B tools/free_swarm.py add-key --vendor groq [--from-env] [--json]
  python -B tools/free_swarm.py models --vendor ollama [--filter coder] [--json]
  python -B tools/free_swarm.py run --prompt "..." [--role coder|fast|default] [--json]
  python -B tools/free_swarm.py fanout --spec tasks.json --out-dir out/ [--workers 4] [--json]
  python -B tools/free_swarm.py usage [--hours 24] [--json]
"""

from __future__ import annotations

import argparse
import getpass
import ipaddress
import json
import os
import re
import socket
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import hzm_paths

SCHEMA_USAGE = "hzm.free_swarm_usage.v1"
SCHEMA_REPORT = "hzm.free_swarm_report.v1"
VAULT_FILENAME = "free_compute.json"

VALID_ROLES = ("default", "fast", "coder")
VALID_PRIVACY = ("public_safe", "local_only")
DEFAULT_NODE_PRIORITY = 900
DEFAULT_COOLDOWN_SEC = 35.0
MAX_COOLDOWN_SEC = 300.0
CODE_FENCE_RE = re.compile(r"```[a-zA-Z0-9_+-]*\r?\n(.*?)```", re.DOTALL)

EXTRA_SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(r"\b(?:sk-ant-[A-Za-z0-9_-]{16,}|sk-proj-[A-Za-z0-9_-]{16,})\b"),
        "API secret token",
    ),
    (
        re.compile(r"\b(?:AKIA[0-9A-Z]{16}|xox[baprs]-[0-9A-Za-z-]{16,}|gsk_[A-Za-z0-9]{20,})\b"),
        "cloud or provider secret token",
    ),
    (
        re.compile(r"\b(?:sk-or-v1-[A-Za-z0-9]{20,}|nvapi-[A-Za-z0-9_-]{20,}|hf_[A-Za-z0-9]{20,})\b"),
        "LLM vendor secret token",
    ),
    (
        re.compile(r"(?i)\bauthorization\s*:\s*(?:bearer|oauth)\s+\S+"),
        "authorization header",
    ),
    (
        re.compile(r"(?i)(?:\.config[/\\]hzm-auth|audit_lane[/\\]seat_flags)"),
        "private local auth or seat-flag path",
    ),
]


@dataclass(frozen=True)
class VendorSpec:
    vendor_id: str
    display_name: str
    base_url: str
    api_key_env: str
    default_model: str
    fast_model: str
    coder_model: str
    hosting: str  # "local" | "cloud"
    local_only_safe: bool
    card_required: bool
    data_policy: str  # "local_private_ok" | "free_tier_standard" | "free_tier_may_train" | "eval_only"
    free_quota: str
    signup_url: str
    needs_account_id: bool = False
    account_id_env: str = ""
    extra_headers: tuple[tuple[str, str], ...] = ()
    priority: int = 50


VENDOR_CATALOG: dict[str, VendorSpec] = {
    "groq": VendorSpec(
        vendor_id="groq",
        display_name="GroqCloud LPU",
        base_url="https://api.groq.com/openai/v1",
        api_key_env="GROQ_API_KEY",
        default_model="openai/gpt-oss-120b",
        fast_model="openai/gpt-oss-20b",
        coder_model="openai/gpt-oss-120b",
        hosting="cloud",
        local_only_safe=False,
        card_required=False,
        data_policy="free_tier_standard",
        free_quota="~30 RPM, 1k+ RPD (TPM capped); ultra-fast LPU",
        signup_url="https://console.groq.com/keys",
        priority=10,
    ),
    "cerebras": VendorSpec(
        vendor_id="cerebras",
        display_name="Cerebras Inference",
        base_url="https://api.cerebras.ai/v1",
        api_key_env="CEREBRAS_API_KEY",
        default_model="gpt-oss-120b",
        fast_model="qwen-3.8-27b",
        coder_model="gpt-oss-120b",
        hosting="cloud",
        local_only_safe=False,
        card_required=False,
        data_policy="free_tier_standard",
        free_quota="High tok/s wafer-scale; up to ~1M tok/day shared tier",
        signup_url="https://cloud.cerebras.ai",
        priority=15,
    ),
    "gemini": VendorSpec(
        vendor_id="gemini",
        display_name="Google AI Studio (Gemini Free)",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        api_key_env="GEMINI_API_KEY",
        default_model="gemini-3.5-flash-lite",
        fast_model="gemini-3.5-flash-lite",
        coder_model="gemini-3.5-flash-lite",
        hosting="cloud",
        local_only_safe=False,
        card_required=False,
        data_policy="free_tier_may_train",
        free_quota="Up to ~1,500 RPD Flash/Lite; 1M ctx (prompts may train)",
        signup_url="https://aistudio.google.com/apikey",
        priority=20,
    ),
    "openrouter": VendorSpec(
        vendor_id="openrouter",
        display_name="OpenRouter (:free Pool)",
        base_url="https://openrouter.ai/api/v1",
        api_key_env="OPENROUTER_API_KEY",
        default_model="openrouter/free",
        fast_model="openrouter/free",
        coder_model="openrouter/free",
        hosting="cloud",
        local_only_safe=False,
        card_required=False,
        data_policy="free_tier_may_train",
        free_quota="20 RPM / 50 RPD free (1,000 RPD after one-time $10 deposit)",
        signup_url="https://openrouter.ai/keys",
        extra_headers=(("X-Title", "harmonizer-free-swarm"),),
        priority=25,
    ),
    "nvidia": VendorSpec(
        vendor_id="nvidia",
        display_name="NVIDIA NIM Developer",
        base_url="https://integrate.api.nvidia.com/v1",
        api_key_env="NVIDIA_API_KEY",
        default_model="minimaxai/minimax-m3.1-flash",
        fast_model="google/gemma-3-12b-it",
        coder_model="moonshotai/kimi-k3.1-pro",
        hosting="cloud",
        local_only_safe=False,
        card_required=False,
        data_policy="eval_only",
        free_quota="~40 RPM developer prototyping credits (non-prod)",
        signup_url="https://build.nvidia.com",
        priority=30,
    ),
    "cloudflare": VendorSpec(
        vendor_id="cloudflare",
        display_name="Cloudflare Workers AI",
        base_url="https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/v1",
        api_key_env="CLOUDFLARE_API_TOKEN",
        default_model="@cf/openai/gpt-oss-20b",
        fast_model="@cf/meta/llama-3.1-8b-instruct",
        coder_model="@cf/openai/gpt-oss-120b",
        hosting="cloud",
        local_only_safe=False,
        card_required=False,
        data_policy="free_tier_standard",
        free_quota="10,000 Neurons/day forever (requires account_id + token)",
        signup_url="https://dash.cloudflare.com",
        needs_account_id=True,
        account_id_env="CLOUDFLARE_ACCOUNT_ID",
        priority=35,
    ),
    "huggingface": VendorSpec(
        vendor_id="huggingface",
        display_name="Hugging Face Inference Router",
        base_url="https://router.huggingface.co/v1",
        api_key_env="HF_TOKEN",
        default_model="Qwen/Qwen2.5-Coder-32B-Instruct",
        fast_model="meta-llama/Llama-3.1-8B-Instruct",
        coder_model="Qwen/Qwen2.5-Coder-32B-Instruct",
        hosting="cloud",
        local_only_safe=False,
        card_required=False,
        data_policy="free_tier_standard",
        free_quota="Monthly free serverless inference credits across providers",
        signup_url="https://huggingface.co/settings/tokens",
        priority=40,
    ),
    "mistral": VendorSpec(
        vendor_id="mistral",
        display_name="Mistral Experiment Plan",
        base_url="https://api.mistral.ai/v1",
        api_key_env="MISTRAL_API_KEY",
        default_model="mistral-small-latest",
        fast_model="ministral-8b-latest",
        coder_model="codestral-latest",
        hosting="cloud",
        local_only_safe=False,
        card_required=False,
        data_policy="free_tier_may_train",
        free_quota="Free Experiment tier (phone verification; prompts may train)",
        signup_url="https://console.mistral.ai/api-keys",
        priority=45,
    ),
    "cohere": VendorSpec(
        vendor_id="cohere",
        display_name="Cohere Trial API",
        base_url="https://api.cohere.ai/compatibility/v1",
        api_key_env="COHERE_API_KEY",
        default_model="command-a-03-2025",
        fast_model="command-r7b-12-2024",
        coder_model="command-a-03-2025",
        hosting="cloud",
        local_only_safe=False,
        card_required=False,
        data_policy="eval_only",
        free_quota="1,000 calls/month evaluation trial key (non-commercial)",
        signup_url="https://dashboard.cohere.com/api-keys",
        priority=50,
    ),
    "sambanova": VendorSpec(
        vendor_id="sambanova",
        display_name="SambaNova Cloud",
        base_url="https://api.sambanova.ai/v1",
        api_key_env="SAMBANOVA_API_KEY",
        default_model="gpt-oss-120b",
        fast_model="MiniMax-M3.1-Flash",
        coder_model="GLM-5.3",
        hosting="cloud",
        local_only_safe=False,
        card_required=True,
        data_policy="free_tier_standard",
        free_quota="Fast RDU developer prototyping tier (card required)",
        signup_url="https://cloud.sambanova.ai",
        priority=55,
    ),
    "ollama": VendorSpec(
        vendor_id="ollama",
        display_name="Local Ollama GPU (Loopback)",
        base_url="http://127.0.0.1:11434/v1",
        api_key_env="",
        default_model="qwen2.5-coder:14b",
        fast_model="qwen2.5-coder:14b",
        coder_model="qwen2.5-coder:32b",
        hosting="local",
        local_only_safe=True,
        card_required=False,
        data_policy="local_private_ok",
        free_quota="Unlimited $0 local GPU compute; 100% private",
        signup_url="http://127.0.0.1:11434",
        priority=60,
    ),
}


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Block 3xx redirects so API keys can never be forwarded to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            f"Refusing HTTP {code} redirect on authenticated request (target suppressed)",
            headers,
            fp,
        )


def _http_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_NoRedirectHandler())


def _is_inside_git_repo(path: Path) -> bool:
    cur = path
    while True:
        if (cur / ".git").exists():
            return True
        if cur.parent == cur:
            return False
        cur = cur.parent


def _reject_path_symlinks(path: Path) -> None:
    cur = path
    seen: set[Path] = set()
    while cur not in seen:
        seen.add(cur)
        if cur.exists() and (cur.is_symlink() or getattr(os.path, "isjunction", lambda _: False)(cur)):
            raise ValueError(f"Refusing symlink/junction path: {cur}")
        if cur.parent == cur:
            break
        cur = cur.parent


def resolve_vault_dir(root: Path, explicit: str | None = None) -> Path:
    raw = explicit or os.environ.get("HZM_AUTH_DIR")
    vault = Path(raw).expanduser() if raw else (Path.home() / ".config" / "hzm-auth")
    _reject_path_symlinks(vault)
    resolved_vault = vault.resolve()
    resolved_root = root.resolve()
    if resolved_vault == resolved_root or resolved_vault.is_relative_to(resolved_root):
        raise ValueError("Refusing auth vault inside HZM_ROOT; place HZM_AUTH_DIR outside workspace.")
    if _is_inside_git_repo(resolved_vault):
        raise ValueError("Refusing auth vault inside a git repository.")
    return resolved_vault


def resolve_state_dir(explicit: str | None = None) -> Path:
    raw = explicit or os.environ.get("HZM_FREE_SWARM_STATE_DIR")
    state = Path(raw).expanduser() if raw else (Path.home() / ".local" / "state" / "hzm-free-swarm")
    _reject_path_symlinks(state)
    return state.resolve()


def _restrict_permissions(path: Path, *, is_dir: bool, strict: bool = False) -> None:
    if os.name == "nt":
        user = os.environ.get("USERNAME") or ""
        if not user:
            if strict:
                raise RuntimeError(f"Refusing to leave {path} unlocked: USERNAME env var is unset.")
            return
        grant = f"{user}:(OI)(CI)F" if is_dir else f"{user}:F"
        try:
            proc = subprocess.run(
                ["icacls", str(path), "/inheritance:r", "/grant:r", grant],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
        except OSError as exc:
            if strict:
                raise RuntimeError(f"Failed to lock NTFS permissions on {path}: {exc}") from None
            return
        if strict and proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip()
            raise RuntimeError(f"Failed to lock NTFS permissions on {path}: {detail}")
        return
    try:
        mode = stat.S_IRWXU if is_dir else (stat.S_IRUSR | stat.S_IWUSR)
        os.chmod(path, mode)
    except OSError as exc:
        if strict:
            raise RuntimeError(f"Failed to chmod {path}: {exc}") from None


def _load_vault_store(vault: Path) -> dict[str, Any]:
    path = vault / VAULT_FILENAME
    if not path.is_file():
        return {}
    if path.is_symlink():
        raise ValueError(f"Refusing symlink credential store: {path}")
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise TypeError(f"Expected JSON object in {path.name}")
    return data


def _save_vault_store(vault: Path, store: dict[str, Any]) -> Path:
    vault.mkdir(parents=True, exist_ok=True)
    _restrict_permissions(vault, is_dir=True, strict=True)
    dest = vault / VAULT_FILENAME
    if dest.is_symlink():
        raise ValueError(f"Refusing symlink credential store: {dest}")
    hzm_paths.atomic_write_json(dest, store)
    _restrict_permissions(dest, is_dir=False, strict=True)
    return dest


def _read_blocklist(vault: Path) -> list[str]:
    path = vault / "blocklist.txt"
    if not path.is_file() or path.is_symlink():
        return []
    return [
        line.strip()
        for line in path.read_text(encoding="utf-8-sig").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def check_cloud_safe_text(fields: list[str], vault: Path | None = None) -> None:
    """Block personal paths, secrets, and operator blocklist entries before cloud dispatch."""
    expanded: list[str] = []
    for item in fields:
        if item:
            expanded.append(item)
            norm = item.replace("\\\\", "\\").replace("\\", "/")
            if norm != item:
                expanded.append(norm)
    hzm_paths.check_safe_text(expanded, allow_local_paths=False)
    joined = "\n".join(expanded)
    for pat, label in EXTRA_SECRET_PATTERNS:
        if pat.search(joined):
            raise ValueError(f"Refusing cloud free-tier prompt containing {label}.")
    if vault is not None:
        lowered = joined.lower()
        for term in _read_blocklist(vault):
            if term.lower() in lowered:
                raise ValueError("Refusing cloud free-tier prompt matching operator blocklist.")


def redact_secrets(text: str, secret_values: list[str]) -> str:
    out = text
    for sec in secret_values:
        if sec and len(sec) >= 4:
            out = out.replace(sec, "<redacted>")
    return out


def extract_code_block(text: str) -> str:
    """Unwrap a fenced markdown code block when a worker wraps code output in ```...```."""
    matches = CODE_FENCE_RE.findall(text)
    if not matches:
        return text.strip() + "\n"
    # Choose the largest fenced block if the worker included brief preamble prose.
    best = max(matches, key=len)
    return best.rstrip() + "\n"


def _ollama_installed_models(base_url: str = "http://127.0.0.1:11434/v1", timeout_sec: float = 2.0) -> list[str]:
    parsed = urllib.parse.urlsplit(base_url)
    tags_url = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, "/api/tags", "", ""))
    req = urllib.request.Request(tags_url, method="GET", headers={"Accept": "application/json"})
    try:
        with _http_opener().open(req, timeout=timeout_sec) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
    except (urllib.error.URLError, OSError, ValueError):
        return []
    models = data.get("models") if isinstance(data, dict) else None
    if not isinstance(models, list):
        return []
    return [str(m.get("name") or "").strip() for m in models if isinstance(m, dict) and m.get("name")]


@dataclass
class ResolvedVendor:
    spec: VendorSpec
    api_key: str
    account_id: str
    base_url: str
    model_override: str
    auth_source: str
    ready: bool
    installed_models: list[str]
    missing_reason: str = ""

    def select_model(self, role: str, explicit_model: str = "") -> str:
        if explicit_model.strip():
            return explicit_model.strip()
        if self.model_override:
            return self.model_override
        if self.spec.vendor_id == "ollama" and self.installed_models:
            want = (
                self.spec.coder_model
                if role == "coder"
                else self.spec.fast_model
                if role == "fast"
                else self.spec.default_model
            )
            if want in self.installed_models:
                return want
            # Prefer a smaller/faster coder model for fast role, largest for coder role.
            return self.installed_models[0]
        if role == "coder":
            return self.spec.coder_model
        if role == "fast":
            return self.spec.fast_model
        return self.spec.default_model


def _is_private_or_loopback_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip.is_unspecified or ip.is_multicast:
        return False
    return bool(ip.is_loopback or ip.is_private or ip.is_link_local)


def _host_is_private_or_loopback(host: str) -> bool:
    clean = host.strip().lower().strip("[]").split("%", 1)[0]
    if not clean:
        return False
    try:
        return _is_private_or_loopback_ip(ipaddress.ip_address(clean))
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(clean, None, type=socket.SOCK_STREAM)
    except OSError:
        return False
    addrs: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    for info in infos:
        raw_ip = str(info[4][0]).split("%", 1)[0]
        try:
            addrs.append(ipaddress.ip_address(raw_ip))
        except ValueError:
            return False
    return bool(addrs) and all(_is_private_or_loopback_ip(addr) for addr in addrs)


def _validate_node_url(base_url: str, *, allow_lan: bool = False) -> str:
    cleaned = base_url.strip().rstrip("/")
    parsed = urllib.parse.urlsplit(cleaned)
    if not parsed.hostname or parsed.username or parsed.password:
        raise ValueError(f"Contributed node URL must not embed credentials and must include a host: {base_url!r}")
    scheme = parsed.scheme.lower()
    host = parsed.hostname.lower()
    is_loopback = host in {"127.0.0.1", "localhost", "::1"}
    if scheme == "https":
        return cleaned
    if scheme == "http":
        if is_loopback:
            return cleaned
        if allow_lan:
            if _host_is_private_or_loopback(host):
                return cleaned
            raise ValueError(
                f"Refusing plaintext http:// to non-private host {host!r} even with --allow-lan; "
                "use https:// TLS or a loopback/private LAN address."
            )
    raise ValueError(
        f"Contributed compute node requires https:// TLS URL (use --allow-lan only for private LAN tests), got {base_url!r}"
    )


def _node_to_spec(node_id: str, cfg: dict[str, Any]) -> VendorSpec:
    model = str(cfg.get("model") or "").strip() or "default"
    coder = str(cfg.get("coder_model") or "").strip() or model
    fast = str(cfg.get("fast_model") or "").strip() or model
    label = str(cfg.get("label") or node_id).strip()
    quota = str(cfg.get("quota_note") or "Contributed OpenAI-compatible compute node").strip()
    return VendorSpec(
        vendor_id=node_id,
        display_name=f"Node: {label}",
        base_url=str(cfg.get("base_url") or "").strip().rstrip("/"),
        api_key_env="",
        default_model=model,
        fast_model=fast,
        coder_model=coder,
        hosting="cloud",
        local_only_safe=False,
        card_required=False,
        data_policy="community_public_only",
        free_quota=quota,
        signup_url="https://github.com/kupitzc/harmonizer-cockpit/blob/main/docs/CONTRIBUTE_COMPUTE.md",
        priority=int(cfg.get("priority") or DEFAULT_NODE_PRIORITY),
    )


def load_community_nodes(vault: Path) -> dict[str, dict[str, Any]]:
    store = _load_vault_store(vault)
    nodes = store.get("nodes")
    if not isinstance(nodes, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for raw_id, cfg in nodes.items():
        if isinstance(cfg, dict) and str(cfg.get("base_url") or "").strip():
            out[str(raw_id).strip().lower()] = cfg
    return out


def all_vendor_specs(vault: Path) -> list[VendorSpec]:
    specs = list(VENDOR_CATALOG.values())
    for nid, cfg in load_community_nodes(vault).items():
        if nid not in VENDOR_CATALOG:
            specs.append(_node_to_spec(nid, cfg))
    specs.sort(key=lambda s: (1 if s.data_policy == "community_public_only" else 0, s.priority, s.vendor_id))
    return specs


def resolve_vendor(vendor_id: str, vault: Path, *, probe_ollama: bool = True) -> ResolvedVendor:
    store = _load_vault_store(vault)
    nodes_map = store.get("nodes") if isinstance(store.get("nodes"), dict) else {}
    if vendor_id in nodes_map and isinstance(nodes_map[vendor_id], dict):
        cfg = nodes_map[vendor_id]
        allow_lan = bool(cfg.get("allow_lan", False))
        base_url = _validate_node_url(str(cfg.get("base_url") or ""), allow_lan=allow_lan)
        spec = _node_to_spec(vendor_id, cfg)
        key = str(cfg.get("api_key") or "").strip()
        return ResolvedVendor(
            spec=spec,
            api_key=key,
            account_id="",
            base_url=base_url,
            model_override=str(cfg.get("model") or "").strip(),
            auth_source=f"community node ({vault / VAULT_FILENAME})",
            ready=True,
            installed_models=[],
        )

    if vendor_id not in VENDOR_CATALOG:
        valid = sorted(set(VENDOR_CATALOG) | set(nodes_map))
        raise ValueError(f"Unknown vendor {vendor_id!r}; choose from {', '.join(valid)}")
    spec = VENDOR_CATALOG[vendor_id]
    vendors_map = store.get("vendors") if isinstance(store.get("vendors"), dict) else {}
    entry = vendors_map.get(vendor_id) if isinstance(vendors_map.get(vendor_id), dict) else {}
    env_map = store.get("env") if isinstance(store.get("env"), dict) else {}

    model_override = str(entry.get("model") or "").strip()
    custom_base = str(entry.get("base_url") or "").strip()

    if vendor_id == "ollama":
        base_url = custom_base or os.environ.get("OLLAMA_BASE_URL", "").strip() or spec.base_url
        parsed = urllib.parse.urlsplit(base_url)
        if (parsed.hostname or "").lower() not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError(f"Ollama base_url must stay on loopback, got {base_url!r}")
        installed = _ollama_installed_models(base_url) if probe_ollama else []
        ready = bool(installed)
        return ResolvedVendor(
            spec=spec,
            api_key="",
            account_id="",
            base_url=base_url.rstrip("/"),
            model_override=model_override,
            auth_source=f"local daemon ({len(installed)} models)" if ready else "local daemon offline",
            ready=ready,
            installed_models=installed,
            missing_reason="" if ready else "Ollama HTTP server unreachable or no local models pulled",
        )

    key = ""
    src = ""
    if spec.api_key_env and os.environ.get(spec.api_key_env, "").strip():
        key = os.environ[spec.api_key_env].strip()
        src = f"env:{spec.api_key_env}"
    elif str(entry.get("api_key") or "").strip():
        key = str(entry["api_key"]).strip()
        src = str(vault / VAULT_FILENAME)
    elif spec.api_key_env and str(env_map.get(spec.api_key_env) or "").strip():
        key = str(env_map[spec.api_key_env]).strip()
        src = str(vault / VAULT_FILENAME)

    account_id = ""
    if spec.needs_account_id:
        account_id = (
            os.environ.get(spec.account_id_env, "").strip()
            or str(entry.get("account_id") or "").strip()
            or str(env_map.get(spec.account_id_env) or "").strip()
        )

    base_url = custom_base or spec.base_url
    if spec.needs_account_id:
        if account_id:
            base_url = base_url.replace("{account_id}", urllib.parse.quote(account_id, safe=""))
        else:
            return ResolvedVendor(
                spec=spec,
                api_key=key,
                account_id="",
                base_url=base_url,
                model_override=model_override,
                auth_source=src,
                ready=False,
                installed_models=[],
                missing_reason=f"Missing {spec.account_id_env} (and/or {spec.api_key_env})",
            )

    parsed = urllib.parse.urlsplit(base_url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError(f"Cloud vendor {vendor_id!r} requires clean https:// base_url, got {base_url!r}")

    if not key:
        return ResolvedVendor(
            spec=spec,
            api_key="",
            account_id=account_id,
            base_url=base_url.rstrip("/"),
            model_override=model_override,
            auth_source="",
            ready=False,
            installed_models=[],
            missing_reason=f"Set {spec.api_key_env} or run `free_swarm.py add-key --vendor {vendor_id}`",
        )

    return ResolvedVendor(
        spec=spec,
        api_key=key,
        account_id=account_id,
        base_url=base_url.rstrip("/"),
        model_override=model_override,
        auth_source=src,
        ready=True,
        installed_models=[],
    )


def resolve_armed_pool(
    vault: Path,
    *,
    privacy: str,
    order: list[str] | None = None,
    prefer_local: bool = False,
    include_donor_nodes: bool = False,
) -> list[ResolvedVendor]:
    if privacy not in VALID_PRIVACY:
        raise ValueError(f"Invalid privacy mode {privacy!r}; choose from {', '.join(VALID_PRIVACY)}")
    if order:
        ids = [v.strip().lower() for v in order if v.strip()]
    else:
        ordered = all_vendor_specs(vault)
        if not include_donor_nodes:
            ordered = [s for s in ordered if s.data_policy != "community_public_only"]
        ids = [s.vendor_id for s in ordered]
        if prefer_local and "ollama" in ids:
            ids.remove("ollama")
            ids.insert(0, "ollama")
    pool: list[ResolvedVendor] = []
    for vid in ids:
        rv = resolve_vendor(vid, vault)
        if not rv.ready:
            continue
        if privacy == "local_only" and not rv.spec.local_only_safe:
            continue
        pool.append(rv)
    return pool


# ---------------------------------------------------------------------------
# OpenAI-compatible HTTP invocation & model listing
# ---------------------------------------------------------------------------


class VendorCallError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retryable: bool = False,
        rate_limited: bool = False,
        retry_after: float | None = None,
        disable_vendor: bool = False,
        ratelimit: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retryable = retryable
        self.rate_limited = rate_limited
        self.retry_after = retry_after
        self.disable_vendor = disable_vendor
        self.ratelimit = ratelimit or {}


def _parse_retry_after(headers: Any) -> float | None:
    if not headers:
        return None
    raw = headers.get("Retry-After") if hasattr(headers, "get") else None
    if not raw:
        return None
    try:
        return max(1.0, min(MAX_COOLDOWN_SEC, float(str(raw).strip())))
    except ValueError:
        return None


def extract_ratelimit_headers(headers: Any) -> dict[str, Any]:
    """Extract normalized vendor rate-limit headers safely (no secrets, bounded strings)."""
    if not headers or not hasattr(headers, "items"):
        return {}
    lower: dict[str, str] = {}
    for k, v in headers.items():
        if k is None or v is None:
            continue
        lk = str(k).strip().lower()
        if lk.startswith(("x-ratelimit-", "ratelimit-")) or lk == "retry-after":
            lower[lk] = str(v).strip()[:48]

    def _first_int(*keys: str) -> int | None:
        for key in keys:
            raw = lower.get(key)
            if raw is None:
                continue
            try:
                val = int(float(raw))
                if val >= 0:
                    return val
            except ValueError:
                continue
        return None

    def _first_str(*keys: str) -> str | None:
        for key in keys:
            raw = lower.get(key)
            if raw:
                return raw
        return None

    out: dict[str, Any] = {}
    lim_req = _first_int(
        "x-ratelimit-limit-requests-day",
        "x-ratelimit-limit-requests",
        "ratelimit-limit-requests",
        "x-ratelimit-limit",
        "ratelimit-limit",
    )
    rem_req = _first_int(
        "x-ratelimit-remaining-requests-day",
        "x-ratelimit-remaining-requests",
        "ratelimit-remaining-requests",
        "x-ratelimit-remaining",
        "ratelimit-remaining",
    )
    rst_req = _first_str(
        "x-ratelimit-reset-requests-day",
        "x-ratelimit-reset-requests",
        "ratelimit-reset-requests",
        "x-ratelimit-reset",
        "ratelimit-reset",
    )
    lim_tok = _first_int(
        "x-ratelimit-limit-tokens-day",
        "x-ratelimit-limit-tokens",
        "x-ratelimit-limit-tokens-minute",
        "ratelimit-limit-tokens",
    )
    rem_tok = _first_int(
        "x-ratelimit-remaining-tokens-day",
        "x-ratelimit-remaining-tokens",
        "x-ratelimit-remaining-tokens-minute",
        "ratelimit-remaining-tokens",
    )
    rst_tok = _first_str(
        "x-ratelimit-reset-tokens-day",
        "x-ratelimit-reset-tokens",
        "x-ratelimit-reset-tokens-minute",
        "ratelimit-reset-tokens",
    )
    if lim_req is not None:
        out["limit_requests"] = lim_req
    if rem_req is not None:
        out["remaining_requests"] = rem_req
    if rst_req:
        out["reset_requests"] = rst_req
    if lim_tok is not None:
        out["limit_tokens"] = lim_tok
    if rem_tok is not None:
        out["remaining_tokens"] = rem_tok
    if rst_tok:
        out["reset_tokens"] = rst_tok
    if "retry-after" in lower:
        out["retry_after"] = lower["retry-after"]
    return out


def list_vendor_models(rv: ResolvedVendor, timeout_sec: int = 15) -> list[str]:
    if rv.spec.vendor_id == "ollama":
        return _ollama_installed_models(rv.base_url, timeout_sec=float(timeout_sec))
    if not rv.ready:
        raise RuntimeError(rv.missing_reason or f"Vendor {rv.spec.vendor_id} is not configured.")
    url = f"{rv.base_url}/models"
    headers = {"Accept": "application/json", "User-Agent": "harmonizer-free-swarm/1.0"}
    if rv.api_key:
        headers["Authorization"] = f"Bearer {rv.api_key}"
    for hk, hv in rv.spec.extra_headers:
        headers[hk] = hv
    req = urllib.request.Request(url, method="GET", headers=headers)
    try:
        with _http_opener().open(req, timeout=timeout_sec) as resp:
            parsed = json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        err = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
        raise RuntimeError(
            f"{rv.spec.vendor_id} /models HTTP {exc.code}: {redact_secrets(err[:300], [rv.api_key])}"
        ) from None
    except OSError as exc:
        raise RuntimeError(f"{rv.spec.vendor_id} /models error: {redact_secrets(str(exc), [rv.api_key])}") from None
    items = parsed.get("data") if isinstance(parsed, dict) else parsed
    if not isinstance(items, list):
        return []
    out: list[str] = []
    for item in items:
        if isinstance(item, dict) and item.get("id"):
            out.append(str(item["id"]))
        elif isinstance(item, str):
            out.append(item)
    return sorted(set(out))


def call_vendor_chat(
    rv: ResolvedVendor,
    *,
    prompt: str,
    system: str = "",
    model: str = "",
    role: str = "default",
    temperature: float = 0.2,
    max_tokens: int | None = None,
    timeout_sec: int = 90,
) -> dict[str, Any]:
    chosen_model = rv.select_model(role, explicit_model=model)
    endpoint = f"{rv.base_url}/chat/completions"
    messages: list[dict[str, str]] = []
    if system.strip():
        messages.append({"role": "system", "content": system.strip()})
    messages.append({"role": "user", "content": prompt})
    body: dict[str, Any] = {"model": chosen_model, "messages": messages, "temperature": temperature}
    if max_tokens is not None and max_tokens > 0:
        body["max_tokens"] = int(max_tokens)

    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "harmonizer-free-swarm/1.0",
    }
    if rv.api_key:
        headers["Authorization"] = f"Bearer {rv.api_key}"
    for hk, hv in rv.spec.extra_headers:
        headers[hk] = hv

    req = urllib.request.Request(
        endpoint,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        method="POST",
        headers=headers,
    )
    t0 = time.monotonic()
    ratelimit: dict[str, Any] = {}
    try:
        with _http_opener().open(req, timeout=timeout_sec) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            status_code = getattr(resp, "status", 200)
            ratelimit = extract_ratelimit_headers(getattr(resp, "headers", None))
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
        safe = redact_secrets(err_body[:500], [rv.api_key])
        code = exc.code
        retry_after = _parse_retry_after(exc.headers)
        err_rl = extract_ratelimit_headers(exc.headers)
        if code == 429:
            raise VendorCallError(
                f"{rv.spec.vendor_id} rate-limited (HTTP 429): {safe}",
                status_code=code,
                retryable=True,
                rate_limited=True,
                retry_after=retry_after or DEFAULT_COOLDOWN_SEC,
                ratelimit=err_rl,
            ) from None
        if code in (401, 402, 403, 404, 410):
            raise VendorCallError(
                f"{rv.spec.vendor_id} rejected request (HTTP {code}): {safe}",
                status_code=code,
                retryable=True,
                disable_vendor=True,
                ratelimit=err_rl,
            ) from None
        raise VendorCallError(
            f"{rv.spec.vendor_id} HTTP {code}: {safe}",
            status_code=code,
            retryable=(code >= 500 or code == 408),
            ratelimit=err_rl,
        ) from None
    except (TimeoutError, OSError) as exc:
        safe = redact_secrets(str(exc), [rv.api_key])
        raise VendorCallError(
            f"{rv.spec.vendor_id} transport/timeout error: {safe}",
            retryable=True,
        ) from None

    elapsed_ms = int((time.monotonic() - t0) * 1000)
    parsed = json.loads(raw)
    choices = parsed.get("choices") if isinstance(parsed, dict) else None
    if not isinstance(choices, list) or not choices:
        raise VendorCallError(
            f"{rv.spec.vendor_id} returned malformed payload (missing choices)",
            status_code=status_code,
            retryable=True,
            ratelimit=ratelimit,
        )
    msg = choices[0].get("message") if isinstance(choices[0], dict) else {}
    content = ""
    if isinstance(msg, dict):
        content = str(
            msg.get("content") or msg.get("reasoning_content") or msg.get("reasoning") or ""
        ).strip()
    if not content:
        raise VendorCallError(
            f"{rv.spec.vendor_id} returned empty response content",
            status_code=status_code,
            retryable=True,
            ratelimit=ratelimit,
        )
    usage = parsed.get("usage") if isinstance(parsed.get("usage"), dict) else {}
    return {
        "vendor": rv.spec.vendor_id,
        "model": str(parsed.get("model") or chosen_model),
        "text": content,
        "http_status": status_code,
        "elapsed_ms": elapsed_ms,
        "usage": {
            "prompt_tokens": usage.get("prompt_tokens"),
            "completion_tokens": usage.get("completion_tokens"),
            "total_tokens": usage.get("total_tokens"),
        },
        "ratelimit": ratelimit,
    }


def _append_usage_log(state_dir: Path, entry: dict[str, Any]) -> Path:
    state_dir.mkdir(parents=True, exist_ok=True)
    log_path = state_dir / "usage.jsonl"
    if log_path.is_symlink():
        raise ValueError(f"Refusing symlink usage log: {log_path}")
    record = {"schema": SCHEMA_USAGE, "utc": hzm_paths.utc_now_str(), **entry}
    with log_path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(record, sort_keys=True, ensure_ascii=False) + "\n")
    return log_path


class PoolScheduler:
    """Thread-safe round-robin scheduler with per-vendor 429 cooldown & disable failover."""

    def __init__(self, pool: list[ResolvedVendor]) -> None:
        self._pool = list(pool)
        self._lock = threading.Lock()
        self._cursor = 0
        self._cooldown_until: dict[str, float] = {}
        self._disabled: set[str] = set()

    def pick_next(self, exclude: set[str] | None = None) -> ResolvedVendor | None:
        now = time.monotonic()
        excluded = exclude or set()
        with self._lock:
            n = len(self._pool)
            if n == 0:
                return None
            # Pass 1: find an active, non-cooling vendor not in excluded
            for offset in range(n):
                idx = (self._cursor + offset) % n
                rv = self._pool[idx]
                vid = rv.spec.vendor_id
                if vid in self._disabled or vid in excluded:
                    continue
                if self._cooldown_until.get(vid, 0.0) > now:
                    continue
                self._cursor = (idx + 1) % n
                return rv
            return None

    def mark_cooldown(self, vendor_id: str, seconds: float) -> None:
        with self._lock:
            self._cooldown_until[vendor_id] = time.monotonic() + min(MAX_COOLDOWN_SEC, max(1.0, seconds))

    def mark_disabled(self, vendor_id: str) -> None:
        with self._lock:
            self._disabled.add(vendor_id)


def _load_input_context(files: list[str], base_dir: Path) -> str:
    if not files:
        return ""
    blocks: list[str] = []
    for raw in files:
        path = Path(raw)
        if not path.is_absolute():
            path = (base_dir / path).resolve()
        else:
            path = path.resolve()
        if not path.is_file():
            raise FileNotFoundError(f"Input context file not found: {path}")
        content = path.read_text(encoding="utf-8-sig")
        blocks.append(f"--- FILE: {path.name} ---\n{content.rstrip()}\n--- END FILE ---")
    return "\n\n".join(blocks)


def _safe_output_path(out_dir: Path, rel_name: str) -> Path:
    if not rel_name.strip():
        raise ValueError("Empty output_file")
    cand = (out_dir / rel_name).resolve()
    root_out = out_dir.resolve()
    if cand == root_out or not cand.is_relative_to(root_out):
        raise ValueError(f"Refusing path-traversal output_file outside --out-dir: {rel_name!r}")
    return cand


def _run_verify_cmd(cmd_template: list[str], output_file: Path | None, cwd: Path, timeout_sec: int = 120) -> tuple[bool, str]:
    if not cmd_template:
        return True, ""
    lean_verify_path = str(Path(__file__).resolve().with_name("lean_verify.py"))
    argv: list[str] = []
    for arg in cmd_template:
        rendered = arg.replace("{python}", sys.executable).replace("{lean_verify}", lean_verify_path)
        if output_file is not None:
            rendered = rendered.replace("{output_file}", str(output_file))
        argv.append(rendered)
    proc = subprocess.run(
        argv,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout_sec,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if proc.returncode == 0:
        return True, (proc.stdout or "").strip()[:400]
    err = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip()
    return False, f"exit {proc.returncode}: {err[:800]}"


def execute_task_with_failover(
    scheduler: PoolScheduler,
    *,
    task_id: str,
    prompt: str,
    system: str,
    role: str,
    explicit_model: str,
    temperature: float,
    max_tokens: int | None,
    timeout_sec: int,
    out_path: Path | None,
    extract_code: bool,
    verify_cmd: list[str],
    verify_cwd: Path,
    max_verify_retries: int,
    state_dir: Path,
    log_lock: threading.Lock,
) -> dict[str, Any]:
    attempts: list[dict[str, Any]] = []
    current_prompt = prompt
    tried_for_verify: set[str] = set()

    for verify_round in range(max_verify_retries + 1):
        tried_this_round: set[str] = set()
        result: dict[str, Any] | None = None
        last_error = "No healthy armed free-compute vendors remaining."

        while True:
            exclude = tried_this_round | (tried_for_verify if verify_round > 0 else set())
            rv = scheduler.pick_next(exclude=exclude)
            if rv is None and verify_round > 0:
                # Allow reusing a previously tried vendor if no fresh alternate exists.
                rv = scheduler.pick_next(exclude=tried_this_round)
            if rv is None:
                break
            vid = rv.spec.vendor_id
            tried_this_round.add(vid)
            try:
                result = call_vendor_chat(
                    rv,
                    prompt=current_prompt,
                    system=system,
                    model=explicit_model,
                    role=role,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    timeout_sec=timeout_sec,
                )
                with log_lock:
                    ok_rec: dict[str, Any] = {
                        "task_id": task_id,
                        "vendor": vid,
                        "model": result["model"],
                        "outcome": "ok",
                        "elapsed_ms": result["elapsed_ms"],
                        "usage": result["usage"],
                        "verify_round": verify_round,
                    }
                    if result.get("ratelimit"):
                        ok_rec["ratelimit"] = result["ratelimit"]
                    _append_usage_log(state_dir, ok_rec)
                break
            except VendorCallError as exc:
                last_error = str(exc)
                attempts.append({"vendor": vid, "verify_round": verify_round, "error": last_error})
                with log_lock:
                    err_rec: dict[str, Any] = {
                        "task_id": task_id,
                        "vendor": vid,
                        "outcome": "rate_limited" if exc.rate_limited else "error",
                        "http_status": exc.status_code,
                        "error": last_error[:300],
                    }
                    if exc.ratelimit:
                        err_rec["ratelimit"] = exc.ratelimit
                    _append_usage_log(state_dir, err_rec)
                if exc.disable_vendor:
                    scheduler.mark_disabled(vid)
                elif exc.rate_limited:
                    scheduler.mark_cooldown(vid, exc.retry_after or DEFAULT_COOLDOWN_SEC)
                if not exc.retryable:
                    break

        if result is None:
            return {
                "task_id": task_id,
                "status": "failed",
                "error": last_error,
                "attempts": attempts,
            }

        output_text = extract_code_block(result["text"]) if extract_code else result["text"]
        if out_path is not None:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(output_text, encoding="utf-8", newline="\n")

        if not verify_cmd:
            return {
                "task_id": task_id,
                "status": "completed",
                "vendor": result["vendor"],
                "model": result["model"],
                "elapsed_ms": result["elapsed_ms"],
                "usage": result["usage"],
                "output_file": str(out_path) if out_path else None,
                "text": result["text"] if out_path is None else None,
                "attempts": attempts,
            }

        ok, detail = _run_verify_cmd(verify_cmd, out_path, verify_cwd)
        if ok:
            return {
                "task_id": task_id,
                "status": "completed",
                "vendor": result["vendor"],
                "model": result["model"],
                "elapsed_ms": result["elapsed_ms"],
                "usage": result["usage"],
                "output_file": str(out_path) if out_path else None,
                "verified": True,
                "verify_output": detail,
                "verify_rounds": verify_round + 1,
                "attempts": attempts,
            }

        tried_for_verify.add(result["vendor"])
        attempts.append(
            {
                "vendor": result["vendor"],
                "verify_round": verify_round,
                "error": f"verify_cmd failed: {detail}",
            }
        )
        current_prompt = (
            f"{prompt}\n\n"
            f"The previous draft failed verification (`{' '.join(verify_cmd)}`) with:\n"
            f"{detail}\n\n"
            "Fix the error and return the complete corrected output."
        )

    return {
        "task_id": task_id,
        "status": "failed",
        "error": f"Failed verification after {max_verify_retries + 1} attempt(s).",
        "output_file": str(out_path) if out_path else None,
        "attempts": attempts,
    }


# ---------------------------------------------------------------------------
# Subcommand handlers
# ---------------------------------------------------------------------------


def cmd_catalog(args: argparse.Namespace) -> int:
    rows = [asdict(spec) for spec in sorted(VENDOR_CATALOG.values(), key=lambda s: s.priority)]
    if args.json:
        print(json.dumps({"vendors": rows, "retired_notes": ["GitHub Models retired 2026-07-30"]}, indent=2))
        return 0
    print("Free-Compute Execution Swarm Vendor Catalog (sorted by dispatch priority):")
    for spec in sorted(VENDOR_CATALOG.values(), key=lambda s: s.priority):
        card = "card" if spec.card_required else "no-card"
        priv = "local-private" if spec.local_only_safe else spec.data_policy
        print(f"  {spec.vendor_id:<12} [{card:<7} | {priv:<19}]  {spec.display_name}")
        print(f"               model={spec.default_model}  coder={spec.coder_model}")
        print(f"               quota: {spec.free_quota}")
        print(f"               key: {spec.api_key_env or '(none)'}  signup: {spec.signup_url}")
    print("\nNote: GitHub Models (models.github.ai) was retired on 2026-07-30 and is excluded.")
    return 0


def cmd_probe(args: argparse.Namespace) -> int:
    root = hzm_paths.discover_root(args.root)
    vault = resolve_vault_dir(root, args.vault)
    rows: list[dict[str, Any]] = []
    for spec in all_vendor_specs(vault):
        rv = resolve_vendor(spec.vendor_id, vault, probe_ollama=True)
        row: dict[str, Any] = {
            "vendor": spec.vendor_id,
            "display_name": spec.display_name,
            "status": "ready" if rv.ready else "unconfigured",
            "hosting": spec.hosting,
            "local_only_safe": spec.local_only_safe,
            "card_required": spec.card_required,
            "data_policy": spec.data_policy,
            "default_model": rv.select_model("default"),
            "coder_model": rv.select_model("coder"),
            "auth_source": rv.auth_source,
            "setup_hint": rv.missing_reason,
        }
        if rv.installed_models:
            row["installed_models"] = rv.installed_models
        if args.live and rv.ready:
            try:
                models = list_vendor_models(rv, timeout_sec=15)
                row["live_check"] = {"ok": True, "model_count": len(models)}
            except RuntimeError as exc:
                row["live_check"] = {"ok": False, "detail": str(exc)}
        rows.append(row)
    armed = [r["vendor"] for r in rows if r["status"] == "ready"]
    report = {"vault_dir": str(vault), "armed_count": len(armed), "armed_vendors": armed, "vendors": rows}
    if args.json:
        print(json.dumps(report, indent=2))
        return 0
    print(f"Free-Compute Swarm Probe (vault={vault}) — {len(armed)}/{len(rows)} armed: {', '.join(armed) or 'none'}")
    for r in rows:
        live = ""
        if "live_check" in r:
            lc = r["live_check"]
            live = f"  live={'OK(' + str(lc['model_count']) + ' models)' if lc['ok'] else 'FAIL(' + lc['detail'][:60] + ')'}"
        src = f" [{r['auth_source']}]" if r["auth_source"] else ""
        print(f"  {r['vendor']:<12} {r['status']:<12} ({r['hosting']:<5}) model={r['default_model']}{src}{live}")
    return 0


def cmd_add_key(args: argparse.Namespace) -> int:
    root = hzm_paths.discover_root(args.root)
    vault = resolve_vault_dir(root, args.vault)
    vid = args.vendor.strip().lower()
    if vid not in VENDOR_CATALOG or vid == "ollama":
        valid = [k for k in VENDOR_CATALOG if k != "ollama"]
        raise ValueError(f"Unsupported cloud vendor {vid!r}; choose from {', '.join(valid)}")
    spec = VENDOR_CATALOG[vid]

    if args.from_env:
        key = os.environ.get(spec.api_key_env, "").strip()
        if not key:
            raise ValueError(f"Environment variable {spec.api_key_env} is empty.")
        account_id = os.environ.get(spec.account_id_env, "").strip() if spec.needs_account_id else ""
    else:
        key = getpass.getpass(f"Enter {spec.display_name} API key ({spec.api_key_env}, hidden): ").strip()
        account_id = (args.account_id or "").strip()
        if spec.needs_account_id and not account_id:
            account_id = input(f"Enter {spec.display_name} Account ID ({spec.account_id_env}): ").strip()

    if not key:
        raise ValueError("API key cannot be empty.")
    if spec.needs_account_id and not account_id:
        raise ValueError(f"{spec.display_name} requires --account-id / {spec.account_id_env}.")

    store = _load_vault_store(vault)
    vendors = store.setdefault("vendors", {})
    env_map = store.setdefault("env", {})
    entry: dict[str, Any] = {
        "api_key": key,
        "updated_utc": hzm_paths.utc_now_str(),
    }
    if account_id:
        entry["account_id"] = account_id
        env_map[spec.account_id_env] = account_id
    if args.model:
        entry["model"] = args.model.strip()
    vendors[vid] = entry
    env_map[spec.api_key_env] = key

    dest = _save_vault_store(vault, store)
    out = {
        "vendor": vid,
        "saved": str(dest),
        "api_key_env": spec.api_key_env,
        "model": args.model.strip() or spec.default_model,
        "shared_across_seats": True,
    }
    if args.json:
        print(json.dumps(out, indent=2))
    else:
        print(f"Saved locked key for {vid} -> {dest} (now armed for free_swarm.py and cross_invoke.py).")
    return 0


def cmd_models(args: argparse.Namespace) -> int:
    root = hzm_paths.discover_root(args.root)
    vault = resolve_vault_dir(root, args.vault)
    rv = resolve_vendor(args.vendor.strip().lower(), vault)
    models = list_vendor_models(rv)
    if args.filter:
        needle = args.filter.lower()
        models = [m for m in models if needle in m.lower()]
    if args.json:
        print(json.dumps({"vendor": rv.spec.vendor_id, "count": len(models), "models": models}, indent=2))
    else:
        print(f"{rv.spec.vendor_id}: {len(models)} model(s)")
        for m in models:
            print(f"  - {m}")
    return 0


def _fetch_goldwave_recall(
    query: str,
    *,
    top_k: int = 4,
    vault_only: bool = True,
    base_url: str | None = None,
    timeout_sec: float = 3.0,
) -> tuple[str, dict[str, Any]]:
    """Query the local Goldwave Memory Daemon for compact, privacy-gated context."""
    resolved_url = (base_url or os.environ.get("HZM_GOLDWAVE_URL") or "http://127.0.0.1:8788").rstrip("/")
    qs = urllib.parse.urlencode(
        {
            "q": query.strip(),
            "top": max(1, min(12, int(top_k))),
            "vault_only": "1" if vault_only else "0",
        }
    )
    url = f"{resolved_url}/api/recall?{qs}"
    try:
        with urllib.request.urlopen(url, timeout=timeout_sec) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        raise RuntimeError(
            f"Goldwave Memory Daemon unreachable at {resolved_url} ({exc}). "
            "Start it with `hzm-up` or `python -B tools/gw_recall.py --start` "
            "(override URL via HZM_GOLDWAVE_URL)."
        ) from exc

    if not isinstance(data, dict):
        raise TypeError("Goldwave Memory Daemon returned a non-object recall payload.")
    results = data.get("results")
    if results is None:
        results = []
    if not isinstance(results, list):
        raise TypeError("Goldwave Memory Daemon returned a malformed results list.")

    parts: list[str] = []
    for item in results:
        if not isinstance(item, dict):
            continue
        if vault_only:
            # Fail closed for external/cloud prompts: require explicit approved public inventory + content hash!
            sha = item.get("content_sha256")
            if (
                item.get("sensitivity") != "vault_ok"
                or item.get("content_verified") is not True
                or item.get("approval_source") != "approved_public_inventory"
                or not isinstance(sha, str)
                or len(sha) != 64
            ):
                continue
        rel = str(item.get("rel_path") or "unknown")
        s_ln = item.get("start_line", 1)
        e_ln = item.get("end_line", s_ln)
        snip = str(item.get("snippet") or "").strip()
        if snip:
            parts.append(f"### RECALLED {rel}:{s_ln}-{e_ln}\n{snip}")
    stats = data.get("stats") if isinstance(data.get("stats"), dict) else {}
    return ("\n\n".join(parts), stats)


def cmd_run(args: argparse.Namespace) -> int:
    root = hzm_paths.discover_root(args.root)
    vault = resolve_vault_dir(root, args.vault)
    state_dir = resolve_state_dir(args.state_dir)

    prompt = args.prompt or ""
    if args.prompt_file:
        prompt = Path(args.prompt_file).read_text(encoding="utf-8-sig").strip()
    if not prompt.strip():
        raise ValueError("Provide --prompt or --prompt-file.")

    ctx_blocks: list[str] = []
    recall_stats: dict[str, Any] | None = None
    recall_q = str(getattr(args, "recall", "") or "").strip()
    if recall_q:
        # Fail-closed privacy boundary: public_safe / cloud tasks ONLY ever pull vault_ok chunks!
        recall_text, recall_stats = _fetch_goldwave_recall(
            recall_q,
            top_k=int(getattr(args, "recall_top", 4) or 4),
            vault_only=(args.privacy != "local_only"),
        )
        if recall_text:
            ctx_blocks.append(recall_text)

    ctx = _load_input_context(args.input_file or [], Path.cwd())
    if ctx:
        ctx_blocks.append(ctx)
    full_prompt = ("\n\n".join(ctx_blocks) + "\n\n" + prompt) if ctx_blocks else prompt

    order = None if args.vendor == "auto" else [args.vendor]
    pool = resolve_armed_pool(
        vault,
        privacy=args.privacy,
        order=order,
        prefer_local=args.prefer_local,
        include_donor_nodes=bool(getattr(args, "include_donor_nodes", False)),
    )
    if not pool:
        raise RuntimeError(
            f"No armed free-compute vendors available for privacy={args.privacy!r} vendor={args.vendor!r}. "
            "Run `free_swarm.py probe`."
        )

    if any(rv.spec.hosting == "cloud" for rv in pool):
        check_cloud_safe_text([args.system or "", full_prompt], vault=vault if vault.is_dir() else None)

    out_path = Path(args.output_file).expanduser().resolve() if args.output_file else None
    if args.dry_run:
        preview = {
            "dry_run": True,
            "privacy": args.privacy,
            "role": args.role,
            "pool": [{"vendor": rv.spec.vendor_id, "model": rv.select_model(args.role, args.model)} for rv in pool],
            "prompt_chars": len(full_prompt),
            "recall_stats": recall_stats,
            "output_file": str(out_path) if out_path else None,
        }
        print(json.dumps(preview, indent=2) if args.json else f"[DRY RUN] pool={[p['vendor'] for p in preview['pool']]}")
        return 0

    scheduler = PoolScheduler(pool)
    res = execute_task_with_failover(
        scheduler,
        task_id="single-run",
        prompt=full_prompt,
        system=args.system or "",
        role=args.role,
        explicit_model=args.model or "",
        temperature=args.temperature,
        max_tokens=args.max_tokens,
        timeout_sec=args.timeout,
        out_path=out_path,
        extract_code=bool(args.extract_code),
        verify_cmd=[],
        verify_cwd=Path.cwd(),
        max_verify_retries=0,
        state_dir=state_dir,
        log_lock=threading.Lock(),
    )
    if res["status"] != "completed":
        raise RuntimeError(res.get("error") or "Execution failed.")
    if args.json:
        print(json.dumps(res, indent=2, ensure_ascii=False))
    else:
        if out_path:
            print(f"[{res['vendor']} / {res['model']} | {res['elapsed_ms']}ms] wrote -> {out_path}")
        else:
            print(res["text"])
    return 0


def cmd_fanout(args: argparse.Namespace) -> int:
    root = hzm_paths.discover_root(args.root)
    vault = resolve_vault_dir(root, args.vault)
    state_dir = resolve_state_dir(args.state_dir)

    spec_path = Path(args.spec).expanduser().resolve()
    spec_data = json.loads(spec_path.read_text(encoding="utf-8-sig"))
    if not isinstance(spec_data, dict) or not isinstance(spec_data.get("tasks"), list):
        raise TypeError("Fanout spec JSON must be an object containing a 'tasks' list.")

    privacy = (args.privacy or spec_data.get("privacy") or "public_safe").strip().lower()
    default_system = str(spec_data.get("system") or "")
    default_role = str(spec_data.get("role") or "coder")
    order = [v.strip() for v in args.order.split(",") if v.strip()] if args.order else None

    pool = resolve_armed_pool(
        vault,
        privacy=privacy,
        order=order,
        prefer_local=args.prefer_local,
        include_donor_nodes=bool(getattr(args, "include_donor_nodes", False)),
    )
    if not pool:
        raise RuntimeError(f"No armed free-compute vendors available for privacy={privacy!r}.")

    out_dir = Path(args.out_dir).expanduser().resolve() if args.out_dir else (spec_path.parent / "swarm_out").resolve()
    has_cloud = any(rv.spec.hosting == "cloud" for rv in pool)

    prepared: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for idx, raw_task in enumerate(spec_data["tasks"], start=1):
        if not isinstance(raw_task, dict):
            raise TypeError(f"Task #{idx} must be a JSON object.")
        tid = str(raw_task.get("id") or f"task-{idx:02d}").strip()
        if tid in seen_ids:
            raise ValueError(f"Duplicate task id in spec: {tid!r}")
        seen_ids.add(tid)
        prompt = str(raw_task.get("prompt") or "").strip()
        if not prompt:
            raise ValueError(f"Task {tid!r} requires a non-empty prompt.")
        system = str(raw_task.get("system") if raw_task.get("system") is not None else default_system)
        role = str(raw_task.get("role") or default_role).strip().lower()
        if role not in VALID_ROLES:
            raise ValueError(f"Task {tid!r} invalid role {role!r}; choose from {', '.join(VALID_ROLES)}")
        in_files = [str(x) for x in (raw_task.get("input_files") or [])]
        ctx = _load_input_context(in_files, spec_path.parent)
        full_prompt = f"{ctx}\n\n{prompt}" if ctx else prompt
        if has_cloud:
            check_cloud_safe_text([system, full_prompt], vault=vault if vault.is_dir() else None)
        out_rel = str(raw_task.get("output_file") or "").strip()
        out_path = _safe_output_path(out_dir, out_rel) if out_rel else None
        verify_cmd = [str(x) for x in (raw_task.get("verify_cmd") or [])]
        prepared.append(
            {
                "task_id": tid,
                "prompt": full_prompt,
                "system": system,
                "role": role,
                "model": str(raw_task.get("model") or ""),
                "temperature": float(raw_task.get("temperature", args.temperature)),
                "max_tokens": raw_task.get("max_tokens", args.max_tokens),
                "out_path": out_path,
                "extract_code": bool(raw_task.get("extract_code", out_path is not None)),
                "verify_cmd": verify_cmd,
            }
        )

    if args.dry_run:
        preview = {
            "dry_run": True,
            "privacy": privacy,
            "out_dir": str(out_dir),
            "workers": args.workers,
            "pool": [rv.spec.vendor_id for rv in pool],
            "task_count": len(prepared),
            "tasks": [{"id": t["task_id"], "role": t["role"], "output_file": str(t["out_path"] or "")} for t in prepared],
        }
        print(json.dumps(preview, indent=2))
        return 0

    out_dir.mkdir(parents=True, exist_ok=True)
    scheduler = PoolScheduler(pool)
    log_lock = threading.Lock()
    workers = max(1, min(16, int(args.workers)))
    t_start = time.monotonic()
    results_by_id: dict[str, dict[str, Any]] = {}

    with ThreadPoolExecutor(max_workers=workers) as ex:
        fut_map = {
            ex.submit(
                execute_task_with_failover,
                scheduler,
                task_id=t["task_id"],
                prompt=t["prompt"],
                system=t["system"],
                role=t["role"],
                explicit_model=t["model"],
                temperature=t["temperature"],
                max_tokens=t["max_tokens"],
                timeout_sec=args.timeout,
                out_path=t["out_path"],
                extract_code=t["extract_code"],
                verify_cmd=t["verify_cmd"],
                verify_cwd=out_dir,
                max_verify_retries=args.max_retries,
                state_dir=state_dir,
                log_lock=log_lock,
            ): t["task_id"]
            for t in prepared
        }
        for fut in as_completed(fut_map):
            res = fut.result()
            results_by_id[res["task_id"]] = res

    ordered_results = [results_by_id[t["task_id"]] for t in prepared]
    completed = sum(1 for r in ordered_results if r["status"] == "completed")
    failed = len(ordered_results) - completed
    report = {
        "schema": SCHEMA_REPORT,
        "utc": hzm_paths.utc_now_str(),
        "privacy": privacy,
        "pool": [rv.spec.vendor_id for rv in pool],
        "workers": workers,
        "elapsed_ms": int((time.monotonic() - t_start) * 1000),
        "completed": completed,
        "failed": failed,
        "results": ordered_results,
    }
    report_path = out_dir / "swarm_report.json"
    hzm_paths.atomic_write_json(report_path, report)

    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(
            f"Free Swarm Fanout finished: {completed}/{len(ordered_results)} completed, "
            f"{failed} failed in {report['elapsed_ms']}ms -> {report_path}"
        )
        for r in ordered_results:
            who = f"{r.get('vendor', '-')}/{r.get('model', '-')}"
            print(f"  [{r['status']:<9}] {r['task_id']:<20} ({who}) {r.get('output_file') or r.get('error', '')}")
    return 0 if failed == 0 else 1


def cmd_add_node(args: argparse.Namespace) -> int:
    root = hzm_paths.discover_root(args.root)
    vault = resolve_vault_dir(root, args.vault)
    nid = hzm_paths.clean_slug(args.id, "node")
    if nid in VENDOR_CATALOG:
        raise ValueError(f"Node ID {nid!r} collides with built-in vendor catalog; pick a distinct node id (e.g. donor-{nid}).")
    base_url = _validate_node_url(args.url, allow_lan=bool(args.allow_lan))
    model = args.model.strip()
    if not model:
        raise ValueError("--model is required (e.g. qwen2.5-coder:32b or meta-llama/Llama-3.3-70B-Instruct).")
    api_key = ""
    if args.no_key:
        api_key = ""
    elif args.api_key_stdin:
        api_key = sys.stdin.read().strip()
    elif args.from_env:
        env_name = args.from_env.strip()
        api_key = os.environ.get(env_name, "").strip()
        if not api_key:
            raise ValueError(f"Environment variable {env_name!r} is empty or unset.")
    else:
        api_key = getpass.getpass(f"Bearer token / API key for node {nid!r} (leave blank if unauthenticated): ").strip()

    store = _load_vault_store(vault)
    nodes = store.setdefault("nodes", {})
    if not isinstance(nodes, dict):
        nodes = {}
        store["nodes"] = nodes
    nodes[nid] = {
        "base_url": base_url,
        "model": model,
        "coder_model": (args.coder_model or model).strip(),
        "fast_model": (args.fast_model or model).strip(),
        "label": (args.label or nid).strip(),
        "quota_note": (args.quota_note or "Contributed cloud/GPU compute node (public tasks only)").strip(),
        "priority": int(args.priority),
        "allow_lan": bool(args.allow_lan),
        "added_utc": hzm_paths.utc_now_str(),
        **({"api_key": api_key} if api_key else {}),
    }
    saved = _save_vault_store(vault, store)
    out = {
        "status": "SAVED",
        "node_id": nid,
        "base_url": base_url,
        "model": model,
        "label": nodes[nid]["label"],
        "has_key": bool(api_key),
        "local_only_safe": False,
        "vault_file": str(saved),
    }
    if args.json:
        print(json.dumps(out, indent=2))
    else:
        print(f"Saved contributed compute node {nid!r} -> {base_url} (model={model}, public tasks only) in {saved}")
    return 0


def cmd_remove_node(args: argparse.Namespace) -> int:
    root = hzm_paths.discover_root(args.root)
    vault = resolve_vault_dir(root, args.vault)
    nid = hzm_paths.clean_slug(args.id, "node")
    store = _load_vault_store(vault)
    nodes = store.get("nodes")
    if not isinstance(nodes, dict) or nid not in nodes:
        raise ValueError(f"No contributed node named {nid!r} in vault.")
    del nodes[nid]
    _save_vault_store(vault, store)
    if args.json:
        print(json.dumps({"status": "REMOVED", "node_id": nid}, indent=2))
    else:
        print(f"Removed contributed compute node {nid!r}.")
    return 0


def cmd_nodes(args: argparse.Namespace) -> int:
    root = hzm_paths.discover_root(args.root)
    vault = resolve_vault_dir(root, args.vault)
    nodes = load_community_nodes(vault)
    rows = [
        {
            "id": nid,
            "label": str(cfg.get("label") or nid),
            "base_url": str(cfg.get("base_url") or ""),
            "model": str(cfg.get("model") or ""),
            "priority": int(cfg.get("priority") or DEFAULT_NODE_PRIORITY),
            "has_key": bool(str(cfg.get("api_key") or "").strip()),
            "local_only_safe": False,
            "added_utc": str(cfg.get("added_utc") or ""),
        }
        for nid, cfg in sorted(nodes.items())
    ]
    if args.json:
        print(json.dumps({"vault_dir": str(vault), "count": len(rows), "nodes": rows}, indent=2))
        return 0
    print(f"Contributed Compute Nodes ({len(rows)} registered in {vault}):")
    if not rows:
        print("  (none yet — add one with `free_swarm.py add-node --id donor-gpu --url https://.../v1 --model <model>`)")
    for r in rows:
        key_tag = "key=set" if r["has_key"] else "key=none"
        print(f"  {r['id']:<16} [{key_tag}]  {r['label']} -> {r['base_url']} (model={r['model']})")
    return 0


def cmd_usage(args: argparse.Namespace) -> int:
    state_dir = resolve_state_dir(args.state_dir)
    log_path = state_dir / "usage.jsonl"
    cutoff = datetime.now(UTC) - timedelta(hours=float(args.hours))
    by_vendor: dict[str, dict[str, int]] = {}
    if log_path.is_file() and not log_path.is_symlink():
        for line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
                ts = datetime.fromisoformat(str(rec.get("utc", "")))
            except ValueError:
                continue
            if ts < cutoff:
                continue
            vid = str(rec.get("vendor") or "unknown")
            bucket = by_vendor.setdefault(vid, {"ok": 0, "rate_limited": 0, "error": 0, "tokens": 0})
            outcome = str(rec.get("outcome") or "error")
            bucket[outcome if outcome in ("ok", "rate_limited") else "error"] += 1
            usage = rec.get("usage") if isinstance(rec.get("usage"), dict) else {}
            toks = usage.get("total_tokens")
            if isinstance(toks, int):
                bucket["tokens"] += toks
    report = {"window_hours": args.hours, "log_path": str(log_path), "by_vendor": by_vendor}
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(f"Free Swarm Usage (last {args.hours}h):")
        if not by_vendor:
            print("  (no calls recorded yet)")
        for vid, stats in sorted(by_vendor.items()):
            print(
                f"  {vid:<12} ok={stats['ok']}  429={stats['rate_limited']}  "
                f"err={stats['error']}  tokens={stats['tokens']}"
            )
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="free_swarm.py",
        description="Free-tier multi-vendor execution swarmer with automatic failover and privacy firewall.",
    )
    ap.add_argument("--root", default=None, help="Workspace root (default: HZM_ROOT or auto-discover).")
    ap.add_argument("--vault", default=None, help="Auth vault dir (default: HZM_AUTH_DIR or ~/.config/hzm-auth).")
    ap.add_argument("--state-dir", default=None, help="Usage log dir (default: ~/.local/state/hzm-free-swarm).")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_cat = sub.add_parser("catalog", help="List all supported free-compute providers, quotas, and signup URLs.")
    p_cat.add_argument("--json", action="store_true")
    p_cat.set_defaults(func=cmd_catalog)

    p_probe = sub.add_parser("probe", help="Check which free-compute providers are currently armed.")
    p_probe.add_argument("--live", action="store_true", help="Ping /models on each armed vendor.")
    p_probe.add_argument("--json", action="store_true")
    p_probe.set_defaults(func=cmd_probe)

    p_add = sub.add_parser("add-key", help="Save a free-tier vendor API key into the locked auth vault.")
    p_add.add_argument("--vendor", required=True, help="Vendor ID (e.g. groq, cerebras, gemini, openrouter, nvidia).")
    p_add.add_argument("--from-env", action="store_true", help="Copy key from standard environment variable.")
    p_add.add_argument("--account-id", default="", help="Account ID (required for cloudflare).")
    p_add.add_argument("--model", default="", help="Optional default model override for this vendor.")
    p_add.add_argument("--json", action="store_true")
    p_add.set_defaults(func=cmd_add_key)

    p_an = sub.add_parser("add-node", help="Link a contributed OpenAI-compatible HTTPS GPU/cloud compute node.")
    p_an.add_argument("--id", required=True, help="Short node slug (e.g. donor-h100).")
    p_an.add_argument("--url", required=True, help="HTTPS OpenAI-compatible base URL (e.g. https://node.example.org/v1).")
    p_an.add_argument("--model", required=True, help="Default model ID served by this node.")
    p_an.add_argument("--coder-model", default="", help="Optional coder-role model override.")
    p_an.add_argument("--fast-model", default="", help="Optional fast-role model override.")
    p_an.add_argument("--label", default="", help="Human-friendly label for HUD display.")
    p_an.add_argument("--quota-note", default="", help="Optional donor capacity/limit note.")
    p_an.add_argument(
        "--priority",
        type=int,
        default=DEFAULT_NODE_PRIORITY,
        help=f"Dispatch priority among donor nodes (default {DEFAULT_NODE_PRIORITY}; sorts after built-in catalog).",
    )
    p_an.add_argument("--from-env", default="", help="Read bearer token from this environment variable name.")
    p_an.add_argument("--api-key-stdin", action="store_true", help="Read bearer token from stdin.")
    p_an.add_argument("--no-key", action="store_true", help="Register without a bearer token.")
    p_an.add_argument("--allow-lan", action="store_true", help="Allow http:// strictly for private LAN / local testing.")
    p_an.add_argument("--json", action="store_true")
    p_an.set_defaults(func=cmd_add_node)

    p_rn = sub.add_parser("remove-node", help="Remove a contributed compute node from the vault.")
    p_rn.add_argument("--id", required=True, help="Node ID to remove.")
    p_rn.add_argument("--json", action="store_true")
    p_rn.set_defaults(func=cmd_remove_node)

    p_lsn = sub.add_parser("nodes", help="List linked contributed compute nodes (zero secrets shown).")
    p_lsn.add_argument("--json", action="store_true")
    p_lsn.set_defaults(func=cmd_nodes)

    p_mod = sub.add_parser("models", help="List live available models on an armed vendor.")
    p_mod.add_argument("--vendor", required=True)
    p_mod.add_argument("--filter", default="", help="Case-insensitive substring filter.")
    p_mod.add_argument("--json", action="store_true")
    p_mod.set_defaults(func=cmd_models)

    p_run = sub.add_parser("run", help="Run one clearly defined task on the best armed free vendor.")
    p_run.add_argument("--prompt", default="")
    p_run.add_argument("--prompt-file", default="")
    p_run.add_argument("--system", default="")
    p_run.add_argument("--input-file", action="append", default=[], help="Attach read-only file context (repeatable).")
    p_run.add_argument("--recall", default="", help="Pre-fetch compact context from local Goldwave Memory Daemon (:8788) before calling model.")
    p_run.add_argument("--recall-top", type=int, default=4, help="Max recalled chunks for --recall (1-12, default 4).")
    p_run.add_argument("--output-file", default="", help="Write output directly to file.")
    p_run.add_argument("--extract-code", action="store_true", help="Strip markdown code fences from output.")
    p_run.add_argument("--vendor", default="auto", help="Vendor ID or 'auto' (failover pool).")
    p_run.add_argument("--model", default="", help="Explicit model override.")
    p_run.add_argument("--role", default="default", choices=VALID_ROLES)
    p_run.add_argument("--privacy", default="public_safe", choices=VALID_PRIVACY)
    p_run.add_argument("--prefer-local", action="store_true", help="Try local Ollama GPU before cloud free tiers.")
    p_run.add_argument(
        "--include-donor-nodes",
        action="store_true",
        help="Allow contributed donor nodes in auto-routing fallback (after built-in catalog vendors).",
    )
    p_run.add_argument("--temperature", type=float, default=0.2)
    p_run.add_argument("--max-tokens", type=int, default=None)
    p_run.add_argument("--timeout", type=int, default=90)
    p_run.add_argument("--dry-run", action="store_true")
    p_run.add_argument("--json", action="store_true")
    p_run.set_defaults(func=cmd_run)

    p_fan = sub.add_parser("fanout", help="Fan out a JSON manifest of well-defined subtasks across armed free vendors.")
    p_fan.add_argument("--spec", required=True, help="Path to tasks JSON manifest.")
    p_fan.add_argument("--out-dir", default="", help="Directory for emitted files and swarm_report.json.")
    p_fan.add_argument("--workers", type=int, default=4, help="Concurrent worker threads (1-16).")
    p_fan.add_argument("--order", default="", help="Comma-separated vendor preference order.")
    p_fan.add_argument("--privacy", default="", help="Override spec privacy (public_safe or local_only).")
    p_fan.add_argument("--prefer-local", action="store_true", help="Try local Ollama GPU first.")
    p_fan.add_argument(
        "--include-donor-nodes",
        action="store_true",
        help="Allow contributed donor nodes in auto-routing fallback (after built-in catalog vendors).",
    )
    p_fan.add_argument("--max-retries", type=int, default=1, help="Verification retry rounds on alternate vendor.")
    p_fan.add_argument("--temperature", type=float, default=0.2)
    p_fan.add_argument("--max-tokens", type=int, default=None)
    p_fan.add_argument("--timeout", type=int, default=90)
    p_fan.add_argument("--dry-run", action="store_true")
    p_fan.add_argument("--json", action="store_true")
    p_fan.set_defaults(func=cmd_fanout)

    p_use = sub.add_parser("usage", help="Show recent free-compute call & token volume per vendor.")
    p_use.add_argument("--hours", type=float, default=24.0)
    p_use.add_argument("--json", action="store_true")
    p_use.set_defaults(func=cmd_usage)

    return ap


def main(argv: list[str] | None = None) -> int:
    hzm_paths.use_utf8_output()
    ap = build_parser()
    args = ap.parse_args(argv)
    try:
        return int(args.func(args))
    except (ValueError, TypeError, FileNotFoundError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
