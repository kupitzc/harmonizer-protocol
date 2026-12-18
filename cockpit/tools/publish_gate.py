#!/usr/bin/env python3
"""Multi-seat upload broker and unified auth pipeline for Human AI Cockpit.

Gives every collaborating seat (Neon, Mira, Claude, Codex, OpenCode, Aider, etc.)
uniform, fail-closed access to every configured publishing domain:
  - ``github``   Git push & GitHub Releases (`gh` CLI keyring + git)
  - ``zenodo``   Zenodo REST deposit publication
  - ``youtube``  YouTube Data API v3 resumable video upload (shares ``google.json``)
  - ``x``        Dual-mode: free 1-click Web Intent (``--mode intent``, $0) OR
                 headless X API v2 OAuth 1.0a HMAC-SHA1 (``x.json``)
  - ``facebook`` Dual-mode: Meta Graph API v22.0 Page posts (``facebook.json``, $0
                 in Dev Mode for Page admins) OR free share intent (``--mode intent``)
  - ``orcid``    Public ORCID v3.0 read/DOI-sync check + BibTeX export (pairs with
                 free Zenodo->ORCID auto-sync) OR institutional Member API write
  - ``gmail``    Gmail API v1 draft & send (shares ``google.json``)
  - ``gdrive``   Google Drive API v3 multipart upload (shares ``google.json``)
  - ``moltbook`` Local credential probe

Security invariants:
1. Single canonical secret vault outside all git checkouts and outside HZM_ROOT:
   default ``~/.config/hzm-auth/`` (overridable via ``HZM_AUTH_DIR``).
2. Two-phase human approval: any seat may ``probe`` domain readiness or ``stage``
   an immutable upload packet with a SHA-256 ``approval_hash``, but ``publish``
   fails closed without explicit ``--authorized-by <HumanName>`` (AI seat names
   rejected) and a matching ``--confirm-hash``.
3. Zero-dependency stdlib implementation (Python 3.11+): blocks HTTP 3xx redirects
   on authenticated requests, locks against duplicate double-posts, redacts all
   secrets from previews/errors/logs, and records append-only audit receipts.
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
SUPPORTED_DOMAINS = (
    "github",
    "zenodo",
    "youtube",
    "x",
    "facebook",
    "orcid",
    "gmail",
    "gdrive",
    "moltbook",
)
STAGEABLE_DOMAINS = (
    "github",
    "zenodo",
    "youtube",
    "x",
    "facebook",
    "orcid",
    "gmail",
    "gdrive",
)

PIN_ITERATIONS = 600_000


class UncertainPublishError(RuntimeError):
    """Raised when a mutating upload may have succeeded remotely (5xx, timeout, missing ID)."""

X_TWEETS_URL = "https://api.x.com/2/tweets"
X_USERS_ME_URL = "https://api.x.com/2/users/me"
X_INTENT_URL = "https://x.com/intent/tweet"
X_MAX_WEIGHTED_CHARS = 280
X_TCO_URL_WEIGHT = 23

FB_GRAPH_BASE = "https://graph.facebook.com/v22.0"
FB_SHARER_URL = "https://www.facebook.com/sharer/sharer.php"

ORCID_PUBLIC_BASE = "https://pub.orcid.org/v3.0"
ORCID_MEMBER_BASE = "https://api.orcid.org/v3.0"
ORCID_SANDBOX_PUBLIC = "https://pub.sandbox.orcid.org/v3.0"
ORCID_SANDBOX_MEMBER = "https://api.sandbox.orcid.org/v3.0"
ORCID_ID_RE = re.compile(r"^[0-9]{4}-[0-9]{4}-[0-9]{4}-[0-9]{3}[0-9X]$")

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://www.googleapis.com/oauth2/v2/userinfo"
YOUTUBE_UPLOAD_SCOPE = "https://www.googleapis.com/auth/youtube.upload"
YOUTUBE_READ_SCOPE = "https://www.googleapis.com/auth/youtube.readonly"
YOUTUBE_UPLOAD_URL = "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status"
YOUTUBE_CHANNELS_URL = "https://www.googleapis.com/youtube/v3/channels?part=snippet&mine=true"
YOUTUBE_PRIVACY_VALUES = ("private", "unlisted", "public")

DEFAULT_GOOGLE_SCOPES = (
    "openid",
    "email",
    "https://www.googleapis.com/auth/gmail.compose",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/drive.file",
)
DEFAULT_YOUTUBE_SCOPES = (
    YOUTUBE_UPLOAD_SCOPE,
    YOUTUBE_READ_SCOPE,
)

URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
TWEET_ID_RE = re.compile(r"^[0-9]{1,32}$")
PACKET_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{3,95}$")
HEX_PREFIX_RE = re.compile(r"^[0-9a-f]{8,64}$")
HUMAN_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9 .,'-]{1,63}$")
TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")
FB_PAGE_ID_RE = re.compile(r"^[0-9]{4,32}$")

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
        re.compile(r"\b(?:AKIA[0-9A-Z]{16}|xox[baprs]-[0-9A-Za-z-]{16,}|EAA[A-Za-z0-9]{30,})\b"),
        "cloud, social, or chat secret token",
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
        "Optional for headless X API v2 posting (requires developer.x.com credits). "
        "Free $0 browser posting works without this file via `stage --domain x --mode intent`."
    ),
}

GOOGLE_TEMPLATE: dict[str, str] = {
    "client_id": "",
    "client_secret": "",
    "refresh_token": "",
    "account": "",
    "_note": (
        "Never commit to git. Run `publish_gate.py google-auth` (or `--reuse-client`) "
        "to share Gmail, Google Drive, and YouTube upload access across all seats."
    ),
}

FACEBOOK_TEMPLATE: dict[str, str] = {
    "page_id": "",
    "page_name": "",
    "page_access_token": "",
    "_note": (
        "Never commit to git. Run `publish_gate.py fb-auth` for Facebook Page API posting. "
        "Note: Meta Development Mode posts are only visible to App Admins/Testers (switch app to "
        "Live mode for public visibility). Personal walls use `--mode intent` ($0 browser share)."
    ),
}

ORCID_TEMPLATE: dict[str, str] = {
    "orcid_id": "",
    "member_access_token": "",
    "_note": (
        "Run `publish_gate.py orcid-config --orcid-id 0000-000X-XXXX-XXXX`. "
        "Public ORCID API is read-only; link ORCID inside Zenodo Account Settings for free automatic DOI sync."
    ),
}

VAULT_README = """\
Harmonizer Unified Auth Vault (hzm-auth)
========================================

This directory lives OUTSIDE all git repositories and OUTSIDE HZM_ROOT.
Every collaborating seat on this machine reads credentials through
`publish_gate.py` without duplicating secrets into repos or chat logs.

1. Google Workspace (Gmail + Drive -> `google.json`) & YouTube (`youtube.json`)
   - Google blocks requesting YouTube scopes together with Drive/Gmail scopes
     in one consent flow (because YouTube picks a Channel/Brand Account).
   - Run `publish_gate.py google-auth` for Gmail + Drive, then run
     `publish_gate.py youtube-auth` (reuses the same Client ID & Secret from
     `google.json` automatically).
   - IMPORTANT: Google expires refresh tokens after 7 days while an OAuth app
     is in "Testing" mode. Click "Publish App" on Google Auth Platform ->
     Audience to prevent 7-day token expiry.

2. X (Twitter) (`x.json` optional)
   - Free $0 posting works without keys via `--mode intent` (1-click pre-filled
     browser composer).
   - For headless API posting (requires X API pay-per-use credits), run
     `publish_gate.py x-auth`.

3. Facebook (`facebook.json` optional)
   - Facebook Page API posting (`publish_gate.py fb-auth`): note that posts
     made while a Meta App is in Development Mode are ONLY visible to App
     Admins/Testers until the app is switched to Live Mode.
   - Personal Facebook walls are blocked by Meta API; use `--mode intent` ($0).

4. Optional Human Approval PIN (`approval_pin.json`)
   - Run `publish_gate.py set-approval-pin` to seal live `publish` calls behind
     a hidden human-typed PIN (PBKDF2-HMAC-SHA256) so an unattended seat cannot
     self-approve with `--authorized-by`.

