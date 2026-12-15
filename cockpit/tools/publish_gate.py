#!/usr/bin/env python3
"""Multi-seat upload broker and unified auth pipeline for Human AI Cockpit.

Gives every collaborating seat (Neon, Mira, Claude, Codex, OpenCode, Aider, etc.)
uniform, fail-closed access to every configured upload domain (X, GitHub, Zenodo,
Gmail, Google Drive, Moltbook) while enforcing three invariants:

1. Single canonical secret vault outside all git checkouts and outside HZM_ROOT:
   default ``~/.config/hzm-auth/`` (overridable via ``HZM_AUTH_DIR``).
2. Two-phase human approval: any seat may ``probe`` domain readiness or ``stage``
   an immutable upload packet with a SHA-256 ``approval_hash``, but ``publish``
   fails closed without explicit ``--authorized-by <HumanName>`` (AI seat names
   rejected) and a matching ``--confirm-hash``.
3. Zero-dependency stdlib implementation (Python 3.11+): includes pure-stdlib
   RFC 5849 OAuth 1.0a HMAC-SHA1 signing for X API v2 (``POST /2/tweets``),
   one-command Google OAuth 2.0 + PKCE localhost loopback onboarding
   (``google-auth``) + Gmail/Drive dispatch, interactive X key onboarding
   (``x-auth``), redirect blocking on auth requests, idempotency guards against
   double-posting, and secret redaction.

Commands:
  python -B tools/publish_gate.py probe [--live] [--json]
  python -B tools/publish_gate.py init-vault [--json]
  python -B tools/publish_gate.py x-auth [--from-file FILE] [--skip-verify] [--json]
  python -B tools/publish_gate.py google-auth --client-secret-file FILE [--no-browser] [--json]
  python -B tools/publish_gate.py stage --domain x --seat neon --text "..." [--reply-to ID] [--json]
  python -B tools/publish_gate.py list [--status staged|published|cancelled|all] [--json]
  python -B tools/publish_gate.py publish --id PACKET_ID --authorized-by Owner --confirm-hash HASH [--dry-run] [--json]
  python -B tools/publish_gate.py cancel --id PACKET_ID --reason "..." [--json]
"""

from __future__ import annotations

import argparse
import base64
import email.message
import getpass
import hashlib
import hmac
import http.server
import json
import mimetypes
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path
from typing import Any

import hzm_paths

SCHEMA_PACKET = "hzm.publish_packet.v1"
SCHEMA_AUDIT = "hzm.publish_audit.v1"
SUPPORTED_DOMAINS = ("x", "github", "zenodo", "gmail", "gdrive", "moltbook")

X_TWEETS_URL = "https://api.x.com/2/tweets"
X_USERS_ME_URL = "https://api.x.com/2/users/me"
X_MAX_WEIGHTED_CHARS = 280
X_TCO_URL_WEIGHT = 23

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://www.googleapis.com/oauth2/v2/userinfo"
DEFAULT_GOOGLE_SCOPES = (
    "openid",
    "email",
    "https://www.googleapis.com/auth/gmail.compose",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/drive.file",
    "https://www.googleapis.com/auth/drive.readonly",
)

URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
TWEET_ID_RE = re.compile(r"^[0-9]{1,32}$")
PACKET_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{3,95}$")
HEX_PREFIX_RE = re.compile(r"^[0-9a-f]{8,64}$")
HUMAN_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9 .,'-]{1,63}$")
TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")

AI_SEAT_BLOCKLIST = frozenset(
    {
        "agent",
        "ai",
        "aider",
        "anthropic",
        "antigravity",
        "assistant",
        "auto",
        "bot",
        "chatgpt",
        "claude",
        "codex",
        "copilot",
        "cursor",
        "deepseek",
        "gemini",
        "gpt",
        "grok",
        "llama",
        "llm",
        "mira",
        "mistral",
        "model",
        "neon",
        "openai",
        "opencode",
        "pinky",
        "pip",
        "qwen",
        "seat",
        "system",
        "worker",
    }
)
AI_SEAT_PREFIXES = (
    "agent-",
    "ai-",
    "aider-",
    "claude-",
    "codex-",
    "gemini-",
    "gpt-",
    "mira-",
    "neon-",
    "opencode-",
    "pip-",
    "seat-",
)

