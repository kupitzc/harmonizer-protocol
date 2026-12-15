#!/usr/bin/env python3
"""Human campaign drop-box router, per-project notes hub, and seat-directive dispatcher.

Bridges a single canonical human scratchpad file (for example
``<HZM_ROOT>/active-campaign-plans.txt`` configured in
``<HZM_ROOT>/human-project-management/routing.json``) into:

1. Exact raw-byte timestamped archives under ``<hub>/archive/`` (never loses text).
2. Per-project human note logs under ``<hub>/projects/<slug>/HUMAN_NOTES.md``
   (workspace-local; never commits raw human notes into ``public`` checkouts).
3. Seat-directed directives (``Pip, do X!``, ``For Mira: ...``, ``@claude ...``,
   ``Neon: ...``) dispatched straight to ``seat_bus.py`` (``inbox--<seat>`` on
   ``_global``) AND logged under ``<hub>/seat_directives/<seat>.md`` with
   durable per-directive delivery IDs so concurrent or retried dispatches
   deliver at most once.
4. An auto-generated human master index ``<hub>/INDEX.md`` linking every project's
   notes, scripts, repo paths, and active directives.

The canonical drop-box file stays permanently at its configured path. Unattended
polling should use non-destructive ``dispatch``. Reserve ``dispatch --purge``
for deliberate interactive clears: it resets the body to a clean template ONLY
after archival, project routing, and seat_bus delivery all succeed AND the file
bytes still match the archived snapshot (newer concurrent edits are preserved).

Commands:
  python -B tools/campaign_inbox.py init-hub [--inbox FILE] [--json]
  python -B tools/campaign_inbox.py status [--json]
  python -B tools/campaign_inbox.py parse [--json]
  python -B tools/campaign_inbox.py dispatch [--purge] [--dry-run] [--json]
  python -B tools/campaign_inbox.py render-index [--json]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any

import hzm_paths
import seat_bus

SCHEMA_ROUTING = "hzm.campaign_inbox.v1"
SCHEMA_STATE = "hzm.campaign_inbox_state.v1"
DEFAULT_HUB_DIRNAME = "human-project-management"
DEFAULT_INBOX_FILENAME = "active-campaign-plans.txt"
DEFAULT_KNOWN_SEATS = ("pip", "mira", "claude", "neon", "codex", "local")
PURGE_MARKER = "<!-- HZM-CAMPAIGN-INBOX-READY -->"

PURGE_TEMPLATE = """\
# Active Campaign Plans & Seat Directives
<!-- HZM-CAMPAIGN-INBOX-READY -->
# Drop free-form notes below and leave this file here. Unattended seats run
# non-destructive `hzm-inbox dispatch`; use `hzm-inbox dispatch --purge` for
# a deliberate interactive clear (archives exact raw bytes first and skips
# purging if newer edits arrive mid-dispatch).
#
# Quick syntax (optional -- plain notes route to general/HUMAN_NOTES.md):
#   Pip, do X!            | For Mira: ... | @claude ... | Neon: ...
#   Project: <slug>       | Integrate old notes for <project> project:
# ============================================================================