5. ORCID (`orcid.json`)
   - Run `publish_gate.py orcid-config --orcid-id 0000-000X-XXXX-XXXX`.
   - Link ORCID in Zenodo (https://zenodo.org/account/settings/linkedaccounts/)
     so Zenodo's institutional Member integration auto-pushes every DOI to your
     ORCID record for free.

6. GitHub & Zenodo
   - GitHub uses `gh auth login` (OS keyring) + Git Credential Manager.
   - Zenodo uses `zenodo.json` here or `~/.config/zenodo/token`.

7. Optional private leak blocklist (`blocklist.txt`)
   - One case-insensitive literal substring per line (`#` comments ignored).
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


def _restrict_permissions(path: Path, *, is_dir: bool, strict: bool = False) -> dict[str, Any]:
    if os.name == "nt":
        user = os.environ.get("USERNAME") or ""
        if not user:
            if strict:
                raise RuntimeError(f"Refusing to leave {path} unlocked: USERNAME env var is unset.")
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
            ok = proc.returncode == 0
            detail = "owner-only NTFS ACL applied" if ok else (proc.stderr.strip() or proc.stdout.strip())
            if strict and not ok:
                raise RuntimeError(f"Failed to lock NTFS permissions on {path}: {detail}")
            return {"applied": ok, "detail": detail}
        except (OSError, subprocess.TimeoutExpired) as exc:
            if strict:
                raise RuntimeError(f"Failed to lock NTFS permissions on {path}: {exc}") from None
            return {"applied": False, "detail": str(exc)}
    try:
        mode = stat.S_IRWXU if is_dir else (stat.S_IRUSR | stat.S_IWUSR)
        os.chmod(path, mode)
        return {"applied": True, "detail": oct(mode)}
    except (OSError, subprocess.TimeoutExpired) as exc:
        if strict:
            raise RuntimeError(f"Failed to chmod {path}: {exc}") from None
        return {"applied": False, "detail": str(exc)}


def _write_locked_vault_json(vault: Path, filename: str, payload: dict[str, Any]) -> Path:
    vault.mkdir(parents=True, exist_ok=True)
    _restrict_permissions(vault, is_dir=True, strict=True)
    dest = vault / filename
    if dest.is_symlink():
        raise ValueError(f"Refusing symlink inside vault: {dest}")
    hzm_paths.atomic_write_json(dest, payload)
    _restrict_permissions(dest, is_dir=False, strict=True)
    return dest


def _sha256_file(path: Path) -> tuple[str, int]:
    h = hashlib.sha256()
    total = 0
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(65536)
            if not chunk:
                break
            h.update(chunk)
            total += len(chunk)
    return h.hexdigest(), total


def _git_head_sha(repo_path: Path) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo_path), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        raise RuntimeError(f"Unable to resolve git HEAD in {repo_path}: {proc.stderr.strip()[:200]}")
    return proc.stdout.strip()


def _hash_approval_pin(pin: str, salt_hex: str, iterations: int = PIN_ITERATIONS) -> str:
    dk = hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), bytes.fromhex(salt_hex), iterations)
    return dk.hex()


def _has_approval_pin(vault: Path) -> bool:
    pin_file = vault / "approval_pin.json"
    return pin_file.is_file() and not pin_file.is_symlink()


def _verify_approval_pin(vault: Path, *, pin_override: str | None = None) -> None:
    pin_file = vault / "approval_pin.json"
    if not pin_file.is_file():
        return
    data = _load_json_dict(pin_file)
    salt = str(data.get("salt") or "")
    expected = str(data.get("digest") or "")
    iters = int(data.get("iterations") or PIN_ITERATIONS)
    if not salt or not expected:
        raise RuntimeError(f"Corrupt approval_pin.json in {vault}")
    if pin_override is not None:
        supplied = pin_override
    else:
        fd_env = os.environ.get("HZM_APPROVAL_PIN_FD", "").strip()
        if fd_env:
            with os.fdopen(int(fd_env), "r", encoding="utf-8", closefd=False) as handle:
                supplied = handle.readline().strip()
        elif sys.stdin.isatty():
            supplied = getpass.getpass("Human approval PIN (sealed vault): ").strip()
        else:
            raise RuntimeError(
                "Vault is sealed with a human approval PIN (approval_pin.json); "
                "run `publish` from an interactive human terminal."
            )
    actual = _hash_approval_pin(supplied, salt, iters)
    if not hmac.compare_digest(actual, expected):
        raise ValueError("Invalid human approval PIN; refusing publish.")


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


def validate_orcid_id(raw: str) -> str:
    cleaned = raw.strip().upper().removeprefix("HTTPS://ORCID.ORG/").removeprefix("HTTP://ORCID.ORG/")
    if not ORCID_ID_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid ORCID iD format (expected 0000-000X-XXXX-XXXX): {raw!r}")
    digits = cleaned.replace("-", "")
    total = 0
    for ch in digits[:-1]:
        total = (total + int(ch)) * 2
    rem = total % 11
    res = (12 - rem) % 11
    expected = "X" if res == 10 else str(res)
    if digits[-1] != expected:
        raise ValueError(f"Invalid ORCID iD ISO 7064 checksum in {cleaned!r}")
    return cleaned


def _x_char_weight(ch: str) -> int:
    """Return X twitter-text v3 character weight (1 for Latin/ASCII, 2 for emoji/CJK/high Unicode)."""
    cp = ord(ch)
    if (
        cp <= 0x10FF
        or 0x2000 <= cp <= 0x200D
        or 0x2010 <= cp <= 0x201F
        or 0x2032 <= cp <= 0x2037
    ):
        return 1
    return 2


def x_weighted_length(text: str) -> int:
    """Compute X post weighted length (URLs = 23, Latin = 1, emoji/CJK = 2)."""
    total = 0
    pos = 0
    for match in URL_RE.finditer(text):
        total += sum(_x_char_weight(ch) for ch in text[pos : match.start()])
        total += X_TCO_URL_WEIGHT
        pos = match.end()
    total += sum(_x_char_weight(ch) for ch in text[pos:])
    return total


def build_x_intent_url(text: str, reply_to: str | None = None) -> str:
    params: dict[str, str] = {"text": text}
    if reply_to:
        params["in_reply_to"] = reply_to
    return f"{X_INTENT_URL}?{urllib.parse.urlencode(params)}"


def build_fb_intent_url(text: str, link: str | None = None) -> str:
    params: dict[str, str] = {}
    if link:
        params["u"] = link
    if text:
        params["quote"] = text
    if not params:
        return "https://www.facebook.com/"
    return f"{FB_SHARER_URL}?{urllib.parse.urlencode(params)}"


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


def _load_google_creds(vault: Path) -> tuple[dict[str, Any], str]:
    vault_file = vault / "google.json"
    if vault_file.is_file():
        data = _load_json_dict(vault_file)
        scopes_raw = data.get("scopes")
        scopes = [str(s) for s in scopes_raw] if isinstance(scopes_raw, list) else []
        creds: dict[str, Any] = {
            "client_id": str(data.get("client_id") or "").strip(),
            "client_secret": str(data.get("client_secret") or "").strip(),
            "refresh_token": str(data.get("refresh_token") or "").strip(),
            "account": str(data.get("account") or "").strip(),
            "scopes": scopes,
        }
        if creds["client_id"] and creds["client_secret"] and creds["refresh_token"]:
            return creds, str(vault_file)
    return {}, ""


def _load_youtube_creds(vault: Path) -> tuple[dict[str, Any], str]:
    yt_file = vault / "youtube.json"
    if yt_file.is_file():
        data = _load_json_dict(yt_file)
        scopes_raw = data.get("scopes")
        scopes = [str(s) for s in scopes_raw] if isinstance(scopes_raw, list) else []
        creds: dict[str, Any] = {
            "client_id": str(data.get("client_id") or "").strip(),
            "client_secret": str(data.get("client_secret") or "").strip(),
            "refresh_token": str(data.get("refresh_token") or "").strip(),
            "channel": str(data.get("channel") or "").strip(),
            "scopes": scopes,
        }
        if creds["client_id"] and creds["client_secret"] and creds["refresh_token"]:
            return creds, str(yt_file)
    # Fallback if operator explicitly stored youtube.upload inside google.json
    g_creds, g_src = _load_google_creds(vault)
    if g_creds and YOUTUBE_UPLOAD_SCOPE in g_creds.get("scopes", []):
        return g_creds, g_src
    return {}, ""


def _load_facebook_creds(vault: Path) -> tuple[dict[str, str], str]:
    vault_file = vault / "facebook.json"
    if vault_file.is_file():
        data = _load_json_dict(vault_file)
        page_id = str(data.get("page_id") or "").strip()
        token = str(data.get("page_access_token") or "").strip()
        if page_id and token:
            return {
                "page_id": page_id,
                "page_name": str(data.get("page_name") or "").strip(),
                "page_access_token": token,
            }, str(vault_file)
    env_pid = os.environ.get("FB_PAGE_ID", "").strip()
    env_tok = os.environ.get("FB_PAGE_ACCESS_TOKEN", "").strip()
    if env_pid and env_tok:
        return {"page_id": env_pid, "page_name": "", "page_access_token": env_tok}, "env:FB_PAGE_ID+FB_PAGE_ACCESS_TOKEN"
    return {}, ""