EXTRA_SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(r"\b(?:sk-ant-[A-Za-z0-9_-]{16,}|sk-proj-[A-Za-z0-9_-]{16,})\b"),
        "API secret token",
    ),
    (
        re.compile(r"\b(?:AKIA[0-9A-Z]{16}|xox[baprs]-[0-9A-Za-z-]{16,})\b"),
        "cloud or chat secret token",
    ),
    (
        re.compile(r"\b(?:rk_live_|sk_live_|whsec_)[0-9A-Za-z]{16,}\b"),
        "payment secret token",
    ),
    (
        re.compile(r"AAAAAAAAAAAAAAAAAAAAA[A-Za-z0-9%_-]{20,}"),
        "X bearer token",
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

X_TEMPLATE: dict[str, str] = {
    "api_key": "",
    "api_secret": "",
    "access_token": "",
    "access_token_secret": "",
    "handle": "",
    "_note": (
        "Never commit to git. Run `publish_gate.py x-auth` or fill these 4 OAuth 1.0a keys from "
        "developer.x.com (App permissions: Read and Write; regenerate Access Token and Secret)."
    ),
}

GOOGLE_TEMPLATE: dict[str, str] = {
    "client_id": "",
    "client_secret": "",
    "refresh_token": "",
    "account": "",
    "_note": (
        "Never commit to git. Run `publish_gate.py google-auth --client-secret-file <json>` "
        "to populate automatically for all seats (Gmail + Drive)."
    ),
}

VAULT_README = """\
Harmonizer Unified Auth Vault (hzm-auth)
========================================

This directory lives OUTSIDE all git repositories and OUTSIDE HZM_ROOT.
Every collaborating seat on this machine reads credentials through
`publish_gate.py` without duplicating secrets into repos or chat logs.

1. X (Twitter) API v2 posting (`x.json`)
   - Run `python -B tools/publish_gate.py x-auth` and paste your 4 OAuth 1.0a
     keys from https://developer.x.com (Project -> App -> User authentication
     settings -> App permissions: Read and Write -> Keys and tokens ->
     regenerate Access Token and Secret after changing permissions).
   - Ensure your X developer account has active pay-per-use API credits
     (required for `POST /2/tweets` on current X API plans).

2. Shared Google OAuth2 for Gmail & Drive across ALL seats (`google.json`)
   - In Google Cloud Console -> APIs & Services -> Credentials, create a free
     "Desktop app" OAuth 2.0 Client ID (enable Gmail API and Google Drive API
     on the project, add yourself as a Test User under OAuth consent screen),
     download the JSON file, and run:
       `python -B tools/publish_gate.py google-auth --client-secret-file <downloaded.json>`
   - That opens a one-time localhost browser login and saves a permanent
     refresh token here so every seat shares Gmail and Drive directly.

3. GitHub & Zenodo (already shared across seats when configured)
   - GitHub uses `gh auth login` (OS keyring) + Git Credential Manager.
   - Zenodo uses `zenodo.json` here or `~/.config/zenodo/token`.

4. Optional private leak blocklist (`blocklist.txt`)
   - Add one case-insensitive literal substring per line (lines starting with
     `#` are ignored) to block operator-specific private terms from ever being
     staged for external upload.
"""


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Fail closed on 3xx redirects so Authorization headers never forward cross-host."""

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
    checked: set[Path] = set()
    while cur not in checked:
        checked.add(cur)
        if cur.exists() and (cur.is_symlink() or getattr(os.path, "isjunction", lambda _: False)(cur)):
            raise ValueError(f"Refusing symlink/junction vault path: {cur}")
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
        raise ValueError(
            "Refusing auth vault inside HZM_ROOT; place HZM_AUTH_DIR outside the workspace."
        )
    if _is_inside_git_repo(resolved_vault):
        raise ValueError(
            "Refusing auth vault inside a git repository; place HZM_AUTH_DIR outside all checkouts."
        )
    return resolved_vault


def resolve_state_dir(explicit: str | None = None) -> Path:
    raw = explicit or os.environ.get("HZM_PUBLISH_STATE_DIR")
    state = Path(raw).expanduser() if raw else (Path.home() / ".local" / "state" / "hzm-publish")
    _reject_path_symlinks(state)
    return state.resolve()


def publish_queue_dir(root: Path) -> Path:
    path = root.resolve() / "audit_lane" / "publish_queue"
    hzm_paths._reject_symlink_chain(path, root.resolve())
    return path


def _restrict_permissions(path: Path, *, is_dir: bool) -> dict[str, Any]:
    if os.name == "nt":
        user = os.environ.get("USERNAME") or ""
        if not user:
            return {"applied": False, "detail": "USERNAME not set; skipping icacls"}
        grant = f"{user}:(OI)(CI)F" if is_dir else f"{user}:F"
        try:
            proc = subprocess.run(
                ["icacls", str(path), "/inheritance:r", "/grant:r", grant],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            return {
                "applied": proc.returncode == 0,
                "detail": "owner-only NTFS ACL applied" if proc.returncode == 0 else proc.stderr.strip(),
            }
        except OSError as exc:
            return {"applied": False, "detail": str(exc)}
    mode = stat.S_IRWXU if is_dir else (stat.S_IRUSR | stat.S_IWUSR)
    os.chmod(path, mode)
    return {"applied": True, "detail": oct(mode)}


def _write_locked_vault_json(vault: Path, filename: str, payload: dict[str, Any]) -> Path:
    vault.mkdir(parents=True, exist_ok=True)
    _restrict_permissions(vault, is_dir=True)
    dest = vault / filename
    if dest.is_symlink():
        raise ValueError(f"Refusing symlink inside vault: {dest}")
    hzm_paths.atomic_write_json(dest, payload)
    _restrict_permissions(dest, is_dir=False)
    return dest


def _load_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    if path.is_symlink():
        raise ValueError(f"Refusing symlink credential file: {path}")
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise TypeError(f"Expected JSON object in {path.name}")
    return data


def _read_blocklist(vault: Path) -> list[str]:
    path = vault / "blocklist.txt"
    if not path.is_file() or path.is_symlink():
        return []
    terms: list[str] = []
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        item = line.strip()
        if not item or item.startswith("#"):
            continue
        terms.append(item)
    return terms


def _normalize_for_leak_scan(text: str) -> str:
    return text.replace("\\\\", "\\").replace("\\", "/")


def check_publish_safe_text(fields: list[str], vault: Path | None = None) -> None:
    expanded: list[str] = []
    for item in fields:
        if item:
            expanded.append(item)
            norm = _normalize_for_leak_scan(item)
            if norm != item:
                expanded.append(norm)
    hzm_paths.check_safe_text(expanded, allow_local_paths=False)
    joined = "\n".join(expanded)
    for pat, label in EXTRA_SECRET_PATTERNS:
        if pat.search(joined):
            raise ValueError(f"Refusing to stage payload containing {label}.")
    if vault is not None:
        lowered = joined.lower()
        for term in _read_blocklist(vault):
            if term.lower() in lowered:
                raise ValueError("Refusing to stage payload matching operator blocklist entry.")


def redact_secrets(text: str, secret_values: list[str]) -> str:
    out = text
    for secret in secret_values:
        if secret and len(secret) >= 4:
            out = out.replace(secret, "<redacted>")
    return out


def canonical_approval_hash(domain: str, action: str, payload: dict[str, Any]) -> str:
    body = json.dumps(
        {"domain": domain, "action": action, "payload": payload},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(body).hexdigest()


def validate_human_approver(name: str) -> str:
    cleaned = name.strip()
    if not cleaned:
        raise ValueError("--authorized-by is required and must name the approving human.")
    if not HUMAN_NAME_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid --authorized-by human name: {name!r}")
    lowered = cleaned.lower()
    first_token = re.split(r"[\s._-]+", lowered)[0]
    if (
        lowered in AI_SEAT_BLOCKLIST
        or first_token in AI_SEAT_BLOCKLIST
        or any(lowered.startswith(prefix) for prefix in AI_SEAT_PREFIXES)
    ):
        raise ValueError(
            f"Refusing publish approval from AI/automation seat {cleaned!r}; "
            "final publication requires an explicit human approver."
        )
    return cleaned


def x_weighted_length(text: str) -> int:
    """Compute X post character length where each http(s) URL counts as 23 chars."""
    total = 0
    pos = 0
    for match in URL_RE.finditer(text):
        total += match.start() - pos
        total += X_TCO_URL_WEIGHT
        pos = match.end()
    total += len(text) - pos
    return total


def _pct_encode(value: str) -> str:
    return urllib.parse.quote(str(value), safe="-._~")


def build_oauth1_header(
    *,
    method: str,
    url: str,
    api_key: str,
    api_secret: str,
    access_token: str,
    access_token_secret: str,
    query_params: dict[str, str] | None = None,
    nonce: str | None = None,
    timestamp: str | None = None,
) -> str:
    """Build an RFC 5849 OAuth 1.0a HMAC-SHA1 Authorization header (pure stdlib)."""
    parsed = urllib.parse.urlsplit(url)
    base_url = urllib.parse.urlunsplit((parsed.scheme.lower(), parsed.netloc.lower(), parsed.path, "", ""))
    oauth_params: dict[str, str] = {
        "oauth_consumer_key": api_key,
        "oauth_nonce": nonce or secrets.token_hex(16),
        "oauth_signature_method": "HMAC-SHA1",
        "oauth_timestamp": timestamp or str(int(time.time())),
        "oauth_token": access_token,
        "oauth_version": "1.0",
    }
    sig_pairs: list[tuple[str, str]] = []
    for key, val in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True):
        sig_pairs.append((_pct_encode(key), _pct_encode(val)))
    if query_params:
        for key, val in query_params.items():
            sig_pairs.append((_pct_encode(key), _pct_encode(val)))
    for key, val in oauth_params.items():
        sig_pairs.append((_pct_encode(key), _pct_encode(val)))
    sig_pairs.sort()
    param_string = "&".join(f"{k}={v}" for k, v in sig_pairs)
    base_string = f"{method.upper()}&{_pct_encode(base_url)}&{_pct_encode(param_string)}"
    signing_key = f"{_pct_encode(api_secret)}&{_pct_encode(access_token_secret)}"
    digest = hmac.new(signing_key.encode("ascii"), base_string.encode("ascii"), hashlib.sha1).digest()
    oauth_params["oauth_signature"] = base64.b64encode(digest).decode("ascii")
    header_parts = [f'{_pct_encode(k)}="{_pct_encode(oauth_params[k])}"' for k in sorted(oauth_params)]
    return "OAuth " + ", ".join(header_parts)


def redact_auth_header(header: str) -> str:
    if header.startswith("OAuth "):
        return re.sub(
            r'(oauth_(?:consumer_key|token|signature|nonce))="[^"]*"',
            r'\1="<redacted>"',
            header,
        )
    if header.lower().startswith("bearer "):
        return "Bearer <redacted>"
    return "<redacted>"


def build_pkce_pair(verifier: str | None = None) -> tuple[str, str]:
    """Return (code_verifier, S256 code_challenge) per RFC 7636."""
    ver = verifier or secrets.token_urlsafe(48)
    digest = hashlib.sha256(ver.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return ver, challenge


def parse_google_client_secret(raw: dict[str, Any]) -> tuple[str, str]:
    """Extract (client_id, client_secret) from Google Cloud OAuth Desktop JSON or flat dict."""
    block = raw.get("installed") or raw.get("web") or raw
    if not isinstance(block, dict):
        raise TypeError("Invalid Google OAuth client JSON structure.")
    cid = str(block.get("client_id") or "").strip()
    csec = str(block.get("client_secret") or "").strip()
    if not cid or not csec:
        raise ValueError("Google OAuth client JSON must contain non-empty client_id and client_secret.")
    return cid, csec


# ---------------------------------------------------------------------------
# Credential resolvers (NEVER echo or return secret values in probe reports!)
# ---------------------------------------------------------------------------


def _load_x_creds(vault: Path) -> tuple[dict[str, str], str]:
    vault_file = vault / "x.json"
    if vault_file.is_file():
        data = _load_json_dict(vault_file)
        oauth1 = {
            k: str(data.get(k) or "").strip()
            for k in ("api_key", "api_secret", "access_token", "access_token_secret")
        }
        if all(oauth1.values()):
            return {"mode": "oauth1", **oauth1}, str(vault_file)
        oauth2 = str(data.get("oauth2_access_token") or "").strip()
        if oauth2:
            return {"mode": "oauth2", "oauth2_access_token": oauth2}, str(vault_file)
    env_oauth1 = {
        "api_key": os.environ.get("X_API_KEY", "").strip(),
        "api_secret": os.environ.get("X_API_SECRET", "").strip(),
        "access_token": os.environ.get("X_ACCESS_TOKEN", "").strip(),
        "access_token_secret": os.environ.get("X_ACCESS_TOKEN_SECRET", "").strip(),
    }
    if all(env_oauth1.values()):
        return {"mode": "oauth1", **env_oauth1}, "env:X_API_KEY+X_ACCESS_TOKEN"
    env_oauth2 = os.environ.get("X_OAUTH2_ACCESS_TOKEN", "").strip()
    if env_oauth2:
        return {"mode": "oauth2", "oauth2_access_token": env_oauth2}, "env:X_OAUTH2_ACCESS_TOKEN"
    return {}, ""


def _load_zenodo_token(vault: Path) -> tuple[str, str]:
    vault_file = vault / "zenodo.json"
    if vault_file.is_file():
        data = _load_json_dict(vault_file)
        token = str(data.get("token") or data.get("access_token") or "").strip()
        if token:
            return token, str(vault_file)
    legacy = Path.home() / ".config" / "zenodo" / "token"
    if legacy.is_file() and not legacy.is_symlink():
        token = legacy.read_text(encoding="utf-8-sig").strip()
        if token:
            return token, str(legacy)
    for var in ("ZENODO_TOKEN", "ZENODO_ACCESS_TOKEN"):
        val = os.environ.get(var, "").strip()
        if val:
            return val, f"env:{var}"
    return "", ""


def _load_google_creds(vault: Path) -> tuple[dict[str, str], str]:
    vault_file = vault / "google.json"
    if vault_file.is_file():
        data = _load_json_dict(vault_file)
        creds = {
            "client_id": str(data.get("client_id") or "").strip(),
            "client_secret": str(data.get("client_secret") or "").strip(),
            "refresh_token": str(data.get("refresh_token") or "").strip(),
            "account": str(data.get("account") or "").strip(),
        }
        if creds["client_id"] and creds["client_secret"] and creds["refresh_token"]:
            return creds, str(vault_file)
    return {}, ""


def _probe_moltbook(vault: Path) -> tuple[bool, str]:
    vault_file = vault / "moltbook.json"
    if vault_file.is_file() and not vault_file.is_symlink() and vault_file.stat().st_size > 2:
        return True, str(vault_file)
    legacy_dir = Path.home() / ".config" / "moltbook"
    if legacy_dir.is_dir() and not legacy_dir.is_symlink():
        for name in ("credentials.json", "auth.json", "token", "api_key"):
            child = legacy_dir / name
            if child.is_file() and not child.is_symlink() and child.stat().st_size > 2:
                return True, str(child)
    if os.environ.get("MOLTBOOK_API_KEY", "").strip():
        return True, "env:MOLTBOOK_API_KEY"
    return False, ""


def _probe_github() -> dict[str, Any]:
    gh = shutil.which("gh")
    git = shutil.which("git")
    cred_helper = ""
    if git:
        try:
            gproc = subprocess.run(
                [git, "config", "--get-all", "credential.helper"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            helpers = [line.strip() for line in gproc.stdout.splitlines() if line.strip()]
            cred_helper = ",".join(helpers)
        except OSError:
            cred_helper = ""
    if not gh:
        return {
            "domain": "github",
            "status": "missing_auth",
            "shared_across_seats": False,
            "auth_source": "",
            "setup_hint": "Install GitHub CLI (`gh`) and run `gh auth login`.",
        }
    try:
        proc = subprocess.run(
            [gh, "auth", "status"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except OSError as exc:
        return {
            "domain": "github",
            "status": "missing_auth",
            "shared_across_seats": False,
            "auth_source": "",
            "setup_hint": f"Unable to invoke `gh auth status`: {exc}",
        }
    if proc.returncode == 0:
        detail = "gh CLI keyring"
        if git:
            detail += f" + git ({cred_helper or 'no credential.helper'})"
        else:
            detail += " (git missing)"
        return {
            "domain": "github",
            "status": "ready",
            "shared_across_seats": True,
            "auth_source": detail,
            "setup_hint": "",
        }
    return {
        "domain": "github",
        "status": "missing_auth",
        "shared_across_seats": False,
        "auth_source": "gh CLI (not logged in)",
        "setup_hint": "Run `gh auth login` once; all local seats inherit the OS keyring.",
    }


def _verify_x_live(creds: dict[str, str], timeout_sec: int = 20) -> dict[str, Any]:
    secret_values = [v for k, v in creds.items() if k != "mode" and v]
    if creds["mode"] == "oauth1":
        auth_header = build_oauth1_header(
            method="GET",
            url=X_USERS_ME_URL,
            api_key=creds["api_key"],
            api_secret=creds["api_secret"],
            access_token=creds["access_token"],
            access_token_secret=creds["access_token_secret"],
        )
    else:
        auth_header = f"Bearer {creds['oauth2_access_token']}"
    req = urllib.request.Request(
        X_USERS_ME_URL,
        method="GET",
        headers={
            "Authorization": auth_header,
            "Accept": "application/json",
            "User-Agent": "harmonizer-publish-gate/1.0",
        },
    )
    try:
        with _http_opener().open(req, timeout=timeout_sec) as resp:
            parsed = json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        err_text = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
        return {"ok": False, "detail": f"HTTP {exc.code}: {redact_secrets(err_text[:200], secret_values)}"}
    except OSError as exc:
        return {"ok": False, "detail": redact_secrets(str(exc), secret_values)}
    user = parsed.get("data") or {}
    handle = str(user.get("username") or "").strip()
    return {"ok": bool(handle), "handle": f"@{handle}" if handle else "", "user_id": str(user.get("id") or "")}


def _verify_zenodo_live(token: str, timeout_sec: int = 20) -> dict[str, Any]:
    url = "https://zenodo.org/api/deposit/depositions?size=1"
    req = urllib.request.Request(
        url,
        method="GET",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
    )
    try:
        with _http_opener().open(req, timeout=timeout_sec) as resp:
            return {"ok": getattr(resp, "status", 200) == 200, "detail": f"HTTP {getattr(resp, 'status', 200)}"}
    except urllib.error.HTTPError as exc:
        return {"ok": False, "detail": f"HTTP {exc.code}"}
    except OSError as exc:
        return {"ok": False, "detail": redact_secrets(str(exc), [token])}


def probe_all_domains(vault: Path, *, live: bool = False) -> dict[str, Any]:
    domains: list[dict[str, Any]] = []
    domains.append(_probe_github())

    z_tok, z_src = _load_zenodo_token(vault)
    z_row: dict[str, Any] = {
        "domain": "zenodo",
        "status": "ready" if z_tok else "missing_auth",
        "shared_across_seats": bool(z_tok),
        "auth_source": z_src if z_tok else "",
        "setup_hint": ""
        if z_tok
        else f"Create {vault / 'zenodo.json'} with {{\"token\": \"...\"}} or ~/.config/zenodo/token.",
    }
    if live and z_tok:
        z_row["live_check"] = _verify_zenodo_live(z_tok)
    domains.append(z_row)

    x_creds, x_src = _load_x_creds(vault)
    x_row: dict[str, Any] = {
        "domain": "x",
        "status": "ready" if x_creds else "missing_auth",
        "shared_across_seats": bool(x_creds),
        "auth_source": f"{x_src} ({x_creds['mode']})" if x_creds else "",
        "setup_hint": ""
        if x_creds
        else (
            f"Run `publish_gate.py x-auth` to save OAuth 1.0a Read+Write keys into {vault / 'x.json'} "
            "(with active developer.x.com pay-per-use credits)."
        ),
    }
    if live and x_creds:
        x_row["live_check"] = _verify_x_live(x_creds)
    domains.append(x_row)

    g_creds, g_src = _load_google_creds(vault)
    g_live: dict[str, Any] | None = None
    if live and g_creds:
        try:
            _google_refresh_access_token(g_creds, timeout_sec=15)
            g_live = {"ok": True, "detail": "OAuth2 refresh succeeded"}
        except (RuntimeError, OSError, ValueError) as exc:
            g_live = {"ok": False, "detail": str(exc)}
    for g_domain, cli_name in (("gmail", "gmail"), ("gdrive", "gdrive")):
        if g_creds:
            row: dict[str, Any] = {
                "domain": g_domain,
                "status": "ready",
                "shared_across_seats": True,
                "auth_source": g_src + (f" ({g_creds['account']})" if g_creds.get("account") else ""),
                "setup_hint": "",
            }
            if g_live is not None:
                row["live_check"] = g_live
            domains.append(row)
        elif shutil.which(cli_name):
            domains.append(
                {
                    "domain": g_domain,
                    "status": "plugin_only",
                    "shared_across_seats": False,
                    "auth_source": f"host plugin CLI (`{cli_name}`)",
                    "setup_hint": (
                        f"Host-plugin seats only; run `publish_gate.py google-auth --client-secret-file <json>` "
                        f"to write {vault / 'google.json'} for all seats."
                    ),
                }
            )
        else:
            domains.append(
                {
                    "domain": g_domain,
                    "status": "missing_auth",
                    "shared_across_seats": False,
                    "auth_source": "",
                    "setup_hint": (
                        f"Run `publish_gate.py google-auth --client-secret-file <json>` to create "
                        f"{vault / 'google.json'} for all seats."
                    ),
                }
            )

    mb_ready, mb_src = _probe_moltbook(vault)
    domains.append(
        {
            "domain": "moltbook",
            "status": "ready" if mb_ready else "missing_auth",
            "shared_across_seats": mb_ready,
            "auth_source": mb_src,
            "setup_hint": ""
            if mb_ready
            else f"Add credentials to {vault / 'moltbook.json'} or ~/.config/moltbook/.",
        }
    )

    return {
        "vault_dir": str(vault),
        "vault_initialized": vault.is_dir(),
        "domains": domains,
    }


# ---------------------------------------------------------------------------
# Queue & Audit Log helpers
# ---------------------------------------------------------------------------


def _load_packet(queue_dir: Path, packet_id: str) -> tuple[Path, dict[str, Any]]:
    if not PACKET_ID_RE.fullmatch(packet_id) or ".." in packet_id:
        raise ValueError(f"Invalid packet ID: {packet_id!r}")
    path = queue_dir / f"{packet_id}.json"
    if path.is_symlink():
        raise ValueError(f"Refusing symlink packet: {path}")
    if not path.is_file():
        raise FileNotFoundError(f"Unknown publish packet: {packet_id}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schema") != SCHEMA_PACKET:
        raise ValueError(f"Corrupt publish packet schema in {packet_id}")
    return path, data


def _append_audit_log(state_dir: Path, entry: dict[str, Any]) -> Path:
    state_dir.mkdir(parents=True, exist_ok=True)
    log_path = state_dir / "audit.jsonl"
    if log_path.is_symlink():
        raise ValueError(f"Refusing symlink audit log: {log_path}")
    record = {"schema": SCHEMA_AUDIT, "utc": hzm_paths.utc_now_str(), **entry}
    line = json.dumps(record, sort_keys=True, ensure_ascii=False) + "\n"
    with log_path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(line)
    return log_path


# ---------------------------------------------------------------------------
# Domain execution drivers
# ---------------------------------------------------------------------------


def _dispatch_x(
    payload: dict[str, Any],
    vault: Path,
    *,
    dry_run: bool,
    timeout_sec: int = 30,
) -> dict[str, Any]:
    creds, src = _load_x_creds(vault)
    body: dict[str, Any] = {"text": payload["text"]}
    if payload.get("reply_to"):
        body["reply"] = {"in_reply_to_tweet_id": str(payload["reply_to"])}
    if payload.get("quote_tweet_id"):
        body["quote_tweet_id"] = str(payload["quote_tweet_id"])
    raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8")

    if not creds:
        if dry_run:
            return {
                "dry_run": True,
                "auth_ready": False,
                "method": "POST",
                "url": X_TWEETS_URL,
                "auth_header": "<missing x.json credentials>",
                "body": body,
                "setup_hint": f"Run `publish_gate.py x-auth` to populate {vault / 'x.json'}.",
            }
        raise RuntimeError(
            f"Missing X credentials. Run `publish_gate.py x-auth` to populate {vault / 'x.json'} "
            "or set X_API_KEY/X_API_SECRET/X_ACCESS_TOKEN/X_ACCESS_TOKEN_SECRET."
        )

    secret_values = [v for k, v in creds.items() if k != "mode" and v]
    if creds["mode"] == "oauth1":
        auth_header = build_oauth1_header(
            method="POST",
            url=X_TWEETS_URL,
            api_key=creds["api_key"],
            api_secret=creds["api_secret"],
            access_token=creds["access_token"],
            access_token_secret=creds["access_token_secret"],
        )
    else:
        auth_header = f"Bearer {creds['oauth2_access_token']}"

    if dry_run:
        return {
            "dry_run": True,
            "auth_ready": True,
            "auth_source": src,
            "method": "POST",
            "url": X_TWEETS_URL,
            "auth_header": redact_auth_header(auth_header),
            "body": body,
        }

    req = urllib.request.Request(
        X_TWEETS_URL,
        data=raw_body,
        method="POST",
        headers={
            "Authorization": auth_header,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "harmonizer-publish-gate/1.0",
        },
    )
    opener = _http_opener()
    try:
        with opener.open(req, timeout=timeout_sec) as resp:
            resp_body = resp.read().decode("utf-8", errors="replace")
            status_code = getattr(resp, "status", 201)
    except urllib.error.HTTPError as exc:
        err_text = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
        safe_err = redact_secrets(err_text[:600], secret_values)
        raise RuntimeError(f"X API HTTP {exc.code}: {safe_err}") from None
    except (TimeoutError, OSError) as exc:
        safe_err = redact_secrets(str(exc), secret_values)
        raise TimeoutError(
            f"X API transport error (verify live timeline before retrying): {safe_err}"
        ) from None

    parsed = json.loads(resp_body)
    tweet_id = str((parsed.get("data") or {}).get("id") or "").strip()
    if not tweet_id:
        raise RuntimeError(f"X API HTTP {status_code} returned no tweet id: {resp_body[:300]}")
    return {
        "dry_run": False,
        "http_status": status_code,
        "remote_id": tweet_id,
        "live_url": f"https://x.com/i/web/status/{tweet_id}",
    }


def _dispatch_github(action: str, payload: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    repo_path = Path(str(payload["repo_path"])).expanduser().resolve()
    if not (repo_path / ".git").exists():
        raise RuntimeError(f"Not a git checkout: {repo_path}")
    if action == "release":
        tag = str(payload["tag"])
        title = str(payload.get("title") or tag)
        notes = str(payload.get("text") or "")
        gh = shutil.which("gh") or "gh"
        cmd = [gh, "release", "create", tag, "--title", title, "--notes", notes]
        if dry_run:
            return {"dry_run": True, "auth_ready": _probe_github()["status"] == "ready", "command": cmd}
        proc = subprocess.run(cmd, cwd=str(repo_path), capture_output=True, text=True, timeout=120, check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"gh release create failed (exit {proc.returncode}): {proc.stderr.strip()[:500]}")
        url = proc.stdout.strip().splitlines()[-1] if proc.stdout.strip() else tag
        return {"dry_run": False, "remote_id": tag, "live_url": url}

    remote = str(payload.get("remote") or "origin")
    branch = str(payload.get("branch") or "main")
    cmd = ["git", "-C", str(repo_path), "push", remote, branch]
    if dry_run:
        return {"dry_run": True, "auth_ready": _probe_github()["status"] == "ready", "command": cmd}
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"git push failed (exit {proc.returncode}): {proc.stderr.strip()[:500]}")
    rev = subprocess.run(
        ["git", "-C", str(repo_path), "rev-parse", "--short", "HEAD"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    sha = rev.stdout.strip()
    return {
        "dry_run": False,
        "remote_id": sha or branch,
        "live_url": f"{remote}/{branch}@{sha}" if sha else f"{remote}/{branch}",
    }


def _dispatch_zenodo(
    payload: dict[str, Any],
    vault: Path,
    *,
    dry_run: bool,
    timeout_sec: int = 30,
) -> dict[str, Any]:
    token, src = _load_zenodo_token(vault)
    deposition_id = str(payload.get("deposition_id") or "").strip()
    sandbox = bool(payload.get("sandbox", False))
    host = "https://sandbox.zenodo.org" if sandbox else "https://zenodo.org"
    if not deposition_id:
        raise RuntimeError("Zenodo publish packet requires payload.deposition_id.")
    url = f"{host}/api/deposit/depositions/{urllib.parse.quote(deposition_id, safe='')}/actions/publish"
    if dry_run:
        return {
            "dry_run": True,
            "auth_ready": bool(token),
            "auth_source": src,
            "method": "POST",
            "url": url,
            "auth_header": "Bearer <redacted>" if token else "<missing zenodo token>",
        }
    if not token:
        raise RuntimeError(f"Missing Zenodo token in {vault / 'zenodo.json'} or ~/.config/zenodo/token.")
    req = urllib.request.Request(
        url,
        data=b"",
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "User-Agent": "harmonizer-publish-gate/1.0",
        },
    )
    opener = _http_opener()
    try:
        with opener.open(req, timeout=timeout_sec) as resp:
            resp_body = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        err_text = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
        raise RuntimeError(f"Zenodo HTTP {exc.code}: {redact_secrets(err_text[:500], [token])}") from None
    parsed = json.loads(resp_body)
    doi = str(parsed.get("doi") or (parsed.get("metadata") or {}).get("doi") or "").strip()
    rec_id = str(parsed.get("record_id") or parsed.get("id") or deposition_id)
    return {
        "dry_run": False,
        "remote_id": rec_id,
        "live_url": f"https://doi.org/{doi}" if doi else f"{host}/records/{rec_id}",
    }


def _google_refresh_access_token(creds: dict[str, str], timeout_sec: int = 20) -> str:
    form = urllib.parse.urlencode(
        {
            "client_id": creds["client_id"],
            "client_secret": creds["client_secret"],
            "refresh_token": creds["refresh_token"],
            "grant_type": "refresh_token",
        }
    ).encode("ascii")
    req = urllib.request.Request(
        GOOGLE_TOKEN_URL,
        data=form,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    secret_values = [creds["client_secret"], creds["refresh_token"]]
    try:
        with _http_opener().open(req, timeout=timeout_sec) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_text = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
        raise RuntimeError(
            f"Google OAuth2 refresh HTTP {exc.code}: {redact_secrets(err_text[:400], secret_values)}"
        ) from None
    token = str(data.get("access_token") or "").strip()
    if not token:
        raise RuntimeError("Google OAuth2 refresh returned no access_token.")
    return token


def _dispatch_gmail(
    action: str,
    payload: dict[str, Any],
    vault: Path,
    *,
    dry_run: bool,
    timeout_sec: int = 30,
) -> dict[str, Any]:
    creds, src = _load_google_creds(vault)
    endpoint = (
        "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"
        if action == "send"
        else "https://gmail.googleapis.com/gmail/v1/users/me/drafts"
    )
    if dry_run:
        return {
            "dry_run": True,
            "auth_ready": bool(creds),
            "auth_source": src or ("host plugin CLI (`gmail`)" if shutil.which("gmail") else ""),
            "method": "POST",
            "url": endpoint,
            "to": payload.get("to"),
            "subject": payload.get("subject"),
        }
    if not creds:
        raise RuntimeError(
            f"Direct cross-seat Gmail requires {vault / 'google.json'} "
            "(run `publish_gate.py google-auth --client-secret-file <json>`)."
        )
    access_token = _google_refresh_access_token(creds, timeout_sec=timeout_sec)
    msg = email.message.EmailMessage()
    msg["To"] = str(payload["to"])
    msg["Subject"] = str(payload["subject"])
    msg.set_content(str(payload["text"]))
    raw_b64 = base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii")
    body = {"raw": raw_b64} if action == "send" else {"message": {"raw": raw_b64}}
    req = urllib.request.Request(
        endpoint,
        data=json.dumps(body).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    try:
        with _http_opener().open(req, timeout=timeout_sec) as resp:
            parsed = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_text = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
        raise RuntimeError(f"Gmail API HTTP {exc.code}: {redact_secrets(err_text[:400], [access_token])}") from None
    rec_id = str(parsed.get("id") or "")
    return {"dry_run": False, "remote_id": rec_id, "live_url": f"gmail:{action}:{rec_id}"}


def _dispatch_gdrive(
    payload: dict[str, Any],
    vault: Path,
    *,
    dry_run: bool,
    timeout_sec: int = 60,
) -> dict[str, Any]:
    creds, src = _load_google_creds(vault)
    file_path = Path(str(payload["file_path"])).expanduser().resolve()
    if not file_path.is_file():
        raise RuntimeError(f"File to upload not found: {file_path}")
    url = "https://www.googleapis.com/upload/drive/v3/files?uploadType=multipart&fields=id,webViewLink"
    if dry_run:
        return {
            "dry_run": True,
            "auth_ready": bool(creds),
            "auth_source": src or ("host plugin CLI (`gdrive`)" if shutil.which("gdrive") else ""),
            "method": "POST",
            "url": url,
            "file_name": file_path.name,
            "folder_id": payload.get("folder_id"),
        }
    if not creds:
        raise RuntimeError(
            f"Direct cross-seat Drive upload requires {vault / 'google.json'} "
            "(run `publish_gate.py google-auth --client-secret-file <json>`)."
        )
    access_token = _google_refresh_access_token(creds, timeout_sec=20)
    boundary = f"hzm-drive-{secrets.token_hex(12)}"
    meta: dict[str, Any] = {"name": file_path.name}
    if payload.get("folder_id"):
        meta["parents"] = [str(payload["folder_id"])]
    mime = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
    parts = [
        f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n".encode("ascii"),
        json.dumps(meta).encode("utf-8"),
        f"\r\n--{boundary}\r\nContent-Type: {mime}\r\n\r\n".encode("ascii"),
        file_path.read_bytes(),
        f"\r\n--{boundary}--\r\n".encode("ascii"),
    ]
    req = urllib.request.Request(
        url,
        data=b"".join(parts),
        method="POST",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": f"multipart/related; boundary={boundary}",
        },
    )
    try:
        with _http_opener().open(req, timeout=timeout_sec) as resp:
            parsed = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_text = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
        raise RuntimeError(f"Drive API HTTP {exc.code}: {redact_secrets(err_text[:400], [access_token])}") from None
    file_id = str(parsed.get("id") or "")
    link = str(parsed.get("webViewLink") or f"https://drive.google.com/file/d/{file_id}/view")
    return {"dry_run": False, "remote_id": file_id, "live_url": link}


# ---------------------------------------------------------------------------
# Subcommand handlers
# ---------------------------------------------------------------------------


def cmd_init_vault(args: argparse.Namespace) -> int:
    root = hzm_paths.discover_root(args.root)
    vault = resolve_vault_dir(root, args.vault)
    vault.mkdir(parents=True, exist_ok=True)
    acl = _restrict_permissions(vault, is_dir=True)
    created: list[str] = []
    skipped: list[str] = []
    files = [
        ("x.template.json", json.dumps(X_TEMPLATE, indent=2) + "\n"),
        ("google.template.json", json.dumps(GOOGLE_TEMPLATE, indent=2) + "\n"),
        ("README.txt", VAULT_README),
    ]
    for name, content in files:
        dest = vault / name
        if dest.is_symlink():
            raise ValueError(f"Refusing symlink inside vault: {dest}")
        if dest.exists() and not args.force_templates:
            skipped.append(name)
            continue
        dest.write_text(content, encoding="utf-8", newline="\n")
        _restrict_permissions(dest, is_dir=False)
        created.append(name)
    report = {
        "vault_dir": str(vault),
        "permissions": acl,
        "created_templates": created,
        "kept_existing": skipped,
    }
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(f"Initialized auth vault: {vault}")
        print(f"Permissions: {acl['detail']}")
        if created:
            print(f"Created: {', '.join(created)}")
        if skipped:
            print(f"Kept existing: {', '.join(skipped)}")
        print("Next: run `publish_gate.py x-auth` and/or `publish_gate.py google-auth`, then `probe`.")
    return 0


def cmd_x_auth(args: argparse.Namespace) -> int:
    root = hzm_paths.discover_root(args.root)
    vault = resolve_vault_dir(root, args.vault)
    if args.from_file:
        src_path = Path(args.from_file).expanduser().resolve()
        if not src_path.is_file():
            raise FileNotFoundError(f"X credentials file not found: {src_path}")
        data = _load_json_dict(src_path)
        creds = {
            k: str(data.get(k) or "").strip()
            for k in ("api_key", "api_secret", "access_token", "access_token_secret")
        }
        handle = str(data.get("handle") or "").strip()
    else:
        print("Enter X API v2 OAuth 1.0a Read+Write keys (input hidden; saved only to local vault):")
        creds = {
            "api_key": getpass.getpass("  API Key (Consumer Key): ").strip(),
            "api_secret": getpass.getpass("  API Secret (Consumer Secret): ").strip(),
            "access_token": getpass.getpass("  Access Token: ").strip(),
            "access_token_secret": getpass.getpass("  Access Token Secret: ").strip(),
        }
        handle = ""
    missing = [k for k, v in creds.items() if not v]
    if missing:
        raise ValueError(f"Missing required X OAuth 1.0a field(s): {', '.join(missing)}")

    live_check: dict[str, Any] | None = None
    if not args.skip_verify:
        live_check = _verify_x_live({"mode": "oauth1", **creds})
        if not live_check.get("ok"):
            raise RuntimeError(
                f"X credential verification failed ({live_check.get('detail', 'unknown error')}); "
                "refusing to write unverified x.json (pass --skip-verify to store offline)."
            )
        handle = live_check.get("handle") or handle

    stored = {**creds, "handle": handle, "configured_utc": hzm_paths.utc_now_str()}
    dest = _write_locked_vault_json(vault, "x.json", stored)
    report = {
        "saved": str(dest),
        "handle": handle,
        "verified_live": not args.skip_verify,
        "shared_across_seats": True,
    }
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        who = f" as {handle}" if handle else ""
        print(f"Saved locked X credentials{who} -> {dest}")
    return 0


def cmd_google_auth(args: argparse.Namespace) -> int:
    root = hzm_paths.discover_root(args.root)
    vault = resolve_vault_dir(root, args.vault)
    if args.client_secret_file:
        src = Path(args.client_secret_file).expanduser().resolve()
        if not src.is_file():
            raise FileNotFoundError(
                f"Google OAuth client JSON not found: {src}. "
                "Download a 'Desktop app' OAuth client JSON from "
                "https://console.cloud.google.com/apis/credentials (or run `google-auth` "
                "without --client-secret-file to paste Client ID and Client Secret directly)."
            )
        client_id, client_secret = parse_google_client_secret(_load_json_dict(src))
    else:
        client_id = (args.client_id or "").strip() or input("Google OAuth Client ID: ").strip()
        client_secret = getpass.getpass("Google OAuth Client Secret: ").strip()
        if not client_id or not client_secret:
            raise ValueError("Both Google client_id and client_secret are required.")

    scopes = [s.strip() for s in args.scopes.split(",") if s.strip()] if args.scopes else list(DEFAULT_GOOGLE_SCOPES)
    state = secrets.token_urlsafe(24)
    code_verifier, code_challenge = build_pkce_pair()
    captured: dict[str, str] = {}

    class _CallbackHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            captured["state"] = (query.get("state") or [""])[0]
            captured["code"] = (query.get("code") or [""])[0]
            captured["error"] = (query.get("error") or [""])[0]
            body = (
                b"<!doctype html><html><body><h2>Harmonizer Google Auth complete</h2>"
                b"<p>You may close this tab and return to your terminal.</p></body></html>"
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *log_args: Any) -> None:
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), _CallbackHandler)
    try:
        port = server.server_address[1]
        redirect_uri = f"http://127.0.0.1:{port}/callback"
        params = urllib.parse.urlencode(
            {
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "scope": " ".join(scopes),
                "access_type": "offline",
                "prompt": "consent",
                "state": state,
                "code_challenge": code_challenge,
                "code_challenge_method": "S256",
            }
        )
        auth_url = f"{GOOGLE_AUTH_URL}?{params}"
        if not args.json:
            print("Approve Google access in your browser (Gmail + Drive for all local seats):")
            print(f"  {auth_url}")
        if not args.no_browser:
            webbrowser.open(auth_url)
        server.timeout = float(args.timeout)
        server.handle_request()
    finally:
        server.server_close()

    if not captured:
        raise TimeoutError(f"Timed out after {args.timeout}s waiting for Google OAuth loopback callback.")
    if captured.get("error"):
        raise RuntimeError(f"Google OAuth returned error: {captured['error']}")
    if not hmac.compare_digest(captured.get("state", ""), state):
        raise RuntimeError("Google OAuth CSRF state mismatch; aborting.")
    code = captured.get("code", "")
    if not code:
        raise RuntimeError("Google OAuth callback did not include an authorization code.")

    form = urllib.parse.urlencode(
        {
            "client_id": client_id,
            "client_secret": client_secret,
            "code": code,
            "code_verifier": code_verifier,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
        }
    ).encode("ascii")
    req = urllib.request.Request(
        GOOGLE_TOKEN_URL,
        data=form,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        with _http_opener().open(req, timeout=25) as resp:
            tok_data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_text = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
        raise RuntimeError(
            f"Google token exchange HTTP {exc.code}: {redact_secrets(err_text[:400], [client_secret, code])}"
        ) from None

    refresh_token = str(tok_data.get("refresh_token") or "").strip()
    access_token = str(tok_data.get("access_token") or "").strip()
    if not refresh_token:
        raise RuntimeError(
            "Google did not return a refresh_token. Revoke previous app grant in Google Account security "
            "or ensure prompt=consent was completed, then retry."
        )

    account = ""
    if access_token:
        ureq = urllib.request.Request(
            GOOGLE_USERINFO_URL,
            method="GET",
            headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
        )
        try:
            with _http_opener().open(ureq, timeout=15) as uresp:
                uinfo = json.loads(uresp.read().decode("utf-8"))
                account = str(uinfo.get("email") or "").strip()
        except (urllib.error.HTTPError, OSError, ValueError):
            account = ""

    stored = {
        "client_id": client_id,
        "client_secret": client_secret,
        "refresh_token": refresh_token,
        "account": account,
        "scopes": scopes,
        "configured_utc": hzm_paths.utc_now_str(),
    }
    dest = _write_locked_vault_json(vault, "google.json", stored)
    report = {
        "saved": str(dest),
        "account": account,
        "scopes": scopes,
        "shared_across_seats": True,
    }
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        who = f" ({account})" if account else ""
        print(f"Saved locked Google OAuth credentials{who} -> {dest}")
        print("Every local seat now has direct Gmail + Drive access through publish_gate.py.")
    return 0


def cmd_probe(args: argparse.Namespace) -> int:
    root = hzm_paths.discover_root(args.root)
    vault = resolve_vault_dir(root, args.vault)
    report = probe_all_domains(vault, live=bool(args.live))
    if args.json:
        print(json.dumps(report, indent=2))
        return 0
    print(f"Auth vault: {report['vault_dir']} ({'initialized' if report['vault_initialized'] else 'not initialized'})")
    for row in report["domains"]:
        shared = (
            "all-seats"
            if row["shared_across_seats"]
            else "host-only"
            if row["status"] == "plugin_only"
            else "none"
        )
        src = f" [{row['auth_source']}]" if row["auth_source"] else ""
        live_tag = ""
        if "live_check" in row:
            lc = row["live_check"]
            live_tag = f"  live={'OK' if lc.get('ok') else 'FAIL'}({lc.get('handle') or lc.get('detail', '')})"
        print(f"  {row['domain']:<10} {row['status']:<13} ({shared}){src}{live_tag}")
        if row["setup_hint"]:
            print(f"             -> {row['setup_hint']}")
    return 0


def cmd_stage(args: argparse.Namespace) -> int:
    root = hzm_paths.discover_root(args.root)
    vault = resolve_vault_dir(root, args.vault)
    seat = hzm_paths.clean_seat(args.seat)
    domain = args.domain.lower().strip()
    if domain not in SUPPORTED_DOMAINS:
        raise ValueError(f"Unsupported domain {domain!r}; choose from {', '.join(SUPPORTED_DOMAINS)}")

    text = args.text or ""
    if args.text_file:
        text = Path(args.text_file).read_text(encoding="utf-8-sig").strip()

    action = (args.action or "").strip().lower()
    payload: dict[str, Any] = {}
    scan_fields: list[str] = [args.note or ""]

    if domain == "x":
        action = action or "post"
        if action != "post":
            raise ValueError(f"Unsupported X action {action!r}; only 'post' is supported.")
        text = text.strip()
        if not text:
            raise ValueError("X post requires non-empty --text or --text-file.")
        weighted = x_weighted_length(text)
        if not args.long_post and weighted > X_MAX_WEIGHTED_CHARS:
            raise ValueError(
                f"X post exceeds {X_MAX_WEIGHTED_CHARS} weighted chars "
                f"(got {weighted}; URLs count as {X_TCO_URL_WEIGHT})."
            )
        reply_to = (args.reply_to or "").strip() or None
        quote_id = (args.quote_tweet_id or "").strip() or None
        if reply_to and not TWEET_ID_RE.fullmatch(reply_to):
            raise ValueError(f"Invalid numeric --reply-to tweet ID: {reply_to!r}")
        if quote_id and not TWEET_ID_RE.fullmatch(quote_id):
            raise ValueError(f"Invalid numeric --quote-tweet-id: {quote_id!r}")
        payload = {
            "text": text,
            "weighted_chars": weighted,
            "reply_to": reply_to,
            "quote_tweet_id": quote_id,
        }
        scan_fields.append(text)
    elif domain == "github":
        action = action or "push"
        if action not in {"push", "release"}:
            raise ValueError(f"Unsupported GitHub action {action!r}; choose 'push' or 'release'.")
        if not args.repo_path:
            raise ValueError("GitHub stage requires --repo-path.")
        if action == "release":
            tag = (args.tag or "").strip()
            if not tag or not TAG_RE.fullmatch(tag):
                raise ValueError(f"GitHub release requires valid --tag (got {tag!r}).")
            title = (args.title or tag).strip()
            payload = {
                "repo_path": str(Path(args.repo_path).expanduser().resolve()),
                "tag": tag,
                "title": title,
                "text": text.strip(),
            }
            scan_fields.extend([title, text])
        else:
            payload = {
                "repo_path": str(Path(args.repo_path).expanduser().resolve()),
                "remote": (args.remote or "origin").strip(),
                "branch": (args.branch or "main").strip(),
            }
    elif domain == "zenodo":
        action = action or "publish"
        if not args.deposition_id:
            raise ValueError("Zenodo stage requires --deposition-id.")
        payload = {
            "deposition_id": str(args.deposition_id).strip(),
            "sandbox": bool(args.sandbox),
        }
    elif domain == "gmail":
        action = action or "draft"
        if action not in {"draft", "send"}:
            raise ValueError("Gmail --action must be 'draft' or 'send'.")
        if not args.to or not args.subject or not text.strip():
            raise ValueError("Gmail stage requires --to, --subject, and --text (or --text-file).")
        payload = {"to": args.to.strip(), "subject": args.subject.strip(), "text": text.strip()}
        scan_fields.extend([args.to, args.subject, text])
    elif domain == "gdrive":
        action = action or "upload"
        if not args.file_path:
            raise ValueError("Drive stage requires --file-path.")
        target_file = Path(args.file_path).expanduser().resolve()
        if not target_file.is_file():
            raise ValueError(f"File does not exist: {target_file}")
        payload = {
            "file_path": str(target_file),
            "folder_id": (args.folder_id or "").strip() or None,
        }
    else:
        action = action or "post"
        if not text.strip():
            raise ValueError(f"{domain} stage requires --text or --text-file.")
        payload = {"text": text.strip()}
        scan_fields.append(text)

    check_publish_safe_text(scan_fields, vault=vault if vault.is_dir() else None)
    approval_hash = canonical_approval_hash(domain, action, payload)
    packet_id = f"{hzm_paths.utc_compact_str()}-{domain}-{secrets.token_hex(4)}"
    packet: dict[str, Any] = {
        "schema": SCHEMA_PACKET,
        "packet_id": packet_id,
        "status": "staged",
        "domain": domain,
        "action": action,
        "staged_by_seat": seat,
        "staged_utc": hzm_paths.utc_now_str(),
        "note": (args.note or "").strip(),
        "payload": payload,
        "approval_hash": approval_hash,
        "approval_hash_short": approval_hash[:12],
        "authorized_by": None,
        "published_by_seat": None,
        "published_utc": None,
        "remote_id": None,
        "live_url": None,
        "last_error": None,
    }
    qdir = publish_queue_dir(root)
    qdir.mkdir(parents=True, exist_ok=True)
    hzm_paths.create_exclusive_json(qdir / f"{packet_id}.json", packet)

    if args.json:
        print(json.dumps(packet, indent=2, ensure_ascii=False))
    else:
        print(f"Staged {domain}/{action} packet: {packet_id}")
        print(f"Approval hash: {approval_hash[:12]} ({approval_hash})")
        print(
            f"Approve & publish:\n  python -B tools/publish_gate.py publish "
            f"--id {packet_id} --authorized-by <HumanName> --confirm-hash {approval_hash[:12]}"
        )
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    root = hzm_paths.discover_root(args.root)
    qdir = publish_queue_dir(root)
    items: list[dict[str, Any]] = []
    if qdir.is_dir():
        for path in sorted(qdir.glob("*.json")):
            if path.is_symlink():
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict) or data.get("schema") != SCHEMA_PACKET:
                continue
            if args.status != "all" and data.get("status") != args.status:
                continue
            items.append(data)
    if args.json:
        print(json.dumps({"packets": items}, indent=2, ensure_ascii=False))
        return 0
    if not items:
        print(f"No publish packets with status={args.status}.")
        return 0
    for pkt in items:
        summary = ""
        if isinstance(pkt.get("payload"), dict) and pkt["payload"].get("text"):
            summary = " | " + str(pkt["payload"]["text"]).replace("\n", " ")[:60]
        print(
            f"{pkt['packet_id']}  [{pkt['status']}]  {pkt['domain']}/{pkt['action']}  "
            f"hash={pkt['approval_hash_short']}  seat={pkt['staged_by_seat']}{summary}"
        )
    return 0


def cmd_cancel(args: argparse.Namespace) -> int:
    root = hzm_paths.discover_root(args.root)
    state_dir = resolve_state_dir(args.state_dir)
    qdir = publish_queue_dir(root)
    with hzm_paths.file_lock(qdir / ".publish.lock"):
        pkt_path, packet = _load_packet(qdir, args.id)
        if packet["status"] != "staged":
            raise RuntimeError(
                f"Cannot cancel packet {args.id} in status {packet['status']!r} (must be 'staged')."
            )
        packet["status"] = "cancelled"
        packet["last_error"] = (args.reason or "cancelled by operator").strip()
        hzm_paths.atomic_write_json(pkt_path, packet)
    _append_audit_log(
        state_dir,
        {
            "packet_id": packet["packet_id"],
            "domain": packet["domain"],
            "action": packet["action"],
            "approval_hash": packet["approval_hash"],
            "outcome": "cancelled",
            "reason": packet["last_error"],
        },
    )
    if args.json:
        print(json.dumps(packet, indent=2, ensure_ascii=False))
    else:
        print(f"Cancelled packet {args.id}.")
    return 0


def cmd_publish(args: argparse.Namespace) -> int:
    root = hzm_paths.discover_root(args.root)
    vault = resolve_vault_dir(root, args.vault)
    state_dir = resolve_state_dir(args.state_dir)
    approver = validate_human_approver(args.authorized_by)
    confirm = args.confirm_hash.strip().lower()
    if not HEX_PREFIX_RE.fullmatch(confirm):
        raise ValueError("--confirm-hash must be at least 8 lowercase hex characters.")
    exec_seat = hzm_paths.clean_seat(args.seat) if args.seat else "operator"
    qdir = publish_queue_dir(root)

    with hzm_paths.file_lock(qdir / ".publish.lock"):
        pkt_path, packet = _load_packet(qdir, args.id)
        if packet["status"] != "staged":
            raise RuntimeError(
                f"Refusing duplicate/invalid publish: packet {args.id} has status={packet['status']!r}."
            )
        recomputed = canonical_approval_hash(packet["domain"], packet["action"], packet["payload"])
        if recomputed != packet.get("approval_hash"):
            raise RuntimeError(
                f"Tamper detected: stored approval_hash does not match payload in {args.id}."
            )
        if not recomputed.startswith(confirm):
            raise ValueError(
                f"Approval hash mismatch for {args.id}: expected prefix of {recomputed[:12]}."
            )

        domain = packet["domain"]
        action = packet["action"]
        payload = packet["payload"]

        scan_fields = [packet.get("note") or ""]
        if isinstance(payload, dict):
            for key in ("text", "subject", "to", "title"):
                if payload.get(key):
                    scan_fields.append(str(payload[key]))
        check_publish_safe_text(scan_fields, vault=vault if vault.is_dir() else None)

        if args.dry_run:
            preview = _execute_domain(domain, action, payload, vault, dry_run=True)
            result = {
                "packet_id": packet["packet_id"],
                "domain": domain,
                "action": action,
                "status": "staged",
                "authorized_by": approver,
                "published_by_seat": exec_seat,
                "approval_hash": recomputed,
                "preview": preview,
            }
            if args.json:
                print(json.dumps(result, indent=2, ensure_ascii=False))
            else:
                print(f"[DRY RUN] {domain}/{action} packet {packet['packet_id']} verified.")
                print(f"  Authorized by: {approver} | Hash: {recomputed[:12]}")
                print(f"  Auth ready: {preview.get('auth_ready')}")
                if preview.get("url"):
                    print(f"  Target: {preview.get('method', 'POST')} {preview['url']}")
            return 0

        try:
            receipt = _execute_domain(domain, action, payload, vault, dry_run=False)
        except TimeoutError as exc:
            packet["status"] = "uncertain_timeout"
            packet["last_error"] = str(exc)
            hzm_paths.atomic_write_json(pkt_path, packet)
            _append_audit_log(
                state_dir,
                {
                    "packet_id": packet["packet_id"],
                    "domain": domain,
                    "action": action,
                    "approval_hash": recomputed,
                    "staged_by_seat": packet["staged_by_seat"],
                    "published_by_seat": exec_seat,
                    "authorized_by": approver,
                    "outcome": "uncertain_timeout",
                    "error": str(exc),
                },
            )
            raise
        except Exception as exc:
            packet["last_error"] = str(exc)
            hzm_paths.atomic_write_json(pkt_path, packet)
            _append_audit_log(
                state_dir,
                {
                    "packet_id": packet["packet_id"],
                    "domain": domain,
                    "action": action,
                    "approval_hash": recomputed,
                    "staged_by_seat": packet["staged_by_seat"],
                    "published_by_seat": exec_seat,
                    "authorized_by": approver,
                    "outcome": "failed",
                    "error": str(exc),
                },
            )
            raise

        packet["status"] = "published"
        packet["authorized_by"] = approver
        packet["published_by_seat"] = exec_seat
        packet["published_utc"] = hzm_paths.utc_now_str()
        packet["remote_id"] = receipt.get("remote_id")
        packet["live_url"] = receipt.get("live_url")
        packet["last_error"] = None
        hzm_paths.atomic_write_json(pkt_path, packet)
        log_path = _append_audit_log(
            state_dir,
            {
                "packet_id": packet["packet_id"],
                "domain": domain,
                "action": action,
                "approval_hash": recomputed,
                "staged_by_seat": packet["staged_by_seat"],
                "published_by_seat": exec_seat,
                "authorized_by": approver,
                "outcome": "published",
                "remote_id": packet["remote_id"],
                "live_url": packet["live_url"],
            },
        )

    out = {**packet, "audit_log": str(log_path)}
    if args.json:
        print(json.dumps(out, indent=2, ensure_ascii=False))
    else:
        print(f"Published {domain}/{action} packet {packet['packet_id']}")
        print(f"  Authorized by: {approver} | Seat: {exec_seat}")
        print(f"  Live URL: {packet['live_url']}")
        print(f"  Audit log: {log_path}")
    return 0


def _execute_domain(
    domain: str,
    action: str,
    payload: dict[str, Any],
    vault: Path,
    *,
    dry_run: bool,
) -> dict[str, Any]:
    if domain == "x":
        return _dispatch_x(payload, vault, dry_run=dry_run)
    if domain == "github":
        return _dispatch_github(action, payload, dry_run=dry_run)
    if domain == "zenodo":
        return _dispatch_zenodo(payload, vault, dry_run=dry_run)
    if domain == "gmail":
        return _dispatch_gmail(action, payload, vault, dry_run=dry_run)
    if domain == "gdrive":
        return _dispatch_gdrive(payload, vault, dry_run=dry_run)
    raise RuntimeError(
        f"Domain {domain!r} does not have an automated publish driver yet; "
        "use `probe` to inspect its credentials."
    )


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="publish_gate.py",
        description="Unified multi-seat auth vault and human-approved upload broker.",
    )
    ap.add_argument("--root", default=None, help="Workspace root (default: HZM_ROOT or auto-discover).")
    ap.add_argument("--vault", default=None, help="Auth vault dir (default: HZM_AUTH_DIR or ~/.config/hzm-auth).")
    ap.add_argument("--state-dir", default=None, help="Audit log dir (default: ~/.local/state/hzm-publish).")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init-vault", help="Create locked auth vault + templates outside all git repos.")
    p_init.add_argument("--force-templates", action="store_true", help="Overwrite template/README files.")
    p_init.add_argument("--json", action="store_true")
    p_init.set_defaults(func=cmd_init_vault)

    p_xauth = sub.add_parser("x-auth", help="Interactively save & verify X OAuth 1.0a keys into locked vault.")
    p_xauth.add_argument("--from-file", default="", help="Read OAuth 1.0a keys from a JSON file instead of prompting.")
    p_xauth.add_argument("--skip-verify", action="store_true", help="Store keys without calling /2/users/me.")
    p_xauth.add_argument("--json", action="store_true")
    p_xauth.set_defaults(func=cmd_x_auth)

    p_gauth = sub.add_parser(
        "google-auth",
        help="Run localhost OAuth 2.0 + PKCE login to share Gmail & Drive access across all seats.",
    )
    p_gauth.add_argument("--client-secret-file", default="", help="Google Cloud Desktop OAuth client JSON file.")
    p_gauth.add_argument("--client-id", default="", help="Google OAuth Client ID (if not using JSON file).")
    p_gauth.add_argument("--scopes", default="", help="Comma-separated OAuth scopes (defaults to Gmail + Drive).")
    p_gauth.add_argument("--timeout", type=int, default=180, help="Seconds to wait for browser callback.")
    p_gauth.add_argument("--no-browser", action="store_true", help="Print auth URL without launching browser.")
    p_gauth.add_argument("--json", action="store_true")
    p_gauth.set_defaults(func=cmd_google_auth)

    p_probe = sub.add_parser("probe", help="Inspect readiness across every upload domain (no secrets printed).")
    p_probe.add_argument("--live", action="store_true", help="Verify network liveness of configured credentials.")
    p_probe.add_argument("--json", action="store_true")
    p_probe.set_defaults(func=cmd_probe)

    p_stage = sub.add_parser("stage", help="Stage an immutable upload packet for human approval.")
    p_stage.add_argument("--domain", required=True, choices=SUPPORTED_DOMAINS)
    p_stage.add_argument("--seat", required=True, help="Staging seat ID (e.g. neon, mira, claude).")
    p_stage.add_argument("--action", default="", help="Domain action (post, push, release, publish, draft, send, upload).")
    p_stage.add_argument("--text", default="", help="Post, release notes, or message text.")
    p_stage.add_argument("--text-file", default="", help="Read text from UTF-8 file.")
    p_stage.add_argument("--reply-to", default="", help="X numeric tweet ID to reply to.")
    p_stage.add_argument("--quote-tweet-id", default="", help="X numeric tweet ID to quote.")
    p_stage.add_argument("--long-post", action="store_true", help="Allow >280 weighted chars for X Premium.")
    p_stage.add_argument("--repo-path", default="", help="Git repository path for github push/release.")
    p_stage.add_argument("--remote", default="origin", help="Git remote (default: origin).")
    p_stage.add_argument("--branch", default="main", help="Git branch (default: main).")
    p_stage.add_argument("--tag", default="", help="Git tag for github release.")
    p_stage.add_argument("--title", default="", help="Release title for github release.")
    p_stage.add_argument("--deposition-id", default="", help="Zenodo deposition ID.")
    p_stage.add_argument("--sandbox", action="store_true", help="Use sandbox.zenodo.org.")
    p_stage.add_argument("--to", default="", help="Recipient email for gmail.")
    p_stage.add_argument("--subject", default="", help="Subject line for gmail.")
    p_stage.add_argument("--file-path", default="", help="Local file path for gdrive upload.")
    p_stage.add_argument("--folder-id", default="", help="Target Google Drive folder ID.")
    p_stage.add_argument("--note", default="", help="Short operator note for the staged packet.")
    p_stage.add_argument("--json", action="store_true")
    p_stage.set_defaults(func=cmd_stage)

    p_list = sub.add_parser("list", help="List staged, published, or cancelled upload packets.")
    p_list.add_argument(
        "--status",
        default="staged",
        choices=("staged", "published", "cancelled", "uncertain_timeout", "all"),
    )
    p_list.add_argument("--json", action="store_true")
    p_list.set_defaults(func=cmd_list)

    p_pub = sub.add_parser("publish", help="Execute a staged packet after explicit human approval.")
    p_pub.add_argument("--id", required=True, help="Staged packet ID.")
    p_pub.add_argument("--authorized-by", required=True, help="Approving human name (AI seat names rejected).")
    p_pub.add_argument("--confirm-hash", required=True, help="First >=8 hex chars of packet approval_hash.")
    p_pub.add_argument("--seat", default="", help="Executing seat ID recorded in audit receipt.")
    p_pub.add_argument("--dry-run", action="store_true", help="Validate gate and print redacted request preview.")
    p_pub.add_argument("--json", action="store_true")
    p_pub.set_defaults(func=cmd_publish)

    p_cancel = sub.add_parser("cancel", help="Cancel a staged packet so it cannot be published.")
    p_cancel.add_argument("--id", required=True, help="Staged packet ID.")
    p_cancel.add_argument("--reason", default="", help="Cancellation reason.")
    p_cancel.add_argument("--json", action="store_true")
    p_cancel.set_defaults(func=cmd_cancel)

    return ap


def main(argv: list[str] | None = None) -> int:
    hzm_paths.use_utf8_output()
    ap = build_parser()
    args = ap.parse_args(argv)
    try:
        return int(args.func(args))
    except (ValueError, TypeError, FileNotFoundError, RuntimeError, TimeoutError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
