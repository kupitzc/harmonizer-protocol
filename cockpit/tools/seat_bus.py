#!/usr/bin/env python3
"""Platform- and format-agnostic direct seat-to-seat communication channels (harmonizer.seat_message.v1).

Design goals:
- Immutable write-once message files (one JSON per message, O_CREAT | O_EXCL) so concurrent
  seats and Git clones never collide on a shared log file.
- Disjoint per-seat read cursors (_acks/<seat>.json) so returning seats skip already-read
  messages and keep pickup token cost low.
- Automatic public/private/local-only firewall via hzm_paths (never writes inside public repos).
- Copy-paste packet export/import bridge so web/desktop seats with zero CLI access participate
  in the exact same channel threads as local CLI agents.

Usage:
  python -B tools/seat_bus.py send --from neon --to mira --repo my-app --subject "..." --body "..." [--pin-head <sha>] [--pin-artifact-sha <sha>]
  python -B tools/seat_bus.py inbox --seat mira --repo my-app [--unread] [--include-superseded] [--brief] [--json]
  python -B tools/seat_bus.py read --id <msg_id> --repo my-app [--thread] [--json]
  python -B tools/seat_bus.py ack --seat mira --repo my-app (--channel dm--mira--neon [--up-to <msg_id>] | --all) [--before <ISO_UTC>]
  python -B tools/seat_bus.py channels --repo my-app [--seat mira] [--json]
  python -B tools/seat_bus.py export-packet --id <msg_id> --repo my-app
  python -B tools/seat_bus.py import-packet --repo my-app [--file reply.txt] [--json]
  python -B tools/seat_bus.py render --repo my-app
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from hzm_paths import (
    GLOBAL_REPO_ID,
    InputRefusedError,
    _reject_symlink_chain,
    atomic_write_json,
    channels_root,
    check_safe_text,
    clean_channel,
    clean_seat,
    clean_slug,
    create_exclusive_json,
    discover_root,
    dm_channel,
    file_lock,
    inbox_channel,
    outbound_gate,
    outbound_repo_id,
    redact_clip,
    refuse_forbidden_inputs,
    resolve_repo,
    room_channel,
    swarm_channel,
    use_utf8_output,
    utc_now_str,
)

PARENT_RUN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{3,159}$")
MSG_SCHEMA = "harmonizer.seat_message.v1"
ACK_SCHEMA = "harmonizer.seat_ack.v1"
REPLY_PACKET_SCHEMA = "harmonizer.seat_reply_packet.v1"

VALID_KINDS = (
    "note",
    "request",
    "handoff",
    "reply",
    "audit_request",
    "audit_verdict",
    "escalation",
    "directive",
    "system",
)
VALID_PRIORITIES = ("low", "normal", "high", "urgent")

PACKET_BEGIN = "--- BEGIN HZM PACKET ---"
PACKET_END = "--- END HZM PACKET ---"
JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)
SHA_HEX_RE = re.compile(r"\A[0-9a-f]{7,64}\Z")
TIMEOUT_ESCALATION_RE = re.compile(r"\[TIMEOUT\b", re.IGNORECASE)
MSG_FILENAME_TS_RE = re.compile(r"^msg_(\d{8}T\d{6}_\d{6}Z)_")
RESOLVING_KINDS = frozenset({"reply", "audit_verdict"})
BODY_BUDGET_WARN_BYTES = 8192


def _body_sha256(body: str) -> str:
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _clean_sha(value: str, label: str = "SHA") -> str:
    if not isinstance(value, str):
        raise TypeError(f"Invalid {label}: expected hexadecimal string")
    cleaned = value.strip().lower()
    if not SHA_HEX_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid {label} {value!r}: expected 7-64 hexadecimal characters")
    return cleaned


def _format_anchors(anchors: dict[str, Any], *, sep: str = "=", joiner: str = ", ") -> str:
    order = ("head", "artifact_sha256")
    ordered_keys = [k for k in order if k in anchors] + sorted(k for k in anchors if k not in order)
    return joiner.join(f"{k}{sep}{anchors[k]}" for k in ordered_keys)


def _parse_iso_utc(value: str, label: str = "ISO UTC timestamp") -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Invalid {label}: {value!r}")
    try:
        dt = datetime.fromisoformat(value.strip())
    except ValueError as exc:
        raise ValueError(f"Invalid {label}: {value!r}") from exc
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _msg_sort_key(msg: dict[str, Any]) -> tuple[datetime, str]:
    try:
        return (_parse_iso_utc(msg["created_utc"]), msg["id"])
    except ValueError:
        return (datetime.min.replace(tzinfo=UTC), f"{msg['created_utc']}\x00{msg['id']}")


def _is_timeout_escalation(msg: dict[str, Any]) -> bool:
    if msg.get("kind") != "escalation":
        return False
    return bool(
        TIMEOUT_ESCALATION_RE.search(str(msg.get("subject") or ""))
        or TIMEOUT_ESCALATION_RE.search(str(msg.get("body") or ""))
    )


def _superseded_timeout_ids(messages: list[dict[str, Any]]) -> set[str]:
    """Return IDs of [TIMEOUT] escalations superseded by a later reply or audit_verdict."""
    latest_by_reply_to: dict[str, tuple[datetime, str]] = {}
    latest_by_sender_and_reply_to: dict[tuple[str, str], tuple[datetime, str]] = {}
    for msg in messages:
        reply_to = msg.get("reply_to")
        if not reply_to or msg.get("kind") not in RESOLVING_KINDS:
            continue
        key = _msg_sort_key(msg)
        prev = latest_by_reply_to.get(reply_to)
        if prev is None or key > prev:
            latest_by_reply_to[reply_to] = key
        sender_key = (msg["from_seat"], reply_to)
        prev_sender = latest_by_sender_and_reply_to.get(sender_key)
        if prev_sender is None or key > prev_sender:
            latest_by_sender_and_reply_to[sender_key] = key

    superseded: set[str] = set()
    for msg in messages:
        if not _is_timeout_escalation(msg):
            continue
        reply_to = msg.get("reply_to")
        msg_key = _msg_sort_key(msg)
        if reply_to:
            latest = latest_by_reply_to.get(reply_to)
            if latest is not None and latest > msg_key:
                superseded.add(msg["id"])
                continue
        direct_follow_up = latest_by_sender_and_reply_to.get((msg["from_seat"], msg["id"]))
        if direct_follow_up is not None and direct_follow_up > msg_key:
            superseded.add(msg["id"])
    return superseded


def _resolve_channel_name(
    *,
    explicit_channel: str | None,
    from_seat: str,
    to_seats: list[str],
    swarm_id: str | None = None,
) -> str:
    if explicit_channel:
        return clean_channel(explicit_channel)
    if swarm_id:
        return swarm_channel(swarm_id)
    if len(to_seats) == 1 and to_seats[0] != "all":
        return dm_channel(from_seat, to_seats[0])
    return room_channel("general")


def _validate_message(data: dict[str, Any], path: Path) -> dict[str, Any]:
    if not isinstance(data, dict) or data.get("schema_version") != MSG_SCHEMA:
        raise ValueError(f"Malformed message schema in {path.name}")
    for key in ("id", "channel", "repo_id", "created_utc", "from_seat", "kind", "subject", "body"):
        if not isinstance(data.get(key), str):
            raise TypeError(f"Missing/invalid {key!r} in {path.name}")
    if not isinstance(data.get("to_seats"), list) or not all(isinstance(s, str) for s in data["to_seats"]):
        raise TypeError(f"Invalid to_seats in {path.name}")
    expected_sha = _body_sha256(data["body"])
    if data.get("body_sha256") and data["body_sha256"] != expected_sha:
        raise ValueError(f"Body SHA-256 mismatch in {path.name}")
    if "anchors" in data and data["anchors"] is not None:
        anchors = data["anchors"]
        if not isinstance(anchors, dict):
            raise TypeError(f"Invalid anchors in {path.name}")
        for anchor_key in ("head", "artifact_sha256"):
            if anchor_key in anchors and anchors[anchor_key] is not None:
                _clean_sha(anchors[anchor_key], f"anchors.{anchor_key}")
    return data


def _read_channel_messages(ch_dir: Path) -> list[dict[str, Any]]:
    _reject_symlink_chain(ch_dir, ch_dir.parent)
    if not ch_dir.is_dir():
        return []
    messages: list[dict[str, Any]] = []
    for path in sorted(ch_dir.glob("msg_*.json")):
        if path.is_symlink():
            raise ValueError(f"Refusing symlinked message file: {path.name}")
        data = json.loads(path.read_text(encoding="utf-8"))
        messages.append(_validate_message(data, path))
    messages.sort(key=_msg_sort_key)
    return messages


def _ack_path(ch_dir: Path, seat: str) -> Path:
    path = ch_dir / "_acks" / f"{clean_seat(seat)}.json"
    _reject_symlink_chain(path, ch_dir.parent)
    return path


def _read_ack(ch_dir: Path, seat: str) -> dict[str, Any] | None:
    p = _ack_path(ch_dir, seat)
    if not p.is_file():
        return None
    if p.is_symlink():
        raise ValueError(f"Refusing symlinked ack cursor: {p.name}")
    data = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schema_version") != ACK_SCHEMA:
        raise ValueError(f"Malformed ack cursor: {p.name}")
    return data


def _is_addressed_to(msg: dict[str, Any], seat: str, *, include_self: bool = False) -> bool:
    if not include_self and msg["from_seat"] == seat:
        return False
    if seat in msg["to_seats"] or "all" in msg["to_seats"]:
        return True
    ch = msg["channel"]
    if ch == inbox_channel(seat):
        return True
    if ch.startswith("dm--"):
        parts = ch.split("--")[1:]
        if seat in parts:
            return True
    return False


def _is_unread(msg: dict[str, Any], ack: dict[str, Any] | None) -> bool:
    if ack is None:
        return True
    last_utc = str(ack.get("last_read_utc") or "")
    last_id = str(ack.get("last_read_id") or "")
    if not last_utc and not last_id:
        return True
    if last_utc:
        try:
            return (_parse_iso_utc(msg["created_utc"]), msg["id"]) > (
                _parse_iso_utc(last_utc),
                last_id,
            )
        except ValueError:
            pass
    return (msg["created_utc"], msg["id"]) > (last_utc, last_id)


def _find_message(ch_root: Path, msg_id: str, channel: str | None = None) -> tuple[Path, dict[str, Any]]:
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", msg_id):
        raise InputRefusedError("Invalid message ID")
    search_dirs = [ch_root / clean_channel(channel)] if channel else sorted(
        p for p in ch_root.iterdir() if p.is_dir() and not p.name.startswith("_")
    ) if ch_root.is_dir() else []
    for ch_dir in search_dirs:
        if not ch_dir.is_dir():
            continue
        direct = ch_dir / f"msg_{msg_id.removeprefix('m_')}.json"
        _reject_symlink_chain(direct, ch_root)
        if direct.is_file():
            data = json.loads(direct.read_text(encoding="utf-8"))
            msg = _validate_message(data, direct)
            if msg["id"] == msg_id:
                return direct, msg
        for path in sorted(ch_dir.glob("msg_*.json")):
            _reject_symlink_chain(path, ch_root)
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("id") == msg_id:
                return path, _validate_message(data, path)
    raise ValueError(f"Message {msg_id!r} not found")


def send_message(
    root: Path,
    *,
    repo_arg: str | None,
    from_seat: str,
    to_seats: list[str],
    subject: str,
    body: str,
    channel: str | None = None,
    kind: str = "note",
    priority: str = "normal",
    reply_to: str | None = None,
    swarm_id: str | None = None,
    parent_run_id: str | None = None,
    depth: int = 0,
    coords: list[str] | None = None,
    refs: list[str] | None = None,
    pin_head: str | None = None,
    pin_artifact_sha: str | None = None,
    requires_human_clearance: bool = False,
    allow_local_paths: bool = False,
    resolved: tuple[str, Path, str] | None = None,
) -> dict[str, Any]:
    """Write one bus message.

    ``resolved`` is the caller's single validated (repo_id, path, visibility) resolution. When given,
    it is used as is: storage placement and the local-path permission both come from it, and the
    registry is not read again. Without it the repo is resolved here, once. Either way the
    local-path permission is granted only to a local-only resolution, and the fully assembled record
    passes the final outbound gate before it is written.
    """
    refuse_forbidden_inputs({"from_seat": from_seat, "to_seats": list(to_seats), "repo": repo_arg,
                             "channel": channel, "reply_to": reply_to, "swarm_id": swarm_id,
                             "parent_run_id": parent_run_id})
    if parent_run_id is not None and not PARENT_RUN_RE.fullmatch(parent_run_id):
        raise InputRefusedError("Invalid parent_run_id (pattern).")
    sender = clean_seat(from_seat)
    recipients = [clean_seat(s) for s in to_seats]
    if not recipients:
        raise InputRefusedError("At least one recipient (--to) is required")
    if kind not in VALID_KINDS:
        raise ValueError(f"Invalid kind {kind!r}; expected one of {', '.join(VALID_KINDS)}")
    if priority not in VALID_PRIORITIES:
        raise ValueError(
            f"Invalid priority {priority!r}; expected one of {', '.join(VALID_PRIORITIES)}"
        )
    if not subject.strip():
        raise InputRefusedError("Message subject must be non-empty")

    anchors: dict[str, str] = {}
    if pin_head is not None:
        anchors["head"] = _clean_sha(pin_head, "--pin-head")
    if pin_artifact_sha is not None:
        anchors["artifact_sha256"] = _clean_sha(pin_artifact_sha, "--pin-artifact-sha")

    repo_id, repo_path, vis = resolved if resolved is not None else resolve_repo(root, repo_arg)
    allow_local_paths = bool(allow_local_paths) and vis == "local_only"  # tied to the one resolution
    coords_list = [c.strip() for c in (coords or []) if c.strip()]
    refs_list = [r.strip() for r in (refs or []) if r.strip()]
    check_safe_text([subject, body, *coords_list, *refs_list], allow_local_paths=allow_local_paths)
    ch_root, placement = channels_root(root, repo_id, repo_path, vis)

    thread_id: str | None = None
    parent_utc: str | None = None
    resolved_channel = channel
    if reply_to:
        _, parent_msg = _find_message(ch_root, reply_to, channel=channel)
        thread_id = str(parent_msg.get("thread_id") or parent_msg["id"])
        parent_utc = str(parent_msg.get("created_utc") or "")
        if not resolved_channel:
            resolved_channel = parent_msg["channel"]
        if not swarm_id and parent_msg.get("swarm_id"):
            swarm_id = str(parent_msg["swarm_id"])

    ch_name = _resolve_channel_name(
        explicit_channel=resolved_channel,
        from_seat=sender,
        to_seats=recipients,
        swarm_id=swarm_id,
    )
    ch_dir = ch_root / ch_name
    _reject_symlink_chain(ch_dir, ch_root)
    ch_dir.mkdir(parents=True, exist_ok=True)

    now_dt = datetime.now(UTC)
    latest_dt: datetime | None = _parse_iso_utc(parent_utc) if parent_utc else None
    for existing in ch_dir.glob("msg_*.json"):
        m_ts = MSG_FILENAME_TS_RE.match(existing.name)
        if m_ts:
            try:
                cand_dt = datetime.strptime(m_ts.group(1), "%Y%m%dT%H%M%S_%fZ").replace(tzinfo=UTC)
            except ValueError:
                continue
            if latest_dt is None or cand_dt > latest_dt:
                latest_dt = cand_dt
    if latest_dt is not None and now_dt <= latest_dt:
        now_dt = latest_dt + timedelta(microseconds=1)
    now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    now_compact = now_dt.strftime("%Y%m%dT%H%M%S_%fZ")
    short_id = uuid.uuid4().hex[:8]
    msg_id = f"m_{now_compact}_{sender}_{short_id}"
    payload: dict[str, Any] = {
        "schema_version": MSG_SCHEMA,
        "id": msg_id,
        "channel": ch_name,
        "repo_id": outbound_repo_id(repo_id),  # a local-only reserved-word ID is never written as is
        "placement": placement,
        "created_utc": now_iso,
        "from_seat": sender,
        "to_seats": recipients,
        "kind": kind,
        "priority": priority,
        "subject": subject.strip(),
        "body": body,
        "body_sha256": _body_sha256(body),
        "reply_to": reply_to,
        "thread_id": thread_id or msg_id,
        "swarm_id": clean_slug(swarm_id, "swarm id") if swarm_id else None,
        "parent_run_id": parent_run_id,
        "depth": int(depth),
        "coords": coords_list,
        "refs": refs_list,
        "requires_human_clearance": bool(requires_human_clearance),
    }
    if anchors:
        payload["anchors"] = anchors
    msg_path = ch_dir / f"msg_{now_compact}_{sender}_{short_id}.json"
    outbound_gate(payload, "bus record", allow_local_paths=allow_local_paths)
    create_exclusive_json(msg_path, payload)
    result: dict[str, Any] = {
        "schema_version": MSG_SCHEMA,
        "status": "PASS",
        "action": "send",
        "path": str(msg_path),
        "placement": placement,
        "message": payload,
    }
    body_bytes = len(body.encode("utf-8"))
    if body_bytes > BODY_BUDGET_WARN_BYTES:
        result["body_budget_warning"] = (
            f"Message body is {body_bytes} bytes (>{BODY_BUDGET_WARN_BYTES}); "
            "prefer a compact summary with file --refs and --pin-artifact-sha."
        )
    return result


def _brief_message(msg: dict[str, Any]) -> dict[str, Any]:
    """Return a compact header-only message view omitting raw body text."""
    body_str = str(msg.get("body") or "")
    item: dict[str, Any] = {
        "id": msg["id"],
        "channel": msg["channel"],
        "from_seat": msg["from_seat"],
        "to_seats": list(msg["to_seats"]),
        "kind": msg["kind"],
        "priority": msg["priority"],
        "subject": msg["subject"],
        "created_utc": msg["created_utc"],
        "reply_to": msg.get("reply_to"),
        "anchors": msg.get("anchors"),
        "body_bytes": len(body_str.encode("utf-8")),
        "body_sha256": msg.get("body_sha256") or _body_sha256(body_str),
        "unread": bool(msg.get("unread", False)),
        "superseded": bool(msg.get("superseded", False)),
    }
    if msg.get("coords"):
        item["coords"] = list(msg["coords"])
    if msg.get("refs"):
        item["refs"] = list(msg["refs"])
    if msg.get("repo_id"):
        item["repo_id"] = msg["repo_id"]
    if msg.get("requires_human_clearance"):
        item["requires_human_clearance"] = True
    return item


def list_inbox(
    root: Path,
    *,
    repo_arg: str | None,
    seat: str,
    unread_only: bool = False,
    channel: str | None = None,
    limit: int = 20,
    include_self: bool = False,
    include_global: bool = False,
    include_superseded: bool = False,
    brief: bool = False,
    resolved: tuple[str, Path, str] | None = None,
) -> dict[str, Any]:
    """``resolved`` is a (repo_id, repo_path, effective visibility) triple from a caller's registry
    snapshot; passing it skips the registry read so one boot reads projects.json once."""
    target = clean_seat(seat)
    repo_id, repo_path, vis = resolved if resolved is not None else resolve_repo(root, repo_arg)
    scopes: list[tuple[str, Path, str]] = []
    ch_root, placement = channels_root(root, repo_id, repo_path, vis)
    scopes.append((repo_id, ch_root, placement))
    if include_global and repo_id != GLOBAL_REPO_ID:
        g_root, g_place = channels_root(root, GLOBAL_REPO_ID, root, "zone_only")
        scopes.append((GLOBAL_REPO_ID, g_root, g_place))

    matched: list[dict[str, Any]] = []
    unread_total = 0
    superseded_count = 0
    for sc_repo, sc_root, _ in scopes:
        if not sc_root.is_dir():
            continue
        ch_dirs = (
            [sc_root / clean_channel(channel)]
            if channel
            else sorted(p for p in sc_root.iterdir() if p.is_dir() and not p.name.startswith("_"))
        )
        for ch_dir in ch_dirs:
            if not ch_dir.is_dir():
                continue
            ack = _read_ack(ch_dir, target)
            ch_msgs = _read_channel_messages(ch_dir)
            superseded_ids = _superseded_timeout_ids(ch_msgs)
            for msg in ch_msgs:
                if not _is_addressed_to(msg, target, include_self=include_self):
                    continue
                unread = _is_unread(msg, ack)
                superseded = msg["id"] in superseded_ids
                if unread_only:
                    if not unread:
                        continue
                    if superseded:
                        superseded_count += 1
                        if not include_superseded:
                            continue
                    unread_total += 1
                    matched.append(
                        {
                            **msg,
                            "unread": unread,
                            "superseded": superseded,
                            "_scope_repo": sc_repo,
                        }
                    )
                else:
                    if superseded:
                        superseded_count += 1
                    if unread and (include_superseded or not superseded):
                        unread_total += 1
                    matched.append(
                        {
                            **msg,
                            "unread": unread,
                            "superseded": superseded,
                            "_scope_repo": sc_repo,
                        }
                    )

    matched.sort(key=_msg_sort_key)
    total_matched = len(matched)
    sliced = matched[-limit:] if limit > 0 else matched
    for m in sliced:
        m.pop("_scope_repo", None)
    if brief:
        sliced = [_brief_message(m) for m in sliced]
    return {
        "schema_version": MSG_SCHEMA,
        "status": "PASS",
        "action": "inbox",
        "seat": target,
        "repo_id": repo_id,
        "placement": placement,
        "unread_only": unread_only,
        "include_superseded": include_superseded,
        "brief": brief,
        "unread_total": unread_total,
        "superseded_count": superseded_count,
        "matched_total": total_matched,
        "messages": sliced,
    }


def _compact_unread_items(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for m in messages:
        item: dict[str, Any] = {
            "id": m["id"],
            "channel": m["channel"],
            "from_seat": m["from_seat"],
            "kind": m["kind"],
            "priority": m["priority"],
            "subject": m["subject"],
            "created_utc": m["created_utc"],
            "coords": m.get("coords") or [],
        }
        if m.get("anchors"):
            item["anchors"] = m["anchors"]
        if m.get("requires_human_clearance"):
            item["requires_human_clearance"] = True
        items.append(item)
    return items


def _overflow(messages: list[dict[str, Any]]) -> dict[str, Any]:
    """Summarize older unread headers before clipping. Tags may overlap."""
    tags: dict[str, dict[str, Any]] = {}
    for msg in messages:  # sorted oldest first
        for tag, match in (
            ("human_clearance", msg.get("requires_human_clearance")),
            ("urgent", msg["priority"] == "urgent"),
            ("high", msg["priority"] == "high"),
            ("escalation", msg["kind"] == "escalation"),
        ):
            if match:
                group = tags.setdefault(tag, {"count": 0})
                group["count"] += 1
                group["latest_id"] = msg["id"]
    encoded = json.dumps(messages, sort_keys=True, separators=(",", ":")).encode()
    return {"sha256": hashlib.sha256(encoded).hexdigest(), "tags": tags}


def pickup_unread_summary(
    root: Path,
    repo_id: str,
    repo_path: Path,
    visibility: str,
    seat: str,
    *,
    brief: bool = False,
    include_global: bool = False,
) -> dict[str, Any] | None:
    """Lightweight summary hook consumed by seat_flag.py pickup."""
    ch_root, _ = channels_root(root, repo_id, repo_path, visibility)
    has_repo_channels = ch_root.is_dir()
    g_root = (
        channels_root(root, GLOBAL_REPO_ID, root, "zone_only")[0]
        if include_global and repo_id != GLOBAL_REPO_ID
        else None
    )
    has_global_channels = bool(g_root and g_root.is_dir())
    if not has_repo_channels and not has_global_channels:
        return None

    cap = 5 if brief else 10
    if has_repo_channels:
        res = list_inbox(
            root,
            repo_arg=repo_id,
            seat=seat,
            unread_only=True,
            limit=0 if include_global else cap,
            include_self=False,
            include_global=False,
            brief=True,
        )
    else:
        res = {"unread_total": 0, "superseded_count": 0, "messages": []}

    items = _compact_unread_items(res["messages"][-cap:])
    out: dict[str, Any] = {
        "unread_total": res["unread_total"],
        "superseded_count": res["superseded_count"],
        "items": items,
    }
    if res["unread_total"] > 0:
        out.update(
            shown=len(items),
            omitted=max(0, res["unread_total"] - len(items)),
            command=f"python -B tools/seat_bus.py inbox --seat {seat} --repo {repo_id} --unread",
        )
    if include_global:
        if len(res["messages"]) > cap:
            out["overflow"] = _overflow(res["messages"][:-cap])
        if has_global_channels:
            g_res = list_inbox(
                root,
                repo_arg=GLOBAL_REPO_ID,
                seat=seat,
                unread_only=True,
                limit=0,
                include_self=False,
                include_global=False,
                brief=True,
            )
            g_items = _compact_unread_items(g_res["messages"][-5:])
            if len(g_res["messages"]) > 5:
                out["global_overflow"] = _overflow(g_res["messages"][:-5])
            out["global_unread_total"] = g_res["unread_total"]
            out["global_omitted"] = max(0, g_res["unread_total"] - len(g_items))
            out["global_items"] = g_items
        else:
            out["global_unread_total"] = 0
            out["global_omitted"] = 0
            out["global_items"] = []
    return out


def read_message_or_thread(
    root: Path,
    *,
    repo_arg: str | None,
    msg_id: str,
    channel: str | None = None,
    thread: bool = False,
    resolved: tuple[str, Path, str] | None = None,
) -> dict[str, Any]:
    repo_id, repo_path, vis = resolved if resolved is not None else resolve_repo(root, repo_arg)
    ch_root, placement = channels_root(root, repo_id, repo_path, vis)
    msg_path, msg = _find_message(ch_root, msg_id, channel=channel)
    if not thread:
        return {
            "schema_version": MSG_SCHEMA,
            "status": "PASS",
            "action": "read",
            "repo_id": repo_id,
            "placement": placement,
            "path": str(msg_path),
            "message": msg,
        }
    tid = msg.get("thread_id") or msg["id"]
    ch_dir = msg_path.parent
    thread_msgs = [m for m in _read_channel_messages(ch_dir) if (m.get("thread_id") or m["id"]) == tid]
    return {
        "schema_version": MSG_SCHEMA,
        "status": "PASS",
        "action": "thread",
        "repo_id": repo_id,
        "placement": placement,
        "channel": msg["channel"],
        "thread_id": tid,
        "messages": thread_msgs,
    }


def _advance_ack_cursor(
    ch_dir: Path,
    *,
    repo_id: str,
    seat: str,
    marker: dict[str, Any],
) -> tuple[Path, dict[str, Any], bool]:
    cursor = {
        "schema_version": ACK_SCHEMA,
        "seat": seat,
        "repo_id": repo_id,
        "channel": ch_dir.name,
        "last_read_id": marker["id"],
        "last_read_utc": marker["created_utc"],
        "updated_utc": utc_now_str(),
    }
    p = _ack_path(ch_dir, seat)
    updated = False
    with file_lock(p.with_suffix(".lock")):
        previous = _read_ack(ch_dir, seat)
        if previous and not _is_unread(marker, previous):
            cursor = previous
        else:
            atomic_write_json(p, cursor)
            updated = True
    return p, cursor, updated


def ack_all_channels(
    root: Path,
    *,
    repo_arg: str | None,
    seat: str,
    before_utc: str | None = None,
) -> dict[str, Any]:
    target = clean_seat(seat)
    before_dt = _parse_iso_utc(before_utc, "--before") if before_utc is not None else None
    repo_id, repo_path, vis = resolve_repo(root, repo_arg)
    ch_root, placement = channels_root(root, repo_id, repo_path, vis)
    ch_dirs = (
        sorted(p for p in ch_root.iterdir() if p.is_dir() and not p.name.startswith("_"))
        if ch_root.is_dir()
        else []
    )
    results: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for ch_dir in ch_dirs:
        msgs = _read_channel_messages(ch_dir)
        if not msgs:
            skipped.append({"channel": ch_dir.name, "reason": "no_messages"})
            continue
        eligible = (
            [m for m in msgs if _parse_iso_utc(m["created_utc"]) <= before_dt]
            if before_dt is not None
            else msgs
        )
        if not eligible:
            skipped.append({"channel": ch_dir.name, "reason": "no_messages_before_cutoff"})
            continue
        p, cursor, updated = _advance_ack_cursor(
            ch_dir, repo_id=repo_id, seat=target, marker=eligible[-1]
        )
        results.append(
            {
                "channel": ch_dir.name,
                "path": str(p),
                "cursor": cursor,
                "updated": updated,
                "matched_count": len(eligible),
            }
        )
    return {
        "schema_version": ACK_SCHEMA,
        "status": "PASS",
        "action": "ack",
        "all": True,
        "seat": target,
        "repo_id": repo_id,
        "placement": placement,
        "before_utc": before_utc,
        "channels_total": len(ch_dirs),
        "acked_count": len(results),
        "updated_count": sum(1 for r in results if r["updated"]),
        "skipped_count": len(skipped),
        "cursors": [r["cursor"] for r in results],
        "channels": results,
        "skipped": skipped,
    }


def ack_channel(
    root: Path,
    *,
    repo_arg: str | None,
    seat: str,
    channel: str | None = None,
    up_to_id: str | None = None,
    before_utc: str | None = None,
    all_channels: bool = False,
) -> dict[str, Any]:
    if all_channels and channel:
        raise InputRefusedError("Specify either --channel or --all, not both")
    if not all_channels and not channel:
        raise InputRefusedError("Specify --channel or --all")
    if all_channels and up_to_id:
        raise InputRefusedError("Cannot combine --up-to with --all")
    if up_to_id and before_utc is not None:
        raise InputRefusedError("Cannot combine --up-to with --before")
    if all_channels:
        return ack_all_channels(root, repo_arg=repo_arg, seat=seat, before_utc=before_utc)

    assert channel is not None
    target = clean_seat(seat)
    ch_name = clean_channel(channel)
    before_dt = _parse_iso_utc(before_utc, "--before") if before_utc is not None else None
    repo_id, repo_path, vis = resolve_repo(root, repo_arg)
    ch_root, placement = channels_root(root, repo_id, repo_path, vis)
    ch_dir = ch_root / ch_name
    if not ch_dir.is_dir():
        raise ValueError(f"Channel {ch_name!r} does not exist under {repo_id}")
    msgs = _read_channel_messages(ch_dir)
    if before_dt is not None:
        eligible = [m for m in msgs if _parse_iso_utc(m["created_utc"]) <= before_dt]
        if not eligible:
            p = _ack_path(ch_dir, target)
            previous = _read_ack(ch_dir, target)
            return {
                "schema_version": ACK_SCHEMA,
                "status": "PASS",
                "action": "ack",
                "seat": target,
                "channel": ch_name,
                "placement": placement,
                "path": str(p),
                "cursor": previous,
                "updated": False,
                "before_utc": before_utc,
                "matched_count": 0,
            }
        marker = eligible[-1]
        matched_count = len(eligible)
    else:
        if not msgs:
            raise ValueError(f"Channel {ch_name!r} has no messages to acknowledge")
        if up_to_id:
            match = next((m for m in msgs if m["id"] == up_to_id), None)
            if match is None:
                raise ValueError(f"Message {up_to_id!r} not found in channel {ch_name!r}")
            marker = match
        else:
            marker = msgs[-1]
        matched_count = len(msgs)
    p, cursor, updated = _advance_ack_cursor(ch_dir, repo_id=repo_id, seat=target, marker=marker)
    out: dict[str, Any] = {
        "schema_version": ACK_SCHEMA,
        "status": "PASS",
        "action": "ack",
        "placement": placement,
        "path": str(p),
        "cursor": cursor,
        "updated": updated,
    }
    if before_utc is not None:
        out["before_utc"] = before_utc
        out["matched_count"] = matched_count
    return out


def list_channels(root: Path, *, repo_arg: str | None, seat: str | None = None) -> dict[str, Any]:
    repo_id, repo_path, vis = resolve_repo(root, repo_arg)
    ch_root, placement = channels_root(root, repo_id, repo_path, vis)
    target = clean_seat(seat) if seat else None
    rows: list[dict[str, Any]] = []
    if ch_root.is_dir():
        for ch_dir in sorted(
            p for p in ch_root.iterdir() if p.is_dir() and not p.name.startswith("_")
        ):
            msgs = _read_channel_messages(ch_dir)
            latest = msgs[-1] if msgs else None
            unread = None
            if target is not None:
                ack = _read_ack(ch_dir, target)
                superseded_ids = _superseded_timeout_ids(msgs)
                unread = sum(
                    1
                    for m in msgs
                    if _is_addressed_to(m, target)
                    and _is_unread(m, ack)
                    and m["id"] not in superseded_ids
                )
            rows.append(
                {
                    "channel": ch_dir.name,
                    "count": len(msgs),
                    "unread": unread,
                    "latest_id": latest["id"] if latest else None,
                    "latest_utc": latest["created_utc"] if latest else None,
                    "latest_from": latest["from_seat"] if latest else None,
                    "latest_subject": latest["subject"] if latest else None,
                }
            )
    return {
        "schema_version": MSG_SCHEMA,
        "status": "PASS",
        "action": "channels",
        "repo_id": repo_id,
        "placement": placement,
        "channels": rows,
    }


def export_packet(root: Path, *, repo_arg: str | None, msg_id: str, channel: str | None = None,
                  resolved: tuple[str, Path, str] | None = None) -> str:
    """Format-agnostic copy-paste bridge packet for web/desktop seats with no local CLI."""
    rec = read_message_or_thread(root, repo_arg=repo_arg, msg_id=msg_id, channel=channel, thread=False,
                                 resolved=resolved)
    m = rec["message"]
    reply_template = {
        "schema_version": REPLY_PACKET_SCHEMA,
        "reply_to": m["id"],
        "repo_id": m["repo_id"],
        "channel": m["channel"],
        "from_seat": m["to_seats"][0] if m["to_seats"] else "<your_seat>",
        "to_seats": [m["from_seat"]],
        "kind": "audit_verdict" if m["kind"] == "audit_request" else "reply",
        "subject": f"Re: {m['subject']}",
        "body": "<your concise response here>",
        "coords": m.get("coords") or [],
        "refs": [],
    }
    lines = [
        PACKET_BEGIN,
        f"ID: {m['id']}",
        f"Repo: {m['repo_id']} | Channel: {m['channel']} | Kind: {m['kind']} | Priority: {m['priority']}",
        f"From: {m['from_seat']} -> To: {', '.join(m['to_seats'])} | UTC: {m['created_utc']}",
        f"Subject: {m['subject']}",
    ]
    if m.get("coords"):
        lines.append(f"Coords: {', '.join(m['coords'])}")
    if m.get("refs"):
        lines.append(f"Refs: {', '.join(m['refs'])}")
    if m.get("anchors"):
        lines.append(f"Anchors: {_format_anchors(m['anchors'])}")
    lines.extend(
        [
            f"Body-SHA256: {m['body_sha256']}",
            "",
            m["body"],
            "",
            "To reply via the bridge, include this JSON block in your answer:",
            "```json",
            json.dumps(reply_template, indent=2, ensure_ascii=False),
            "```",
            PACKET_END,
        ]
    )
    return "\n".join(lines)


def import_packet(root: Path, *, repo_arg: str | None, raw_text: str) -> dict[str, Any]:
    """Parse a pasted reply JSON (bare or fenced inside prose) and post it onto seat_bus."""
    text = raw_text.strip()
    candidate: str | None = None
    if text.startswith("{"):
        candidate = text
    else:
        matches = JSON_FENCE_RE.findall(text)
        for m in reversed(matches):
            try:
                parsed = json.loads(m)
                if isinstance(parsed, dict) and parsed.get("schema_version") == REPLY_PACKET_SCHEMA:
                    candidate = m
                    break
            except json.JSONDecodeError:
                continue
        if candidate is None and matches:
            candidate = matches[-1]
    if not candidate:
        raise InputRefusedError("No valid JSON reply packet found in input")
    data = json.loads(candidate)
    if not isinstance(data, dict) or data.get("schema_version") != REPLY_PACKET_SCHEMA:
        raise ValueError(f"Expected schema_version {REPLY_PACKET_SCHEMA!r}")
    effective_repo = repo_arg or data.get("repo_id")
    anchors = data.get("anchors")
    pin_head: str | None = None
    pin_artifact_sha: str | None = None
    if anchors is not None:
        if not isinstance(anchors, dict):
            raise TypeError("Expected anchors to be a JSON object in reply packet")
        pin_head = anchors.get("head")
        pin_artifact_sha = anchors.get("artifact_sha256")
    return send_message(
        root,
        repo_arg=effective_repo,
        from_seat=str(data["from_seat"]),
        to_seats=[str(s) for s in data["to_seats"]],
        subject=str(data["subject"]),
        body=str(data["body"]),
        channel=data.get("channel"),
        kind=str(data.get("kind") or "reply"),
        priority=str(data.get("priority") or "normal"),
        reply_to=data.get("reply_to"),
        coords=[str(c) for c in (data.get("coords") or [])],
        refs=[str(r) for r in (data.get("refs") or [])],
        pin_head=pin_head,
        pin_artifact_sha=pin_artifact_sha,
    )


def render_index(root: Path, *, repo_arg: str | None) -> dict[str, Any]:
    """Render deterministic channels/INDEX.md (reads no clock, merges cleanly)."""
    summary = list_channels(root, repo_arg=repo_arg)
    repo_id, repo_path, vis = resolve_repo(root, repo_arg)
    ch_root, placement = channels_root(root, repo_id, repo_path, vis)
    ch_root.mkdir(parents=True, exist_ok=True)
    lines = [
        f"# Seat channels · {repo_id}",
        "",
        "Derived index from immutable `msg_*.json` records. Regenerate with `python -B tools/seat_bus.py render`.",
        "",
        "| Channel | Messages | Latest UTC | From | Subject |",
        "|---|---:|---|---|---|",
    ]
    for row in summary["channels"]:
        subj = (row["latest_subject"] or "").replace("|", "\\|")
        lines.append(
            f"| `{row['channel']}` | {row['count']} | `{row['latest_utc'] or '-'}` "
            f"| `{row['latest_from'] or '-'}` | {subj} |"
        )
    if not summary["channels"]:
        lines.append("| _(none yet)_ | 0 | `-` | `-` | — |")
    lines.append("")
    out_path = ch_root / "INDEX.md"
    _reject_symlink_chain(out_path, ch_root)
    out_path.write_text("\n".join(lines), encoding="utf-8", newline="\n")
    return {
        "schema_version": MSG_SCHEMA,
        "status": "PASS",
        "action": "render",
        "repo_id": repo_id,
        "placement": placement,
        "path": str(out_path),
        "channel_count": len(summary["channels"]),
    }


def _emit(payload: dict[str, Any], as_json: bool, brief: bool = False, code: int = 0) -> int:
    if as_json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return code
    if payload.get("status") == "FAIL":
        print(f"[FAIL] {payload.get('error')}", file=sys.stderr)
        return code
    action = payload.get("action")
    if action == "send":
        m = payload["message"]
        anchors_note = ""
        if m.get("anchors"):
            anchors_note = " | anchors=" + _format_anchors(m["anchors"], sep=":", joiner=",")
        print(
            f"[SENT] {m['id']} | {m['from_seat']} -> {','.join(m['to_seats'])} "
            f"[{m['channel']} · {m['kind']}] | {m['subject']}{anchors_note}"
        )
        if payload.get("body_budget_warning"):
            print(f"[WARN] {payload['body_budget_warning']}")
    elif action == "inbox":
        msgs = payload["messages"]
        sup = payload.get("superseded_count", 0)
        sup_note = ""
        if sup:
            hidden = payload.get("unread_only") and not payload.get("include_superseded")
            sup_note = f", superseded={sup} hidden" if hidden else f", superseded={sup}"
        print(
            f"=== INBOX: seat={payload['seat']} | repo={payload['repo_id']} "
            f"| unread={payload['unread_total']} "
            f"(showing {len(msgs)}/{payload['matched_total']}{sup_note}) ==="
        )
        for m in msgs:
            mark = "*" if m.get("unread") else " "
            sup_tag = " [superseded]" if m.get("superseded") else ""
            print(
                f" {mark} {m['id']} [{m['channel']} · {m['kind']}/{m['priority']}] "
                f"{m['from_seat']} -> {','.join(m['to_seats'])}: {m['subject']}{sup_tag}"
            )
            if not brief:
                body_text = str(m.get("body") or "")
                preview = body_text.strip().splitlines()[0] if body_text.strip() else ""
                if preview:
                    print(f"     {redact_clip(preview, 160, keep='head')}")
    elif action == "read":
        m = payload["message"]
        print(f"=== {m['id']} [{m['channel']} · {m['kind']}/{m['priority']}] ===")
        print(f"From: {m['from_seat']} -> To: {', '.join(m['to_seats'])} | UTC: {m['created_utc']}")
        print(f"Subject: {m['subject']}")
        if m.get("refs"):
            print(f"Refs: {', '.join(m['refs'])}")
        if m.get("anchors"):
            print(f"Anchors: {_format_anchors(m['anchors'])}")
        print("---")
        print(m["body"])
    elif action == "thread":
        print(f"=== THREAD {payload['thread_id']} ({payload['channel']}, {len(payload['messages'])} msgs) ===")
        for m in payload["messages"]:
            print(f"[{m['created_utc']}] {m['from_seat']} ({m['kind']}): {m['subject']}")
            print(m["body"].strip())
            print("---")
    elif action == "ack":
        if payload.get("all"):
            print(
                f"[ACK] {payload['seat']} @ {payload['repo_id']} --all: "
                f"acked {payload['acked_count']}/{payload['channels_total']} channel(s) "
                f"(updated={payload['updated_count']}, skipped={payload['skipped_count']})"
            )
        elif payload.get("cursor") is None:
            print(
                f"[ACK] {payload['seat']} @ {payload['channel']} "
                f"(no messages <= {payload.get('before_utc')})"
            )
        else:
            c = payload["cursor"]
            print(f"[ACK] {c['seat']} @ {c['channel']} up to {c['last_read_id']}")
    elif action == "channels":
        print(f"Channels for {payload['repo_id']} ({payload['placement']}):")
        for r in payload["channels"]:
            u = f" unread={r['unread']}" if r["unread"] is not None else ""
            print(f"  - {r['channel']} ({r['count']} msgs{u}) | {r['latest_from'] or '-'}: {r['latest_subject'] or ''}")
    elif action == "render":
        print(f"[RENDERED] {payload['path']} ({payload['channel_count']} channel(s))")
    return code


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Harmonizer direct seat-to-seat communication bus.")
    p.add_argument("--root", help="Workspace root containing projects.json")
    p.add_argument("--json", action="store_true")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--root", default=argparse.SUPPRESS)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    common.add_argument("--repo", default=GLOBAL_REPO_ID, help="Project ID, path, or _global")

    sub = p.add_subparsers(dest="cmd", required=True)

    ps = sub.add_parser("send", parents=[common], help="Send an immutable message to one or more seats")
    ps.add_argument("--from", dest="from_seat", default=os.environ.get("HZM_SEAT"), required=not os.environ.get("HZM_SEAT"))
    ps.add_argument("--to", dest="to_seats", nargs="+", required=True)
    ps.add_argument("--channel", help="Explicit channel ID (defaults to dm--a--b or room--general)")
    ps.add_argument("--kind", default="note", choices=VALID_KINDS)
    ps.add_argument("--priority", default="normal", choices=VALID_PRIORITIES)
    ps.add_argument("--subject", required=True)
    body_grp = ps.add_mutually_exclusive_group(required=True)
    body_grp.add_argument("--body", help="Message body text")
    body_grp.add_argument("--body-file", help="Read message body from UTF-8 file (or '-' for stdin)")
    ps.add_argument("--reply-to", help="Parent message ID")
    ps.add_argument("--swarm", dest="swarm_id", help="Swarm ID to route into swarm--<id>")
    ps.add_argument("--coords", nargs="*", help="Related Matrix coordinates")
    ps.add_argument("--refs", nargs="*", help="Repo-relative paths or URLs")
    ps.add_argument("--pin-head", dest="pin_head", help="Pin to a git HEAD commit SHA (7-64 hex)")
    ps.add_argument(
        "--pin-artifact-sha",
        dest="pin_artifact_sha",
        help="Pin to an artifact SHA-256 hex digest (7-64 hex)",
    )
    ps.add_argument("--requires-human-clearance", action="store_true")

    pi = sub.add_parser("inbox", parents=[common], help="List messages addressed to a seat")
    pi.add_argument("--seat", default=os.environ.get("HZM_SEAT"), required=not os.environ.get("HZM_SEAT"))
    pi.add_argument("--unread", action="store_true", help="Show unread messages only")
    pi.add_argument("--channel", help="Filter to a single channel")
    pi.add_argument("--limit", type=int, default=20)
    pi.add_argument("--include-self", action="store_true")
    pi.add_argument("--include-global", action="store_true")
    pi.add_argument(
        "--include-superseded",
        action="store_true",
        help="Include superseded [TIMEOUT] escalations in unread output",
    )
    pi.add_argument("--brief", action="store_true")

    pr = sub.add_parser("read", parents=[common], help="Read a message or full thread")
    pr.add_argument("--id", dest="msg_id", required=True)
    pr.add_argument("--channel")
    pr.add_argument("--thread", action="store_true")

    pa = sub.add_parser(
        "ack", parents=[common], help="Advance a seat's read cursor for one or all channels"
    )
    pa.add_argument("--seat", default=os.environ.get("HZM_SEAT"), required=not os.environ.get("HZM_SEAT"))
    ack_target = pa.add_mutually_exclusive_group(required=True)
    ack_target.add_argument("--channel", help="Channel ID to acknowledge")
    ack_target.add_argument(
        "--all",
        dest="ack_all",
        action="store_true",
        help="Acknowledge all existing channels in the repo for this seat",
    )
    pa.add_argument("--up-to", dest="up_to_id", help="Acknowledge up to a specific message ID")
    pa.add_argument(
        "--before",
        dest="before_utc",
        help="Acknowledge only messages with created_utc <= ISO_UTC",
    )

    pc = sub.add_parser("channels", parents=[common], help="List channels in scope")
    pc.add_argument("--seat", help="Optional seat ID to compute unread counts")

    pe = sub.add_parser("export-packet", parents=[common], help="Export a copy-paste packet for CLI-less/web seats")
    pe.add_argument("--id", dest="msg_id", required=True)
    pe.add_argument("--channel")

    pim = sub.add_parser("import-packet", parents=[common], help="Import a pasted reply packet into seat_bus")
    pim.add_argument("--file", help="File containing pasted reply (defaults to stdin)")

    sub.add_parser("render", parents=[common], help="Render deterministic channels/INDEX.md")
    return p


def main(argv: list[str] | None = None) -> int:
    use_utf8_output()
    args = build_parser().parse_args(argv)
    root = discover_root(args.root)
    try:
        if args.cmd == "send":
            if args.body_file:
                body = (
                    sys.stdin.read()
                    if args.body_file == "-"
                    else Path(args.body_file).read_text(encoding="utf-8")
                )
            else:
                body = args.body
            res = send_message(
                root,
                repo_arg=args.repo,
                from_seat=args.from_seat,
                to_seats=args.to_seats,
                subject=args.subject,
                body=body,
                channel=args.channel,
                kind=args.kind,
                priority=args.priority,
                reply_to=args.reply_to,
                swarm_id=args.swarm_id,
                coords=args.coords,
                refs=args.refs,
                pin_head=args.pin_head,
                pin_artifact_sha=args.pin_artifact_sha,
                requires_human_clearance=args.requires_human_clearance,
            )
            return _emit(res, args.json)
        if args.cmd == "inbox":
            res = list_inbox(
                root,
                repo_arg=args.repo,
                seat=args.seat,
                unread_only=args.unread,
                channel=args.channel,
                limit=args.limit,
                include_self=args.include_self,
                include_global=args.include_global,
                include_superseded=args.include_superseded,
                brief=args.brief,
            )
            return _emit(res, args.json, brief=args.brief)
        if args.cmd == "read":
            res = read_message_or_thread(
                root, repo_arg=args.repo, msg_id=args.msg_id, channel=args.channel, thread=args.thread
            )
            return _emit(res, args.json)
        if args.cmd == "ack":
            res = ack_channel(
                root,
                repo_arg=args.repo,
                seat=args.seat,
                channel=args.channel,
                up_to_id=args.up_to_id,
                before_utc=args.before_utc,
                all_channels=args.ack_all,
            )
            return _emit(res, args.json)
        if args.cmd == "channels":
            res = list_channels(root, repo_arg=args.repo, seat=args.seat)
            return _emit(res, args.json)
        if args.cmd == "export-packet":
            print(export_packet(root, repo_arg=args.repo, msg_id=args.msg_id, channel=args.channel))
            return 0
        if args.cmd == "import-packet":
            raw = Path(args.file).read_text(encoding="utf-8") if args.file else sys.stdin.read()
            res = import_packet(root, repo_arg=args.repo, raw_text=raw)
            return _emit(res, args.json)
        if args.cmd == "render":
            res = render_index(root, repo_arg=args.repo)
            return _emit(res, args.json)
        raise ValueError(f"Unknown command: {args.cmd}")
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
        return _emit({"status": "FAIL", "error": str(exc)}, args.json, code=1)


if __name__ == "__main__":
    raise SystemExit(main())