def _load_orcid_config(vault: Path) -> tuple[dict[str, Any], str]:
    vault_file = vault / "orcid.json"
    if vault_file.is_file():
        data = _load_json_dict(vault_file)
        oid = str(data.get("orcid_id") or "").strip()
        if oid:
            return {
                "orcid_id": oid,
                "member_access_token": str(data.get("member_access_token") or "").strip(),
                "sandbox": bool(data.get("sandbox", False)),
            }, str(vault_file)
    env_oid = os.environ.get("ORCID_ID", "").strip()
    if env_oid:
        return {
            "orcid_id": env_oid,
            "member_access_token": os.environ.get("ORCID_MEMBER_TOKEN", "").strip(),
            "sandbox": False,
        }, "env:ORCID_ID"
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
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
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
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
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
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"ok": False, "detail": redact_secrets(str(exc), secret_values)}
    user = parsed.get("data") or {}
    handle = str(user.get("username") or "").strip()
    return {"ok": bool(handle), "handle": f"@{handle}" if handle else "", "user_id": str(user.get("id") or "")}


def _verify_zenodo_live(token: str, timeout_sec: int = 25) -> dict[str, Any]:
    url = "https://zenodo.org/api/deposit/depositions?size=1&page=1"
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
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"ok": False, "detail": f"Zenodo slow/unreachable: {redact_secrets(str(exc), [token])}"}


def _verify_facebook_live(creds: dict[str, str], timeout_sec: int = 20) -> dict[str, Any]:
    url = f"{FB_GRAPH_BASE}/{urllib.parse.quote(creds['page_id'], safe='')}?fields=id,name"
    req = urllib.request.Request(
        url,
        method="GET",
        headers={"Authorization": f"Bearer {creds['page_access_token']}", "Accept": "application/json"},
    )
    try:
        with _http_opener().open(req, timeout=timeout_sec) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        return {"ok": True, "detail": f"Page '{data.get('name', creds['page_id'])}'"}
    except urllib.error.HTTPError as exc:
        err = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
        return {"ok": False, "detail": f"HTTP {exc.code}: {redact_secrets(err[:160], [creds['page_access_token']])}"}
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"ok": False, "detail": redact_secrets(str(exc), [creds["page_access_token"]])}


def _fetch_orcid_works(orcid_id: str, *, sandbox: bool = False, timeout_sec: int = 20) -> dict[str, Any]:
    base = ORCID_SANDBOX_PUBLIC if sandbox else ORCID_PUBLIC_BASE
    url = f"{base}/{orcid_id}/works"
    req = urllib.request.Request(
        url,
        method="GET",
        headers={"Accept": "application/json", "User-Agent": "harmonizer-publish-gate/1.0"},
    )
    with _http_opener().open(req, timeout=timeout_sec) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    groups = data.get("group") if isinstance(data, dict) else []
    dois: set[str] = set()
    if isinstance(groups, list):
        for grp in groups:
            ext = (grp.get("external-ids") or {}).get("external-id") if isinstance(grp, dict) else []
            if isinstance(ext, list):
                for item in ext:
                    if isinstance(item, dict) and str(item.get("external-id-type") or "").lower() == "doi":
                        val = str(item.get("external-id-value") or "").strip().lower()
                        if val:
                            dois.add(val)
    return {"count": len(groups) if isinstance(groups, list) else 0, "dois": sorted(dois)}