"""

EXPLICIT_PROJECT_PATTERNS = (
    re.compile(r"^\s*(?:#{1,3}\s*)?project\s*:\s*([a-zA-Z0-9 _.-]{2,64})\s*$", re.IGNORECASE),
    re.compile(r"^\s*\[project\s*:\s*([a-zA-Z0-9 _.-]{2,64})\]\s*$", re.IGNORECASE),
    re.compile(
        r"^\s*(?:integrate\s+(?:old\s+)?notes\s+for|notes\s+for)\s+(?:the\s+)?"
        r"([a-zA-Z0-9 _.-]{2,48}?)(?:\s+project)?\s*:\s*(.*)$",
        re.IGNORECASE,
    ),
)


def resolve_hub_dir(root: Path, explicit: str | None = None) -> Path:
    hub = Path(explicit).expanduser().resolve() if explicit else (root.resolve() / DEFAULT_HUB_DIRNAME)
    hzm_paths._reject_symlink_chain(hub, root.resolve() if hub.is_relative_to(root.resolve()) else hub.parent)
    return hub


def load_routing(root: Path, hub: Path) -> dict[str, Any]:
    path = hub / "routing.json"
    if not path.is_file():
        return {
            "schema": SCHEMA_ROUTING,
            "inbox_file": DEFAULT_INBOX_FILENAME,
            "owner_seat": "owner",
            "known_seats": list(DEFAULT_KNOWN_SEATS),
            "projects": {},
        }
    if path.is_symlink():
        raise ValueError(f"Refusing symlink routing file: {path}")
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict) or data.get("schema") != SCHEMA_ROUTING:
        raise ValueError(f"Malformed routing.json in {hub}")
    return data


def resolve_inbox_path(root: Path, routing: dict[str, Any], explicit: str | None = None) -> Path:
    raw = explicit or str(routing.get("inbox_file") or DEFAULT_INBOX_FILENAME)
    cand = Path(raw).expanduser()
    if not cand.is_absolute():
        cand = root.resolve() / cand
    resolved = cand.resolve()
    if resolved.exists() and resolved.is_symlink():
        raise ValueError(f"Refusing symlink inbox file: {resolved}")
    return resolved


def strip_template_header(raw_text: str) -> str:
    """Return user-written content below the clean purge template, or raw text if custom."""
    normalized = raw_text.replace("\r\n", "\n")
    if PURGE_MARKER not in normalized:
        return normalized
    lines = normalized.split("\n")
    out: list[str] = []
    past_header = False
    for line in lines:
        if not past_header:
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or stripped == PURGE_MARKER:
                continue
            past_header = True
        out.append(line)
    return "\n".join(out)


def _build_alias_map(routing: dict[str, Any]) -> dict[str, str]:
    aliases: dict[str, str] = {}
    projects = routing.get("projects") or {}
    if isinstance(projects, dict):
        for slug, cfg in projects.items():
            clean = hzm_paths.clean_slug(slug, "project slug")
            aliases[clean] = clean
            aliases[clean.replace("-", " ")] = clean
            aliases[clean.replace("_", " ")] = clean
            if isinstance(cfg, dict):
                title = str(cfg.get("title") or "").strip().lower()
                if title:
                    aliases[title] = clean
                for alias in cfg.get("aliases") or []:
                    key = str(alias).strip().lower()
                    if key:
                        aliases[key] = clean
    return aliases


def _match_project_slug(candidate: str, alias_map: dict[str, str]) -> str:
    raw = candidate.strip().lower()
    if raw in alias_map:
        return alias_map[raw]
    norm = re.sub(r"[^a-z0-9]+", "-", raw).strip("-")
    if norm in alias_map:
        return alias_map[norm]
    for alias, slug in sorted(alias_map.items(), key=lambda kv: len(kv[0]), reverse=True):
        if len(alias) >= 3 and alias in raw:
            return slug
    return hzm_paths.clean_slug(norm or "general", "project slug")


def _seat_directive_regex(known_seats: list[str]) -> re.Pattern[str]:
    clean = [re.escape(hzm_paths.clean_seat(s)) for s in known_seats if str(s).strip()]
    alt = "|".join(sorted(set(clean), key=len, reverse=True)) or "pip|mira|claude|neon"
    return re.compile(
        rf"^\s*(?:for\s+({alt})\s*[:,-]|@({alt})\b\s*[:,-]?|\[to\s*:\s*({alt})\]\s*[:,-]?|"
        rf"({alt})\s*[,:]\s+)(.+)$",
        re.IGNORECASE,
    )


def parse_inbox_text(raw_text: str, routing: dict[str, Any]) -> dict[str, Any]:
    """Parse free-form human drop-box text into seat directives, project blocks, and general notes."""
    body = strip_template_header(raw_text)
    if not body.strip():
        return {
            "has_content": False,
            "content_sha256": hashlib.sha256(b"").hexdigest(),
            "directives": [],
            "project_blocks": {},
            "general_notes": "",
            "line_count": 0,
        }

    known_seats = [str(s) for s in (routing.get("known_seats") or DEFAULT_KNOWN_SEATS)]
    alias_map = _build_alias_map(routing)
    seat_re = _seat_directive_regex(known_seats)

    lines = body.split("\n")
    directives: list[dict[str, Any]] = []
    project_chunks: dict[str, list[str]] = {}
    general_lines: list[str] = []
    current_project: str | None = None

    for lineno, line in enumerate(lines, start=1):
        # 1. Check explicit project boundary header
        matched_project: str | None = None
        trailing = ""
        for pat in EXPLICIT_PROJECT_PATTERNS:
            m = pat.match(line)
            if m:
                matched_project = _match_project_slug(m.group(1), alias_map)
                if m.lastindex and m.lastindex >= 2:
                    trailing = (m.group(2) or "").strip()
                break
        if matched_project is not None:
            current_project = matched_project
            bucket = project_chunks.setdefault(current_project, [])
            if trailing:
                bucket.append(trailing)
            continue

        # 2. If we are inside an explicit project block, preserve verbatim lines!
        if current_project is not None:
            project_chunks[current_project].append(line)
            continue

        # 3. Outside explicit project blocks, check for seat-directed lines
        sm = seat_re.match(line)
        if sm:
            target_seat = next(g for g in sm.groups()[:4] if g).lower()
            message = sm.group(5).strip()
            if message:
                directives.append(
                    {
                        "seat": hzm_paths.clean_seat(target_seat),
                        "text": message,
                        "raw_line": line.strip(),
                        "line": lineno,
                    }
                )
            general_lines.append(line)
            continue

        general_lines.append(line)

    project_blocks: dict[str, str] = {}
    for slug, chunk_lines in project_chunks.items():
        trimmed = "\n".join(chunk_lines).strip()
        if trimmed:
            project_blocks[slug] = trimmed

    general_notes = "\n".join(general_lines).strip()
    return {
        "has_content": bool(general_notes or project_blocks or directives),
        "content_sha256": hashlib.sha256(body.strip().encode("utf-8")).hexdigest(),
        "directives": directives,
        "project_blocks": project_blocks,
        "general_notes": general_notes,
        "line_count": len(lines),
    }


def _load_state(hub: Path) -> dict[str, Any]:
    path = hub / ".state.json"
    if not path.is_file() or path.is_symlink():
        return {"schema": SCHEMA_STATE, "dispatches": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {"schema": SCHEMA_STATE, "dispatches": []}
    except (OSError, ValueError):
        return {"schema": SCHEMA_STATE, "dispatches": []}


def _ensure_public_safe_mirror(root: Path, target_path: Path) -> None:
    projects = hzm_paths.load_projects_index(root)
    resolved = target_path.resolve()
    for pid, row in projects.items():
        if row.get("visibility") == "public" and resolved.is_relative_to(Path(row["path"]).resolve()):
            raise ValueError(
                f"Privacy boundary: refusing to mirror raw human campaign notes into public repo {pid!r} ({resolved})."
            )


def _append_markdown_entry(path: Path, header: str, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError(f"Refusing symlink notes file: {path}")
    prefix = ""
    if not path.exists():
        prefix = f"# {header}\n\n"
    existing = path.read_text(encoding="utf-8") if path.exists() else prefix
    sep = "\n\n---\n\n" if existing.strip() and not existing.endswith("\n\n---\n\n") else ""
    new_text = existing.rstrip() + sep + body.rstrip() + "\n"
    path.write_text(new_text, encoding="utf-8", newline="\n")


def render_hub_index(root: Path, hub: Path, routing: dict[str, Any]) -> Path:
    inbox_path = resolve_inbox_path(root, routing)
    projects = routing.get("projects") or {}
    lines: list[str] = [
        "# Human Project Management Hub",
        "",
        f"**Canonical Campaign Drop-Box:** `{inbox_path.name}` (`{inbox_path}`)",
        f"**Last Refreshed (UTC):** `{hzm_paths.utc_now_str()}`",
        "",
        "## Quick Commands",
        "```sh",
        "hzm-inbox status                 # check pending drop-box notes & seat directives",
        "hzm-inbox dispatch --purge       # archive, route per-project, send to seat_bus, clear buffer",
        "hzm-inbox render-index           # refresh this hub dashboard",
        "```",
        "",
        "## Direct Seat Directives",
        "Write `Pip, do X!`, `For Mira: ...`, `Claude: ...`, or `@neon ...` in your campaign drop-box.",
        "Each directive is delivered directly onto `seat_bus.py` (`_global` `inbox--<seat>`) and mirrored below:",
        "",
    ]
    for seat in routing.get("known_seats") or DEFAULT_KNOWN_SEATS:
        s = hzm_paths.clean_seat(str(seat))
        sfile = hub / "seat_directives" / f"{s}.md"
        status_tag = "has directives" if sfile.is_file() else "empty"
        lines.append(f"- **{s}** (`{status_tag}`) — [seat_directives/{s}.md](seat_directives/{s}.md)")

    lines.extend(
        [
            "",
            "## Projects Index",
            "",
            "| Project | Status | Visibility | Human Notes & Hub | Canonical Repo / Anchor | Key Scripts |",
            "|---|---|---|---|---|---|",
        ]
    )
    if isinstance(projects, dict):
        for slug, cfg in projects.items():
            if not isinstance(cfg, dict):
                continue
            title = str(cfg.get("title") or slug)
            status = str(cfg.get("status") or "active")
            vis = str(cfg.get("visibility") or "private")
            repo_rel = str(cfg.get("repo_path") or "—")
            scripts = ", ".join(f"`{s}`" for s in (cfg.get("key_scripts") or [])[:3]) or "—"
            note_link = f"[README](projects/{slug}/README.md) · [Notes](projects/{slug}/HUMAN_NOTES.md)"
            lines.append(f"| **{title}** (`{slug}`) | {status} | `{vis}` | {note_link} | `{repo_rel}` | {scripts} |")

    lines.extend(
        [
            "",
            "## General Campaign Notes & Archive",
            "- [General Human Notes](general/HUMAN_NOTES.md)",
            "- [Verbatim Drop-Box Archive](archive/)",
            "- [Routing Manifest](routing.json)",
            "",
        ]
    )
    index_path = hub / "INDEX.md"
    index_path.parent.mkdir(parents=True, exist_ok=True)
    index_path.write_text("\n".join(lines), encoding="utf-8", newline="\n")
    return index_path


# ---------------------------------------------------------------------------
# Subcommand handlers
# ---------------------------------------------------------------------------


def cmd_init_hub(args: argparse.Namespace) -> int:
    root = hzm_paths.discover_root(args.root)
    hub = resolve_hub_dir(root, args.hub)
    hub.mkdir(parents=True, exist_ok=True)
    for sub in ("projects", "seat_directives", "archive", "general"):
        (hub / sub).mkdir(parents=True, exist_ok=True)

    routing_path = hub / "routing.json"
    if not routing_path.exists():
        routing = {
            "schema": SCHEMA_ROUTING,
            "inbox_file": args.inbox or DEFAULT_INBOX_FILENAME,
            "owner_seat": hzm_paths.clean_seat(args.owner_seat or "owner"),
            "known_seats": list(DEFAULT_KNOWN_SEATS),
            "projects": {},
        }
        hzm_paths.atomic_write_json(routing_path, routing)
    else:
        routing = load_routing(root, hub)

    inbox_path = resolve_inbox_path(root, routing, args.inbox)
    if not inbox_path.exists():
        inbox_path.write_text(PURGE_TEMPLATE, encoding="utf-8", newline="\n")
    index_path = render_hub_index(root, hub, routing)
    out = {"hub": str(hub), "routing": str(routing_path), "inbox": str(inbox_path), "index": str(index_path)}
    print(json.dumps(out, indent=2) if args.json else f"Initialized hub at {hub} (inbox={inbox_path})")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    root = hzm_paths.discover_root(args.root)
    hub = resolve_hub_dir(root, args.hub)
    routing = load_routing(root, hub)
    inbox_path = resolve_inbox_path(root, routing, args.inbox)
    exists = inbox_path.is_file()
    raw = inbox_path.read_text(encoding="utf-8-sig") if exists else ""
    parsed = parse_inbox_text(raw, routing) if exists else {"has_content": False, "directives": [], "project_blocks": {}, "general_notes": "", "line_count": 0, "content_sha256": ""}
    state = _load_state(hub)
    already_dispatched = bool(parsed["has_content"] and state.get("last_dispatched_sha256") == parsed["content_sha256"])

    report = {
        "hub": str(hub),
        "inbox_file": str(inbox_path),
        "inbox_exists": exists,
        "has_pending_content": bool(parsed["has_content"] and not already_dispatched),
        "already_dispatched": already_dispatched,
        "line_count": parsed["line_count"],
        "project_targets": sorted(parsed["project_blocks"].keys()),
        "directive_count": len(parsed["directives"]),
        "directive_seats": sorted({d["seat"] for d in parsed["directives"]}),
        "has_general_notes": bool(parsed["general_notes"]),
        "last_dispatch_utc": state.get("last_dispatch_utc"),
    }
    if args.json:
        print(json.dumps(report, indent=2))
        return 0
    state_label = "PENDING" if report["has_pending_content"] else "ALREADY_DISPATCHED" if already_dispatched else "CLEAN"
    print(f"Campaign Inbox [{state_label}]: {inbox_path}")
    print(f"  Hub: {hub} | Lines: {report['line_count']}")
    if report["project_targets"]:
        print(f"  Projects detected: {', '.join(report['project_targets'])}")
    if report["directive_count"]:
        print(f"  Seat directives ({report['directive_count']}): {', '.join(report['directive_seats'])}")
    return 0


def cmd_parse(args: argparse.Namespace) -> int:
    root = hzm_paths.discover_root(args.root)
    hub = resolve_hub_dir(root, args.hub)
    routing = load_routing(root, hub)
    inbox_path = resolve_inbox_path(root, routing, args.inbox)
    if not inbox_path.is_file():
        raise FileNotFoundError(f"Campaign inbox file not found: {inbox_path}")
    parsed = parse_inbox_text(inbox_path.read_text(encoding="utf-8-sig"), routing)
    print(json.dumps(parsed, indent=2, ensure_ascii=False))
    return 0


def cmd_render_index(args: argparse.Namespace) -> int:
    root = hzm_paths.discover_root(args.root)
    hub = resolve_hub_dir(root, args.hub)
    routing = load_routing(root, hub)
    index_path = render_hub_index(root, hub, routing)
    print(json.dumps({"index": str(index_path)}, indent=2) if args.json else f"Rendered {index_path}")
    return 0


def _directive_delivery_id(content_sha256: str, seat: str, raw_line: str, occurrence: int) -> str:
    payload = f"{content_sha256}:{seat}:{occurrence}:{raw_line.strip()}".encode()
    return hashlib.sha256(payload).hexdigest()[:16]


def cmd_dispatch(args: argparse.Namespace) -> int:
    root = hzm_paths.discover_root(args.root)
    hub = resolve_hub_dir(root, args.hub)
    routing = load_routing(root, hub)
    inbox_path = resolve_inbox_path(root, routing, args.inbox)

    if args.dry_run:
        if not inbox_path.is_file():
            raise FileNotFoundError(f"Campaign inbox file not found: {inbox_path}")
        raw_text = inbox_path.read_bytes().decode("utf-8-sig")
        parsed = parse_inbox_text(raw_text, routing)
        if not parsed["has_content"]:
            out = {"status": "noop", "reason": "inbox is already clean", "inbox_file": str(inbox_path)}
            print(json.dumps(out, indent=2) if args.json else "Campaign inbox is already clean (nothing to dispatch).")
            return 0
        state = _load_state(hub)
        if not args.force and state.get("last_dispatched_sha256") == parsed["content_sha256"]:
            out = {
                "status": "noop",
                "reason": "content hash already dispatched (pass --force to re-dispatch)",
                "content_sha256": parsed["content_sha256"],
            }
            print(json.dumps(out, indent=2) if args.json else "Content already dispatched (no-op; pass --force to re-run).")
            return 0
        preview = {
            "dry_run": True,
            "inbox_file": str(inbox_path),
            "content_sha256": parsed["content_sha256"],
            "project_targets": sorted(parsed["project_blocks"].keys()),
            "directives": parsed["directives"],
            "has_general_notes": bool(parsed["general_notes"]),
            "would_purge": bool(args.purge),
        }
        print(json.dumps(preview, indent=2, ensure_ascii=False))
        return 0

    hub.mkdir(parents=True, exist_ok=True)
    lock_path = hub / ".inbox.lock"
    owner_seat = hzm_paths.clean_seat(str(routing.get("owner_seat") or "owner"))
    projects_cfg = routing.get("projects") if isinstance(routing.get("projects"), dict) else {}

    with hzm_paths.file_lock(lock_path):
        if not inbox_path.is_file():
            raise FileNotFoundError(f"Campaign inbox file not found: {inbox_path}")

        raw_bytes = inbox_path.read_bytes()
        raw_text = raw_bytes.decode("utf-8-sig")
        parsed = parse_inbox_text(raw_text, routing)
        if not parsed["has_content"]:
            out = {"status": "noop", "reason": "inbox is already clean", "inbox_file": str(inbox_path)}
            print(json.dumps(out, indent=2) if args.json else "Campaign inbox is already clean (nothing to dispatch).")
            return 0

        state = _load_state(hub)
        if not args.force and state.get("last_dispatched_sha256") == parsed["content_sha256"]:
            out = {
                "status": "noop",
                "reason": "content hash already dispatched (pass --force to re-dispatch)",
                "content_sha256": parsed["content_sha256"],
            }
            print(json.dumps(out, indent=2) if args.json else "Content already dispatched (no-op; pass --force to re-run).")
            return 0

        utc_now = hzm_paths.utc_now_str()
        compact = hzm_paths.utc_compact_str()
        short_hash = parsed["content_sha256"][:8]

        # 1. Archive exact raw inbox bytes BEFORE mutating anything.
        archive_dir = hub / "archive"
        archive_dir.mkdir(parents=True, exist_ok=True)
        archive_name = f"{compact}_{short_hash}_{inbox_path.name}"
        archive_path = archive_dir / archive_name
        if archive_path.is_symlink():
            raise ValueError(f"Refusing symlink archive target: {archive_path}")
        archive_path.write_bytes(raw_bytes)

        # 2. Route project blocks verbatim into per-project HUMAN_NOTES.md (and safe private mirror if configured).
        routed_projects: list[dict[str, str]] = []
        for slug, block_text in parsed["project_blocks"].items():
            clean_slug = hzm_paths.clean_slug(slug, "project slug")
            pdir = hub / "projects" / clean_slug
            notes_path = pdir / "HUMAN_NOTES.md"
            cfg = projects_cfg.get(clean_slug) if isinstance(projects_cfg.get(clean_slug), dict) else {}
            title = str(cfg.get("title") or clean_slug)
            entry = (
                f"## Human Campaign Intake — {utc_now}\n"
                f"*Source:* `{inbox_path.name}` · *Archive:* `archive/{archive_name}`\n\n"
                f"{block_text}\n"
            )
            _append_markdown_entry(notes_path, f"{title} — Human Notes", entry)

            mirror_rel = str(cfg.get("mirror_notes_path") or "").strip()
            mirrored = ""
            if mirror_rel:
                mpath = Path(mirror_rel)
                if not mpath.is_absolute():
                    mpath = root.resolve() / mpath
                _ensure_public_safe_mirror(root, mpath)
                _append_markdown_entry(mpath, f"{title} — Human Notes", entry)
                mirrored = str(mpath)
            routed_projects.append({"project": clean_slug, "notes_file": str(notes_path), "mirrored": mirrored})

        # 3. Route general notes into hub/general/HUMAN_NOTES.md.
        general_file = ""
        if parsed["general_notes"]:
            gpath = hub / "general" / "HUMAN_NOTES.md"
            g_entry = (
                f"## General Campaign Notes — {utc_now}\n"
                f"*Source:* `{inbox_path.name}` · *Archive:* `archive/{archive_name}`\n\n"
                f"{parsed['general_notes']}\n"
            )
            _append_markdown_entry(gpath, "General Human Campaign Notes", g_entry)
            general_file = str(gpath)

        # 4. Deliver every seat directive at most once via durable delivery IDs.
        delivered_ids: list[str] = [str(x) for x in (state.get("delivered_directive_ids") or []) if str(x)]
        delivered_set = set(delivered_ids)
        seen_occ: dict[tuple[str, str], int] = {}
        dispatched_directives: list[dict[str, Any]] = []
        skipped_directives: list[dict[str, Any]] = []
        for item in parsed["directives"]:
            seat = item["seat"]
            text = item["text"]
            occ_key = (seat, item["raw_line"].strip())
            occ = seen_occ.get(occ_key, 0)
            seen_occ[occ_key] = occ + 1
            did = _directive_delivery_id(parsed["content_sha256"], seat, item["raw_line"], occ)
            if did in delivered_set:
                skipped_directives.append({"seat": seat, "text": text, "directive_id": did, "reason": "already_delivered"})
                continue

            dpath = hub / "seat_directives" / f"{seat}.md"
            d_entry = (
                f"## Directive — {utc_now}\n"
                f"*From:* `{owner_seat}` · *Archive:* `archive/{archive_name}`\n\n"
                f"> {item['raw_line']}\n"
            )
            _append_markdown_entry(dpath, f"Direct Notes for Seat: {seat}", d_entry)

            bus_msg_id = ""
            if not args.no_bus:
                subject = f"Owner directive: {text[:72]}"
                res = seat_bus.send_message(
                    root,
                    repo_arg=hzm_paths.GLOBAL_REPO_ID,
                    from_seat=owner_seat,
                    to_seats=[seat],
                    channel=hzm_paths.inbox_channel(seat),
                    kind="request",
                    subject=subject,
                    body=f"{item['raw_line']}\n\nArchive: human-project-management/archive/{archive_name}",
                )
                bus_msg_id = str((res.get("message") or {}).get("id") or "")

            delivered_ids.append(did)
            delivered_set.add(did)
            # Persist delivered directive ID immediately so a crash mid-loop never redelivers on retry.
            interim_state = dict(state)
            interim_state["schema"] = SCHEMA_STATE
            interim_state["delivered_directive_ids"] = delivered_ids[-500:]
            hzm_paths.atomic_write_json(hub / ".state.json", interim_state)

            dispatched_directives.append(
                {
                    "seat": seat,
                    "text": text,
                    "directive_id": did,
                    "directive_file": str(dpath),
                    "bus_message_id": bus_msg_id,
                }
            )

        # 5. Refresh master hub INDEX.md.
        index_path = render_hub_index(root, hub, routing)

        # 6. Purge inbox text in-place ONLY if bytes still match the archived snapshot (preserve newer concurrent edits).
        purged = False
        purge_skipped: str | None = None
        if args.purge:
            current_bytes = inbox_path.read_bytes() if inbox_path.is_file() else b""
            if current_bytes == raw_bytes:
                inbox_path.write_text(PURGE_TEMPLATE, encoding="utf-8", newline="\n")
                purged = True
            else:
                purge_skipped = "concurrent_edit_detected"

        # 7. Record final dispatch state atomically inside the lock.
        dispatches = list(state.get("dispatches") or [])
        dispatch_rec: dict[str, Any] = {
            "utc": utc_now,
            "content_sha256": parsed["content_sha256"],
            "archive": str(archive_path),
            "projects": [p["project"] for p in routed_projects],
            "directives": len(dispatched_directives),
            "skipped_directives": len(skipped_directives),
            "purged": purged,
        }
        if purge_skipped:
            dispatch_rec["purge_skipped"] = purge_skipped
        dispatches.append(dispatch_rec)
        new_state = {
            "schema": SCHEMA_STATE,
            "last_dispatch_utc": utc_now,
            "last_dispatched_sha256": parsed["content_sha256"],
            "delivered_directive_ids": delivered_ids[-500:],
            "dispatches": dispatches[-100:],
        }
        hzm_paths.atomic_write_json(hub / ".state.json", new_state)

    receipt = {
        "status": "dispatched",
        "utc": utc_now,
        "inbox_file": str(inbox_path),
        "archive_file": str(archive_path),
        "index_file": str(index_path),
        "general_file": general_file,
        "routed_projects": routed_projects,
        "dispatched_directives": dispatched_directives,
        "skipped_directives": skipped_directives,
        "purged": purged,
        "purge_skipped": purge_skipped,
    }
    if args.json:
        print(json.dumps(receipt, indent=2, ensure_ascii=False))
    else:
        print(f"Dispatched campaign inbox -> archive: {archive_path.name}")
        for p in routed_projects:
            print(f"  [project:{p['project']}] -> {p['notes_file']}")
        for d in dispatched_directives:
            bus_note = f" (seat_bus: {d['bus_message_id']})" if d["bus_message_id"] else ""
            print(f"  [seat:{d['seat']}] -> {d['directive_file']}{bus_note}")
        if skipped_directives:
            print(f"  Skipped {len(skipped_directives)} already-delivered directive(s).")
        if purged:
            print(f"Purged body in-place (file kept at {inbox_path}).")
        elif purge_skipped:
            print(f"Skipped purge ({purge_skipped}): newer edits in {inbox_path} were preserved.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="campaign_inbox.py",
        description="Canonical human campaign drop-box router and per-project hub manager.",
    )
    ap.add_argument("--root", default=None, help="Workspace root (default: HZM_ROOT or auto-discover).")
    ap.add_argument("--hub", default=None, help="Hub directory (default: <HZM_ROOT>/human-project-management).")
    ap.add_argument("--inbox", default=None, help="Override canonical drop-box file path.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init-hub", help="Scaffold human-project-management hub and routing.json.")
    p_init.add_argument("--owner-seat", default="owner", help="Owner seat name recorded on dispatched bus messages.")
    p_init.add_argument("--json", action="store_true")
    p_init.set_defaults(func=cmd_init_hub)

    p_stat = sub.add_parser("status", help="Check whether the human campaign drop-box has pending notes.")
    p_stat.add_argument("--json", action="store_true")
    p_stat.set_defaults(func=cmd_status)

    p_parse = sub.add_parser("parse", help="Parse the drop-box into structured JSON without writing anything.")
    p_parse.set_defaults(func=cmd_parse)

    p_idx = sub.add_parser("render-index", help="Regenerate human-project-management/INDEX.md.")
    p_idx.add_argument("--json", action="store_true")
    p_idx.set_defaults(func=cmd_render_index)

    p_disp = sub.add_parser("dispatch", help="Archive, route notes per-project, send seat directives, optionally purge.")
    p_disp.add_argument("--purge", action="store_true", help="Reset drop-box body to clean header after routing succeeds.")
    p_disp.add_argument("--dry-run", action="store_true", help="Preview routing without writing files or sending bus messages.")
    p_disp.add_argument("--force", action="store_true", help="Re-dispatch even if content hash matches last dispatch.")
    p_disp.add_argument("--no-bus", action="store_true", help="Skip seat_bus delivery (only write seat_directives/*.md).")
    p_disp.add_argument("--json", action="store_true")
    p_disp.set_defaults(func=cmd_dispatch)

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