def _verify_youtube_live(access_token: str, timeout_sec: int = 20) -> dict[str, Any]:
    req = urllib.request.Request(
        YOUTUBE_CHANNELS_URL,
        method="GET",
        headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
    )
    try:
        with _http_opener().open(req, timeout=timeout_sec) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        items = data.get("items") if isinstance(data, dict) else []
        if isinstance(items, list) and items:
            title = str((items[0].get("snippet") or {}).get("title") or items[0].get("id") or "")
            return {"ok": True, "detail": f"Channel '{title}'"}
        return {"ok": True, "detail": "OAuth valid (no YouTube channel created yet on account)"}
    except urllib.error.HTTPError as exc:
        err = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
        return {"ok": False, "detail": f"HTTP {exc.code}: {redact_secrets(err[:180], [access_token])}"}
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"ok": False, "detail": redact_secrets(str(exc), [access_token])}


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

    g_creds, g_src = _load_google_creds(vault)
    g_live: dict[str, Any] | None = None
    if live and g_creds:
        try:
            _google_refresh_access_token(g_creds, timeout_sec=15)
            g_live = {"ok": True, "detail": "OAuth2 refresh succeeded"}
        except (RuntimeError, OSError, ValueError) as exc:
            g_live = {"ok": False, "detail": str(exc)}

    # YouTube (separate OAuth token in youtube.json because Google forbids combining Drive + YouTube scopes)
    yt_creds, yt_src = _load_youtube_creds(vault)
    has_yt = bool(yt_creds and YOUTUBE_UPLOAD_SCOPE in yt_creds.get("scopes", []))
    yt_row: dict[str, Any] = {
        "domain": "youtube",
        "status": "ready" if has_yt else "missing_auth",
        "shared_across_seats": has_yt,
        "auth_source": (
            f"{yt_src} ({yt_creds['channel']})"
            if has_yt and yt_creds.get("channel")
            else yt_src
            if has_yt
            else ""
        ),
        "setup_hint": (
            ""
            if has_yt
            else (
                "Enable YouTube Data API v3, then run `publish_gate.py youtube-auth` "
                "(automatically reuses Client ID/Secret from google.json)."
                if g_creds
                else "Enable YouTube Data API v3, then run `publish_gate.py youtube-auth`."
            )
        ),
    }
    if live and has_yt:
        try:
            yt_tok = _google_refresh_access_token(yt_creds, timeout_sec=15)
            yt_row["live_check"] = _verify_youtube_live(yt_tok)
        except (RuntimeError, OSError, ValueError) as exc:
            yt_row["live_check"] = {"ok": False, "detail": str(exc)}
    domains.append(yt_row)

    # X (Twitter) — always ready in free $0 browser intent mode; API optional
    x_creds, x_src = _load_x_creds(vault)
    x_row: dict[str, Any] = {
        "domain": "x",
        "status": "ready" if x_creds else "intent_only",
        "shared_across_seats": True,
        "auth_source": f"{x_src} ({x_creds['mode']})" if x_creds else "free $0 Web Intent (--mode intent)",
        "setup_hint": ""
        if x_creds
        else (
            "Free $0 1-click browser posting works now via `--mode intent`. "
            "For headless API posting (paid X credits), run `publish_gate.py x-auth`."
        ),
    }
    if live and x_creds:
        x_row["live_check"] = _verify_x_live(x_creds)
    domains.append(x_row)

    # Facebook — Graph API Page posts ($0 in Dev Mode) OR free share intent
    fb_creds, fb_src = _load_facebook_creds(vault)
    fb_row: dict[str, Any] = {
        "domain": "facebook",
        "status": "ready" if fb_creds else "intent_only",
        "shared_across_seats": True,
        "auth_source": (
            f"{fb_src} (Page {fb_creds['page_name'] or fb_creds['page_id']})"
            if fb_creds
            else "free $0 Web Share Intent (--mode intent)"
        ),
        "setup_hint": ""
        if fb_creds
        else (
            "Free browser share links work now via `--mode intent`. For headless Facebook Page API posting "
            "($0 in Meta Dev Mode), run `publish_gate.py fb-auth`."
        ),
    }
    if live and fb_creds:
        fb_row["live_check"] = _verify_facebook_live(fb_creds)
    domains.append(fb_row)

    # ORCID — public read/DOI diff + Zenodo Member auto-sync (or optional Member token)
    orc, orc_src = _load_orcid_config(vault)
    has_member = bool(orc.get("member_access_token"))
    orc_row: dict[str, Any] = {
        "domain": "orcid",
        "status": "ready" if has_member else "public_sync" if orc else "missing_auth",
        "shared_across_seats": bool(orc),
        "auth_source": (
            f"{orc_src} ({orc['orcid_id']}, {'member_api' if has_member else 'public_read+zenodo_sync'})"
            if orc
            else ""
        ),
        "setup_hint": (
            ""
            if has_member
            else (
                "Public ORCID API is read-only; link ORCID in Zenodo Account Settings "
                "(https://zenodo.org/account/settings/linkedaccounts/) for free automatic DOI sync, "
                "or use `publish --domain orcid` to export BibTeX."
                if orc
                else (
                    "Run `publish_gate.py orcid-config --orcid-id 0000-000X-XXXX-XXXX` and link ORCID "
                    "in Zenodo Account Settings for automatic $0 DOI sync."
                )
            )
        ),
    }
    if live and orc:
        try:
            works = _fetch_orcid_works(orc["orcid_id"], sandbox=bool(orc.get("sandbox")))
            orc_row["live_check"] = {"ok": True, "detail": f"{works['count']} public work(s), {len(works['dois'])} DOI(s)"}
        except (urllib.error.URLError, OSError, ValueError) as exc:
            orc_row["live_check"] = {"ok": False, "detail": str(exc)[:180]}
    domains.append(orc_row)

    # Gmail & Drive (share google.json or fall back to host plugin CLI)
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
                        f"Host-plugin seats only; run `publish_gate.py google-auth` "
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
                    "setup_hint": f"Run `publish_gate.py google-auth` to create {vault / 'google.json'}.",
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
        "approval_mode": "pin_sealed" if _has_approval_pin(vault) else "cooperative_hash",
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
    force_intent: bool = False,
    open_browser: bool = False,
    timeout_sec: int = 30,
) -> dict[str, Any]:
    creds, src = _load_x_creds(vault)
    mode = "intent" if force_intent else str(payload.get("delivery_mode") or "auto")
    if mode == "auto":
        mode = "api" if creds else "intent"

    if mode == "intent":
        intent_url = build_x_intent_url(str(payload["text"]), reply_to=payload.get("reply_to"))
        if dry_run:
            return {
                "dry_run": True,
                "auth_ready": True,
                "delivery": "web_intent",
                "cost_usd": 0.0,
                "intent_url": intent_url,
            }
        if open_browser:
            webbrowser.open(intent_url)
        return {
            "dry_run": False,
            "delivery": "web_intent",
            "remote_id": "web_intent",
            "live_url": intent_url,
        }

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
                "setup_hint": "Pass --intent for $0 browser posting, or run `publish_gate.py x-auth`.",
            }
        raise RuntimeError(
            f"Missing X API credentials in {vault / 'x.json'}. "
            "Pass --intent on publish for free $0 browser posting, or run `publish_gate.py x-auth`."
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
        if 500 <= exc.code < 600:
            raise UncertainPublishError(
                f"X API HTTP {exc.code} (post may have succeeded; verify live timeline before retrying): {safe_err}"
            ) from None
        raise RuntimeError(f"X API HTTP {exc.code}: {safe_err}") from None
    except (TimeoutError, OSError) as exc:
        safe_err = redact_secrets(str(exc), secret_values)
        raise UncertainPublishError(
            f"X API transport error (verify live timeline before retrying): {safe_err}"
        ) from None

    try:
        parsed = json.loads(resp_body)
    except ValueError:
        raise UncertainPublishError(
            f"X API HTTP {status_code} returned unparseable body (verify live timeline): {resp_body[:200]}"
        ) from None
    tweet_id = str((parsed.get("data") or {}).get("id") or "").strip()
    if not tweet_id:
        raise UncertainPublishError(
            f"X API HTTP {status_code} returned no tweet id (verify live timeline before retrying): {resp_body[:300]}"
        )
    return {
        "dry_run": False,
        "delivery": "api",
        "http_status": status_code,
        "remote_id": tweet_id,
        "live_url": f"https://x.com/i/web/status/{tweet_id}",
    }


def _dispatch_facebook(
    payload: dict[str, Any],
    vault: Path,
    *,
    dry_run: bool,
    force_intent: bool = False,
    open_browser: bool = False,
    timeout_sec: int = 30,
) -> dict[str, Any]:
    creds, src = _load_facebook_creds(vault)
    mode = "intent" if force_intent else str(payload.get("delivery_mode") or "auto")
    if mode == "auto":
        mode = "api" if creds else "intent"

    if mode == "intent":
        intent_url = build_fb_intent_url(str(payload.get("text") or ""), link=payload.get("link"))
        if dry_run:
            return {
                "dry_run": True,
                "auth_ready": True,
                "delivery": "web_intent",
                "cost_usd": 0.0,
                "intent_url": intent_url,
            }
        if open_browser:
            webbrowser.open(intent_url)
        return {
            "dry_run": False,
            "delivery": "web_intent",
            "remote_id": "web_intent",
            "live_url": intent_url,
        }

    if not creds:
        if dry_run:
            return {
                "dry_run": True,
                "auth_ready": False,
                "method": "POST",
                "url": f"{FB_GRAPH_BASE}/<page_id>/feed",
                "setup_hint": "Pass --intent for $0 browser share, or run `publish_gate.py fb-auth` for Page API.",
            }
        raise RuntimeError(
            f"Missing Facebook Page token in {vault / 'facebook.json'}. "
            "Pass --intent for free $0 browser share, or run `publish_gate.py fb-auth`."
        )

    url = f"{FB_GRAPH_BASE}/{urllib.parse.quote(creds['page_id'], safe='')}/feed"
    form_fields: dict[str, str] = {"message": str(payload.get("text") or "")}
    if payload.get("link"):
        form_fields["link"] = str(payload["link"])
    if dry_run:
        return {
            "dry_run": True,
            "auth_ready": True,
            "auth_source": src,
            "method": "POST",
            "url": url,
            "auth_header": "Bearer <redacted>",
            "fields": form_fields,
        }

    req = urllib.request.Request(
        url,
        data=urllib.parse.urlencode(form_fields).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {creds['page_access_token']}",
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        },
    )
    try:
        with _http_opener().open(req, timeout=timeout_sec) as resp:
            parsed = json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        err = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
        safe = redact_secrets(err[:500], [creds["page_access_token"]])
        if 500 <= exc.code < 600:
            raise UncertainPublishError(
                f"Facebook Graph API HTTP {exc.code} (verify Page before retrying): {safe}"
            ) from None
        raise RuntimeError(f"Facebook Graph API HTTP {exc.code}: {safe}") from None
    except (TimeoutError, OSError) as exc:
        raise UncertainPublishError(
            f"Facebook transport error (verify Page before retrying): {redact_secrets(str(exc), [creds['page_access_token']])}"
        ) from None
    post_id = str(parsed.get("id") or "").strip()
    if not post_id:
        raise UncertainPublishError(
            f"Facebook API returned no post id (verify Page before retrying): {str(parsed)[:300]}"
        )
    return {
        "dry_run": False,
        "delivery": "api",
        "remote_id": post_id,
        "live_url": f"https://www.facebook.com/{post_id}",
    }


def _dispatch_youtube(
    payload: dict[str, Any],
    vault: Path,
    *,
    dry_run: bool,
    timeout_sec: int = 300,
) -> dict[str, Any]:
    creds, src = _load_youtube_creds(vault)
    video_path = Path(str(payload["file_path"])).expanduser().resolve()
    if not video_path.is_file():
        raise RuntimeError(f"Video file not found: {video_path}")
    cur_sha, cur_size = _sha256_file(video_path)
    if payload.get("file_sha256") and cur_sha != payload["file_sha256"]:
        raise RuntimeError(
            f"Video file bytes changed since staging ({video_path.name}); re-stage before publishing."
        )
    if payload.get("file_size") is not None and cur_size != int(payload["file_size"]):
        raise RuntimeError(
            f"Video file size changed since staging ({video_path.name}); re-stage before publishing."
        )
    has_scope = bool(creds and YOUTUBE_UPLOAD_SCOPE in creds.get("scopes", []))
    metadata = {
        "snippet": {
            "title": str(payload["title"]),
            "description": str(payload.get("text") or ""),
            "tags": list(payload.get("tags") or []),
            "categoryId": str(payload.get("category_id") or "28"),
        },
        "status": {
            "privacyStatus": str(payload.get("privacy") or "unlisted"),
            "selfDeclaredMadeForKids": bool(payload.get("made_for_kids", False)),
        },
    }
    if dry_run:
        return {
            "dry_run": True,
            "auth_ready": has_scope,
            "auth_source": src,
            "method": "POST (resumable)",
            "url": YOUTUBE_UPLOAD_URL,
            "file_name": video_path.name,
            "file_bytes": video_path.stat().st_size,
            "metadata": metadata,
            "setup_hint": "" if has_scope else "Enable YouTube Data API v3 and run `publish_gate.py youtube-auth`.",
        }
    if not has_scope:
        raise RuntimeError(
            "YouTube upload requires youtube.json with youtube.upload scope. "
            "Enable YouTube Data API v3 in Google Cloud Console, then run `publish_gate.py youtube-auth`."
        )
    access_token = _google_refresh_access_token(creds, timeout_sec=20)
    mime = mimetypes.guess_type(video_path.name)[0] or "video/mp4"
    video_bytes = video_path.read_bytes()
    init_req = urllib.request.Request(
        YOUTUBE_UPLOAD_URL,
        data=json.dumps(metadata, ensure_ascii=False).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Type": mime,
            "X-Upload-Content-Length": str(len(video_bytes)),
        },
    )
    try:
        with _http_opener().open(init_req, timeout=30) as init_resp:
            upload_url = str(init_resp.headers.get("Location") or "").strip()
    except urllib.error.HTTPError as exc:
        err = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
        raise RuntimeError(f"YouTube upload init HTTP {exc.code}: {redact_secrets(err[:500], [access_token])}") from None
    parsed_up = urllib.parse.urlsplit(upload_url)
    if parsed_up.scheme != "https" or not (parsed_up.hostname or "").endswith(".googleapis.com"):
        raise RuntimeError("YouTube resumable upload returned an unexpected non-Google Location URL.")

    put_req = urllib.request.Request(
        upload_url,
        data=video_bytes,
        method="PUT",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": mime,
            "Content-Length": str(len(video_bytes)),
        },
    )
    try:
        with _http_opener().open(put_req, timeout=timeout_sec) as put_resp:
            parsed = json.loads(put_resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        err = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
        safe = redact_secrets(err[:500], [access_token])
        if 500 <= exc.code < 600:
            raise UncertainPublishError(
                f"YouTube upload PUT HTTP {exc.code} (check YouTube Studio before retrying): {safe}"
            ) from None
        raise RuntimeError(f"YouTube upload PUT HTTP {exc.code}: {safe}") from None
    except (TimeoutError, OSError) as exc:
        raise UncertainPublishError(
            f"YouTube upload transport error (check YouTube Studio before retrying): "
            f"{redact_secrets(str(exc), [access_token])}"
        ) from None
    vid = str(parsed.get("id") or "").strip()
    if not vid:
        raise UncertainPublishError(
            f"YouTube upload returned no video id (check YouTube Studio): {str(parsed)[:300]}"
        )
    actual_privacy = str((parsed.get("status") or {}).get("privacyStatus") or "unknown")
    return {
        "dry_run": False,
        "delivery": "api",
        "remote_id": vid,
        "live_url": f"https://youtu.be/{vid}",
        "requested_privacy": str(payload.get("privacy") or "unlisted"),
        "actual_privacy": actual_privacy,
    }


def _build_orcid_bibtex(payload: dict[str, Any]) -> str:
    doi = str(payload.get("doi") or "").strip()
    title = str(payload.get("title") or "Untitled").strip()
    year = str(payload.get("year") or time.strftime("%Y")).strip()
    url = str(payload.get("url") or (f"https://doi.org/{doi}" if doi else "")).strip()
    author = str(payload.get("author") or "").strip()
    cite_key = re.sub(r"[^a-zA-Z0-9]+", "_", f"{year}_{title[:24]}").strip("_").lower() or "work"
    lines = [f"@misc{{{cite_key},", f"  title = {{{title}}},", f"  year = {{{year}}},"]
    if author:
        lines.append(f"  author = {{{author}}},")
    if doi:
        lines.append(f"  doi = {{{doi}}},")
    if url:
        lines.append(f"  url = {{{url}}},")
    lines.append("}\n")
    return "\n".join(lines)


def _dispatch_orcid(
    action: str,
    payload: dict[str, Any],
    vault: Path,
    queue_dir: Path,
    packet_id: str,
    *,
    dry_run: bool,
    timeout_sec: int = 25,
) -> dict[str, Any]:
    orc, src = _load_orcid_config(vault)
    if not orc:
        if dry_run:
            return {
                "dry_run": True,
                "auth_ready": False,
                "setup_hint": "Run `publish_gate.py orcid-config --orcid-id 0000-000X-XXXX-XXXX`.",
            }
        raise RuntimeError(
            "Missing ORCID configuration. Run `publish_gate.py orcid-config --orcid-id 0000-000X-XXXX-XXXX`."
        )
    orcid_id = orc["orcid_id"]
    sandbox = bool(orc.get("sandbox"))
    member_token = orc.get("member_access_token") or ""
    doi = str(payload.get("doi") or "").strip()

    if member_token and action == "work":
        base = ORCID_SANDBOX_MEMBER if sandbox else ORCID_MEMBER_BASE
        url = f"{base}/{orcid_id}/work"
        work_body: dict[str, Any] = {
            "title": {"title": {"value": str(payload["title"])}},
            "type": str(payload.get("work_type") or "preprint"),
            "publication-date": {"year": {"value": str(payload.get("year") or time.strftime("%Y"))}},
        }
        if doi:
            work_body["external-ids"] = {
                "external-id": [
                    {
                        "external-id-type": "doi",
                        "external-id-value": doi,
                        "external-id-url": {"value": f"https://doi.org/{doi}"},
                        "external-id-relationship": "self",
                    }
                ]
            }
        if dry_run:
            return {
                "dry_run": True,
                "auth_ready": True,
                "auth_source": src,
                "method": "POST",
                "url": url,
                "auth_header": "Bearer <redacted>",
                "body": work_body,
            }
        req = urllib.request.Request(
            url,
            data=json.dumps(work_body, ensure_ascii=False).encode("utf-8"),
            method="POST",
            headers={
                "Authorization": f"Bearer {member_token}",
                "Content-Type": "application/vnd.orcid+json",
                "Accept": "application/json",
            },
        )
        try:
            with _http_opener().open(req, timeout=timeout_sec) as resp:
                loc = str(resp.headers.get("Location") or "")
                put_code = loc.rstrip("/").split("/")[-1] if loc else "created"
        except urllib.error.HTTPError as exc:
            err = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
            safe = redact_secrets(err[:400], [member_token])
            if 500 <= exc.code < 600:
                raise UncertainPublishError(f"ORCID Member API HTTP {exc.code}: {safe}") from None
            raise RuntimeError(f"ORCID Member API HTTP {exc.code}: {safe}") from None
        except (TimeoutError, OSError) as exc:
            raise UncertainPublishError(
                f"ORCID Member API transport error: {redact_secrets(str(exc), [member_token])}"
            ) from None
        return {
            "dry_run": False,
            "delivery": "member_api",
            "remote_id": put_code,
            "live_url": f"https://orcid.org/{orcid_id}",
        }

    # Personal researcher free path: check live ORCID public works for Zenodo auto-sync + export BibTeX
    bibtex = _build_orcid_bibtex(payload)
    bib_path = queue_dir / f"{packet_id}.bib"
    if dry_run:
        return {
            "dry_run": True,
            "auth_ready": True,
            "delivery": "public_sync_bibtex",
            "orcid_id": orcid_id,
            "bibtex_path": str(bib_path),
            "note": (
                "ORCID Public API is read-only; live publish checks if Zenodo already synced this DOI "
                "and exports ready-to-import BibTeX if not."
            ),
        }
    already_synced = False
    if doi:
        try:
            works = _fetch_orcid_works(orcid_id, sandbox=sandbox, timeout_sec=timeout_sec)
            already_synced = doi.lower() in set(works["dois"])
        except (urllib.error.URLError, OSError, ValueError):
            already_synced = False
    if already_synced:
        return {
            "dry_run": False,
            "delivery": "already_synced_via_zenodo",
            "remote_id": doi,
            "live_url": f"https://orcid.org/{orcid_id}",
        }
    bib_path.write_text(bibtex, encoding="utf-8", newline="\n")
    return {
        "dry_run": False,
        "delivery": "bibtex_export",
        "remote_id": str(bib_path),
        "live_url": f"https://orcid.org/my-orcid (import {bib_path.name})",
    }


def _dispatch_github(action: str, payload: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    repo_path = Path(str(payload["repo_path"])).expanduser().resolve()
    if not (repo_path / ".git").exists():
        raise RuntimeError(f"Not a git checkout: {repo_path}")
    cur_head = _git_head_sha(repo_path)
    if payload.get("head_sha") and cur_head != payload["head_sha"]:
        raise RuntimeError(
            f"Repository HEAD moved since staging (staged {str(payload['head_sha'])[:12]}, "
            f"current {cur_head[:12]}); re-stage before publishing."
        )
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
        safe = redact_secrets(err_text[:500], [token])
        if 500 <= exc.code < 600:
            raise UncertainPublishError(f"Zenodo HTTP {exc.code} (check deposit before retrying): {safe}") from None
        raise RuntimeError(f"Zenodo HTTP {exc.code}: {safe}") from None
    except (TimeoutError, OSError) as exc:
        raise UncertainPublishError(
            f"Zenodo transport error (check deposit before retrying): {redact_secrets(str(exc), [token])}"
        ) from None
    parsed = json.loads(resp_body)
    doi = str(parsed.get("doi") or (parsed.get("metadata") or {}).get("doi") or "").strip()
    rec_id = str(parsed.get("record_id") or parsed.get("id") or deposition_id)
    return {
        "dry_run": False,
        "remote_id": rec_id,
        "live_url": f"https://doi.org/{doi}" if doi else f"{host}/records/{rec_id}",
    }


def _google_refresh_access_token(creds: dict[str, Any], timeout_sec: int = 20) -> str:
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
    secret_values = [str(creds["client_secret"]), str(creds["refresh_token"])]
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
            f"Direct cross-seat Gmail requires {vault / 'google.json'} (run `publish_gate.py google-auth`)."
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
        safe = redact_secrets(err_text[:400], [access_token])
        if action == "send" and 500 <= exc.code < 600:
            raise UncertainPublishError(f"Gmail send HTTP {exc.code} (check Sent folder before retrying): {safe}") from None
        raise RuntimeError(f"Gmail API HTTP {exc.code}: {safe}") from None
    except (TimeoutError, OSError) as exc:
        if action == "send":
            raise UncertainPublishError(
                f"Gmail send transport error (check Sent folder before retrying): {redact_secrets(str(exc), [access_token])}"
            ) from None
        raise RuntimeError(f"Gmail API transport error: {redact_secrets(str(exc), [access_token])}") from None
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
    cur_sha, cur_size = _sha256_file(file_path)
    if payload.get("file_sha256") and cur_sha != payload["file_sha256"]:
        raise RuntimeError(
            f"File bytes changed since staging ({file_path.name}); re-stage before publishing."
        )
    if payload.get("file_size") is not None and cur_size != int(payload["file_size"]):
        raise RuntimeError(
            f"File size changed since staging ({file_path.name}); re-stage before publishing."
        )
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
            f"Direct cross-seat Drive upload requires {vault / 'google.json'} (run `publish_gate.py google-auth`)."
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
        ("facebook.template.json", json.dumps(FACEBOOK_TEMPLATE, indent=2) + "\n"),
        ("orcid.template.json", json.dumps(ORCID_TEMPLATE, indent=2) + "\n"),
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


def cmd_fb_auth(args: argparse.Namespace) -> int:
    root = hzm_paths.discover_root(args.root)
    vault = resolve_vault_dir(root, args.vault)
    raw_token = getpass.getpass("Enter Facebook Page Access Token (or User Token with pages_manage_posts, hidden): ").strip()
    if not raw_token:
        raise ValueError("Facebook token cannot be empty.")

    page_id = (args.page_id or "").strip()
    page_name = ""
    page_token = raw_token

    if not args.skip_verify:
        if not page_id:
            # Auto-discover managed Pages from User Token via /me/accounts
            req = urllib.request.Request(
                f"{FB_GRAPH_BASE}/me/accounts?fields=id,name,access_token",
                method="GET",
                headers={"Authorization": f"Bearer {raw_token}", "Accept": "application/json"},
            )
            try:
                with _http_opener().open(req, timeout=20) as resp:
                    acct_data = json.loads(resp.read().decode("utf-8", errors="replace"))
            except urllib.error.HTTPError as exc:
                err = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
                raise RuntimeError(
                    f"Facebook /me/accounts HTTP {exc.code}: {redact_secrets(err[:300], [raw_token])}. "
                    "If passing a Page Access Token directly, supply --page-id <PAGE_ID>."
                ) from None
            pages = acct_data.get("data") if isinstance(acct_data, dict) else []
            if not isinstance(pages, list) or not pages:
                raise RuntimeError(
                    "No managed Facebook Pages found for this token. Create a Facebook Page first "
                    "(personal walls cannot be posted via Meta Graph API; use `--mode intent` instead)."
                )
            chosen = pages[0]
            page_id = str(chosen.get("id") or "").strip()
            page_name = str(chosen.get("name") or "").strip()
            page_token = str(chosen.get("access_token") or raw_token).strip()
        else:
            if not FB_PAGE_ID_RE.fullmatch(page_id):
                raise ValueError(f"Invalid numeric Facebook --page-id: {page_id!r}")
            check = _verify_facebook_live({"page_id": page_id, "page_access_token": page_token})
            if not check.get("ok"):
                raise RuntimeError(f"Facebook Page verification failed: {check.get('detail')}")
            page_name = str(check.get("detail") or "")

    if not page_id or not FB_PAGE_ID_RE.fullmatch(page_id):
        raise ValueError("A numeric Facebook --page-id is required (pass --page-id or omit --skip-verify).")

    stored = {
        "page_id": page_id,
        "page_name": page_name,
        "page_access_token": page_token,
        "configured_utc": hzm_paths.utc_now_str(),
    }
    dest = _write_locked_vault_json(vault, "facebook.json", stored)
    report = {"saved": str(dest), "page_id": page_id, "page_name": page_name, "shared_across_seats": True}
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(f"Saved locked Facebook Page credentials ({page_name or page_id}) -> {dest}")
    return 0


def cmd_orcid_config(args: argparse.Namespace) -> int:
    root = hzm_paths.discover_root(args.root)
    vault = resolve_vault_dir(root, args.vault)
    orcid_id = validate_orcid_id(args.orcid_id)
    member_token = ""
    if args.member_token:
        member_token = getpass.getpass("Enter ORCID Member API access token (hidden): ").strip()

    works_count: int | None = None
    if not args.skip_verify:
        try:
            works = _fetch_orcid_works(orcid_id, sandbox=bool(args.sandbox))
            works_count = works["count"]
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise RuntimeError(
                f"Unable to verify public ORCID record {orcid_id}: {exc} (pass --skip-verify to store offline)."
            ) from None

    stored = {
        "orcid_id": orcid_id,
        "member_access_token": member_token,
        "sandbox": bool(args.sandbox),
        "configured_utc": hzm_paths.utc_now_str(),
    }
    dest = _write_locked_vault_json(vault, "orcid.json", stored)
    report = {
        "saved": str(dest),
        "orcid_id": orcid_id,
        "member_api_configured": bool(member_token),
        "public_works_count": works_count,
        "zenodo_link_url": "https://zenodo.org/account/settings/linkedaccounts/",
    }
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(f"Saved ORCID config ({orcid_id}) -> {dest}")
        if works_count is not None:
            print(f"Verified public ORCID profile: {works_count} work(s) currently listed.")
        if not member_token:
            print("Link ORCID at https://zenodo.org/account/settings/linkedaccounts/ for free auto-sync of Zenodo DOIs.")
    return 0


def _run_google_oauth_loopback(
    *,
    client_id: str,
    client_secret: str,
    scopes: list[str],
    label: str,
    timeout: int,
    no_browser: bool,
    quiet: bool,
) -> tuple[str, str]:
    """Run RFC 7636 PKCE localhost OAuth2 flow and return (refresh_token, access_token)."""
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
                b"<!doctype html><html><body><h2>Harmonizer OAuth complete</h2>"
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
        if not quiet:
            print(f"Approve {label} access in your browser:")
            print(f"  {auth_url}")
        if not no_browser:
            webbrowser.open(auth_url)
        server.timeout = float(timeout)
        server.handle_request()
    finally:
        server.server_close()

    if not captured:
        raise TimeoutError(f"Timed out after {timeout}s waiting for Google OAuth loopback callback.")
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
    return refresh_token, access_token


def cmd_google_auth(args: argparse.Namespace) -> int:
    root = hzm_paths.discover_root(args.root)
    vault = resolve_vault_dir(root, args.vault)
    if args.reuse_client:
        existing, _ = _load_google_creds(vault)
        if not existing:
            raise FileNotFoundError(
                f"No existing google.json in {vault} to reuse; run `google-auth` without --reuse-client first."
            )
        client_id, client_secret = str(existing["client_id"]), str(existing["client_secret"])
    elif args.client_secret_file:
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
    refresh_token, access_token = _run_google_oauth_loopback(
        client_id=client_id,
        client_secret=client_secret,
        scopes=scopes,
        label="Google (Gmail + Drive)",
        timeout=args.timeout,
        no_browser=bool(args.no_browser),
        quiet=bool(args.json),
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
        print(f"Saved locked Google Workspace credentials{who} -> {dest}")
        print("Next for YouTube uploads: run `publish_gate.py youtube-auth` (reuses this Client ID automatically).")
    return 0


def cmd_youtube_auth(args: argparse.Namespace) -> int:
    root = hzm_paths.discover_root(args.root)
    vault = resolve_vault_dir(root, args.vault)
    if args.client_secret_file:
        src = Path(args.client_secret_file).expanduser().resolve()
        if not src.is_file():
            raise FileNotFoundError(f"Google OAuth client JSON not found: {src}")
        client_id, client_secret = parse_google_client_secret(_load_json_dict(src))
    elif args.client_id:
        client_id = args.client_id.strip()
        client_secret = getpass.getpass("Google OAuth Client Secret: ").strip()
    else:
        existing, _ = _load_google_creds(vault)
        if existing:
            client_id, client_secret = str(existing["client_id"]), str(existing["client_secret"])
        else:
            client_id = input("Google OAuth Client ID: ").strip()
            client_secret = getpass.getpass("Google OAuth Client Secret: ").strip()
    if not client_id or not client_secret:
        raise ValueError("Both Google client_id and client_secret are required.")

    scopes = list(DEFAULT_YOUTUBE_SCOPES)
    refresh_token, access_token = _run_google_oauth_loopback(
        client_id=client_id,
        client_secret=client_secret,
        scopes=scopes,
        label="YouTube (upload + channel check)",
        timeout=args.timeout,
        no_browser=bool(args.no_browser),
        quiet=bool(args.json),
    )

    channel = ""
    if access_token:
        yt_check = _verify_youtube_live(access_token)
        if yt_check.get("ok"):
            channel = str(yt_check.get("detail") or "")

    stored = {
        "client_id": client_id,
        "client_secret": client_secret,
        "refresh_token": refresh_token,
        "channel": channel,
        "scopes": scopes,
        "configured_utc": hzm_paths.utc_now_str(),
    }
    dest = _write_locked_vault_json(vault, "youtube.json", stored)
    report = {
        "saved": str(dest),
        "channel": channel,
        "scopes": scopes,
        "shared_across_seats": True,
    }
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        who = f" ({channel})" if channel else ""
        print(f"Saved locked YouTube credentials{who} -> {dest}")
        print("Every local seat now has direct YouTube upload access through publish_gate.py.")
    return 0


def cmd_set_approval_pin(args: argparse.Namespace) -> int:
    root = hzm_paths.discover_root(args.root)
    vault = resolve_vault_dir(root, args.vault)
    pin = getpass.getpass("New human approval PIN/passphrase (min 6 chars, hidden): ").strip()
    if len(pin) < 6:
        raise ValueError("Approval PIN/passphrase must be at least 6 characters.")
    confirm = getpass.getpass("Confirm PIN/passphrase: ").strip()
    if not hmac.compare_digest(pin, confirm):
        raise ValueError("PIN confirmation did not match.")
    salt = secrets.token_hex(16)
    digest = _hash_approval_pin(pin, salt, PIN_ITERATIONS)
    dest = _write_locked_vault_json(
        vault,
        "approval_pin.json",
        {
            "kdf": "pbkdf2_hmac_sha256",
            "iterations": PIN_ITERATIONS,
            "salt": salt,
            "digest": digest,
            "configured_utc": hzm_paths.utc_now_str(),
        },
    )
    if args.json:
        print(json.dumps({"saved": str(dest), "approval_mode": "pin_sealed"}, indent=2))
    else:
        print(f"Vault sealed with human approval PIN -> {dest}")
    return 0


def cmd_probe(args: argparse.Namespace) -> int:
    root = hzm_paths.discover_root(args.root)
    vault = resolve_vault_dir(root, args.vault)
    report = probe_all_domains(vault, live=bool(args.live))
    if args.json:
        print(json.dumps(report, indent=2))
        return 0
    print(
        f"Auth vault: {report['vault_dir']} "
        f"({'initialized' if report['vault_initialized'] else 'not initialized'}, "
        f"approval={report['approval_mode']})"
    )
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
    if domain not in STAGEABLE_DOMAINS:
        raise ValueError(
            f"Domain {domain!r} does not have an automated publish driver; "
            f"stageable domains: {', '.join(STAGEABLE_DOMAINS)}"
        )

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
            "delivery_mode": args.mode,
        }
        scan_fields.append(text)
    elif domain == "facebook":
        action = action or "post"
        if action != "post":
            raise ValueError(f"Unsupported Facebook action {action!r}; only 'post' is supported.")
        text = text.strip()
        link = (args.link or "").strip() or None
        if not text and not link:
            raise ValueError("Facebook post requires --text (or --text-file) and/or --link.")
        payload = {"text": text, "link": link, "delivery_mode": args.mode}
        scan_fields.extend([text, link or ""])
    elif domain == "youtube":
        action = action or "upload"
        if action != "upload":
            raise ValueError(f"Unsupported YouTube action {action!r}; only 'upload' is supported.")
        if not args.file_path or not args.title:
            raise ValueError("YouTube stage requires --file-path and --title.")
        vpath = Path(args.file_path).expanduser().resolve()
        if not vpath.is_file():
            raise FileNotFoundError(f"Video file does not exist: {vpath}")
        v_sha, v_size = _sha256_file(vpath)
        privacy = (args.privacy or "unlisted").strip().lower()
        if privacy not in YOUTUBE_PRIVACY_VALUES:
            raise ValueError(f"YouTube --privacy must be one of {', '.join(YOUTUBE_PRIVACY_VALUES)}")
        tags = [t.strip() for t in (args.tags or "").split(",") if t.strip()]
        payload = {
            "file_path": str(vpath),
            "file_sha256": v_sha,
            "file_size": v_size,
            "title": args.title.strip(),
            "text": text.strip(),
            "tags": tags,
            "privacy": privacy,
            "category_id": (args.category_id or "28").strip(),
            "made_for_kids": bool(args.made_for_kids),
        }
        scan_fields.extend([args.title, text, *tags])
    elif domain == "orcid":
        action = action or "work"
        if action not in {"work", "bibtex", "sync-check"}:
            raise ValueError("ORCID --action must be 'work', 'bibtex', or 'sync-check'.")
        if not args.title and not args.doi:
            raise ValueError("ORCID stage requires --title and/or --doi.")
        payload = {
            "title": (args.title or "").strip(),
            "doi": (args.doi or "").strip(),
            "year": (args.year or time.strftime("%Y")).strip(),
            "work_type": (args.work_type or "preprint").strip(),
            "url": (args.link or "").strip() or None,
            "author": (args.author or "").strip() or None,
        }
        scan_fields.extend([payload["title"], payload["doi"], payload["url"] or ""])
    elif domain == "github":
        action = action or "push"
        if action not in {"push", "release"}:
            raise ValueError(f"Unsupported GitHub action {action!r}; choose 'push' or 'release'.")
        if not args.repo_path:
            raise ValueError("GitHub stage requires --repo-path.")
        rpath = Path(args.repo_path).expanduser().resolve()
        head_sha = _git_head_sha(rpath)
        if action == "release":
            tag = (args.tag or "").strip()
            if not tag or not TAG_RE.fullmatch(tag):
                raise ValueError(f"GitHub release requires valid --tag (got {tag!r}).")
            title = (args.title or tag).strip()
            payload = {
                "repo_path": str(rpath),
                "head_sha": head_sha,
                "tag": tag,
                "title": title,
                "text": text.strip(),
            }
            scan_fields.extend([title, text])
        else:
            payload = {
                "repo_path": str(rpath),
                "head_sha": head_sha,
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
            raise FileNotFoundError(f"File does not exist: {target_file}")
        f_sha, f_size = _sha256_file(target_file)
        payload = {
            "file_path": str(target_file),
            "file_sha256": f_sha,
            "file_size": f_size,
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
        if isinstance(pkt.get("payload"), dict):
            snippet = pkt["payload"].get("text") or pkt["payload"].get("title") or ""
            if snippet:
                summary = " | " + str(snippet).replace("\n", " ")[:60]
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
            for key in ("text", "subject", "to", "title", "link"):
                if payload.get(key):
                    scan_fields.append(str(payload[key]))
        check_publish_safe_text(scan_fields, vault=vault if vault.is_dir() else None)

        if args.dry_run:
            preview = _execute_domain(
                domain,
                action,
                payload,
                vault,
                qdir,
                packet["packet_id"],
                dry_run=True,
                force_intent=bool(args.intent),
                open_browser=False,
            )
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
                if preview.get("intent_url"):
                    print(f"  Intent URL: {preview['intent_url']}")
                elif preview.get("url"):
                    print(f"  Target: {preview.get('method', 'POST')} {preview['url']}")
            return 0

        if not args.dry_run:
            _verify_approval_pin(vault)

        try:
            receipt = _execute_domain(
                domain,
                action,
                payload,
                vault,
                qdir,
                packet["packet_id"],
                dry_run=False,
                force_intent=bool(args.intent),
                open_browser=bool(args.open_browser),
            )
        except (TimeoutError, UncertainPublishError) as exc:
            packet["status"] = "uncertain_delivery"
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
                    "outcome": "uncertain_delivery",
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
        packet["delivery"] = receipt.get("delivery", "api")
        if "actual_privacy" in receipt:
            packet["requested_privacy"] = receipt.get("requested_privacy")
            packet["actual_privacy"] = receipt.get("actual_privacy")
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
                "delivery": packet["delivery"],
                "outcome": "published",
                "remote_id": packet["remote_id"],
                "live_url": packet["live_url"],
            },
        )

    out = {**packet, "audit_log": str(log_path)}
    if args.json:
        print(json.dumps(out, indent=2, ensure_ascii=False))
    else:
        print(f"Published {domain}/{action} packet {packet['packet_id']} ({packet['delivery']})")
        print(f"  Authorized by: {approver} | Seat: {exec_seat}")
        print(f"  Live URL: {packet['live_url']}")
        print(f"  Audit log: {log_path}")
    return 0


def _execute_domain(
    domain: str,
    action: str,
    payload: dict[str, Any],
    vault: Path,
    queue_dir: Path,
    packet_id: str,
    *,
    dry_run: bool,
    force_intent: bool = False,
    open_browser: bool = False,
) -> dict[str, Any]:
    if domain == "x":
        return _dispatch_x(
            payload, vault, dry_run=dry_run, force_intent=force_intent, open_browser=open_browser
        )
    if domain == "facebook":
        return _dispatch_facebook(
            payload, vault, dry_run=dry_run, force_intent=force_intent, open_browser=open_browser
        )
    if domain == "youtube":
        return _dispatch_youtube(payload, vault, dry_run=dry_run)
    if domain == "orcid":
        return _dispatch_orcid(action, payload, vault, queue_dir, packet_id, dry_run=dry_run)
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

    p_fb = sub.add_parser("fb-auth", help="Save & verify a Facebook Page Access Token (free in Meta Dev Mode).")
    p_fb.add_argument("--page-id", default="", help="Numeric Facebook Page ID (auto-detected if omitted).")
    p_fb.add_argument("--skip-verify", action="store_true", help="Store without calling Graph API.")
    p_fb.add_argument("--json", action="store_true")
    p_fb.set_defaults(func=cmd_fb_auth)

    p_orc = sub.add_parser("orcid-config", help="Configure ORCID iD for public sync checks, BibTeX, or Member API.")
    p_orc.add_argument("--orcid-id", required=True, help="ORCID iD (e.g. 0000-0002-1825-0097).")
    p_orc.add_argument("--member-token", action="store_true", help="Prompt for optional institutional Member API token.")
    p_orc.add_argument("--sandbox", action="store_true", help="Use sandbox.orcid.org.")
    p_orc.add_argument("--skip-verify", action="store_true", help="Store without verifying public ORCID profile.")
    p_orc.add_argument("--json", action="store_true")
    p_orc.set_defaults(func=cmd_orcid_config)

    p_gauth = sub.add_parser(
        "google-auth",
        help="Run localhost OAuth 2.0 + PKCE login to share Gmail & Drive across all seats.",
    )
    p_gauth.add_argument("--reuse-client", action="store_true", help="Reuse client_id/secret already in google.json.")
    p_gauth.add_argument("--client-secret-file", default="", help="Google Cloud Desktop OAuth client JSON file.")
    p_gauth.add_argument("--client-id", default="", help="Google OAuth Client ID (if not using JSON file).")
    p_gauth.add_argument("--scopes", default="", help="Comma-separated OAuth scopes (defaults to Gmail + Drive).")
    p_gauth.add_argument("--timeout", type=int, default=180, help="Seconds to wait for browser callback.")
    p_gauth.add_argument("--no-browser", action="store_true", help="Print auth URL without launching browser.")
    p_gauth.add_argument("--json", action="store_true")
    p_gauth.set_defaults(func=cmd_google_auth)

    p_yauth = sub.add_parser(
        "youtube-auth",
        help="Run separate YouTube OAuth 2.0 + PKCE login (reuses google.json client_id/secret automatically).",
    )
    p_yauth.add_argument("--client-secret-file", default="", help="Optional Google Cloud Desktop OAuth client JSON.")
    p_yauth.add_argument("--client-id", default="", help="Optional Google OAuth Client ID.")
    p_yauth.add_argument("--timeout", type=int, default=180, help="Seconds to wait for browser callback.")
    p_yauth.add_argument("--no-browser", action="store_true", help="Print auth URL without launching browser.")
    p_yauth.add_argument("--json", action="store_true")
    p_yauth.set_defaults(func=cmd_youtube_auth)

    p_pin = sub.add_parser("set-approval-pin", help="Seal live publish calls behind a human-typed PBKDF2 PIN.")
    p_pin.add_argument("--json", action="store_true")
    p_pin.set_defaults(func=cmd_set_approval_pin)

    p_probe = sub.add_parser("probe", help="Inspect readiness across every upload domain (no secrets printed).")
    p_probe.add_argument("--live", action="store_true", help="Verify network liveness of configured credentials.")
    p_probe.add_argument("--json", action="store_true")
    p_probe.set_defaults(func=cmd_probe)

    p_stage = sub.add_parser("stage", help="Stage an immutable upload packet for human approval.")
    p_stage.add_argument("--domain", required=True, choices=STAGEABLE_DOMAINS)
    p_stage.add_argument("--seat", required=True, help="Staging seat ID (e.g. neon, mira, claude).")
    p_stage.add_argument("--action", default="", help="Domain action (post, upload, push, release, publish, work, draft, send).")
    p_stage.add_argument("--mode", default="auto", choices=("auto", "api", "intent"), help="Delivery mode for x/facebook.")
    p_stage.add_argument("--text", default="", help="Post, video description, release notes, or message text.")
    p_stage.add_argument("--text-file", default="", help="Read text from UTF-8 file.")
    p_stage.add_argument("--link", default="", help="URL for facebook post or ORCID work.")
    p_stage.add_argument("--reply-to", default="", help="X numeric tweet ID to reply to.")
    p_stage.add_argument("--quote-tweet-id", default="", help="X numeric tweet ID to quote.")
    p_stage.add_argument("--long-post", action="store_true", help="Allow >280 weighted chars for X Premium.")
    p_stage.add_argument("--repo-path", default="", help="Git repository path for github push/release.")
    p_stage.add_argument("--remote", default="origin", help="Git remote (default: origin).")
    p_stage.add_argument("--branch", default="main", help="Git branch (default: main).")
    p_stage.add_argument("--tag", default="", help="Git tag for github release.")
    p_stage.add_argument("--title", default="", help="Title for youtube video, ORCID work, or github release.")
    p_stage.add_argument("--tags", default="", help="Comma-separated YouTube tags.")
    p_stage.add_argument("--privacy", default="unlisted", choices=YOUTUBE_PRIVACY_VALUES, help="YouTube privacy status.")
    p_stage.add_argument("--category-id", default="28", help="YouTube category ID (default: 28 Science & Tech).")
    p_stage.add_argument("--made-for-kids", action="store_true", help="YouTube made-for-kids flag.")
    p_stage.add_argument("--doi", default="", help="DOI for ORCID work/sync-check.")
    p_stage.add_argument("--year", default="", help="Publication year for ORCID work.")
    p_stage.add_argument("--work-type", default="preprint", help="ORCID work type (default: preprint).")
    p_stage.add_argument("--author", default="", help="Author string for ORCID BibTeX export.")
    p_stage.add_argument("--deposition-id", default="", help="Zenodo deposition ID.")
    p_stage.add_argument("--sandbox", action="store_true", help="Use sandbox.zenodo.org.")
    p_stage.add_argument("--to", default="", help="Recipient email for gmail.")
    p_stage.add_argument("--subject", default="", help="Subject line for gmail.")
    p_stage.add_argument("--file-path", default="", help="Local file path for youtube or gdrive upload.")
    p_stage.add_argument("--folder-id", default="", help="Target Google Drive folder ID.")
    p_stage.add_argument("--note", default="", help="Short operator note for the staged packet.")
    p_stage.add_argument("--json", action="store_true")
    p_stage.set_defaults(func=cmd_stage)

    p_list = sub.add_parser("list", help="List staged, published, or cancelled upload packets.")
    p_list.add_argument(
        "--status",
        default="staged",
        choices=("staged", "published", "cancelled", "uncertain_delivery", "uncertain_timeout", "all"),
    )
    p_list.add_argument("--json", action="store_true")
    p_list.set_defaults(func=cmd_list)

    p_pub = sub.add_parser("publish", help="Execute a staged packet after explicit human approval.")
    p_pub.add_argument("--id", required=True, help="Staged packet ID.")
    p_pub.add_argument("--authorized-by", required=True, help="Approving human name (AI seat names rejected).")
    p_pub.add_argument("--confirm-hash", required=True, help="First >=8 hex chars of packet approval_hash.")
    p_pub.add_argument("--seat", default="", help="Executing seat ID recorded in audit receipt.")
    p_pub.add_argument("--intent", action="store_true", help="Force free $0 browser Web Intent mode for x/facebook.")
    p_pub.add_argument("--open-browser", action="store_true", help="Open Web Intent URL in default browser.")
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
