"""Unit and integration tests for tools/seat_bus.py and seat_flag.py pickup inbox hook."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import seat_bus
import seat_flag


def _make_workspace(tmp_path: Path) -> Path:
    (tmp_path / "priv").mkdir()
    (tmp_path / "pub").mkdir()
    (tmp_path / "audit_lane").mkdir()
    manifest = {
        "projects": [
            {"id": "priv-proj", "path": "priv", "visibility": "private"},
            {"id": "pub-proj", "path": "pub", "visibility": "public"},
        ]
    }
    (tmp_path / "projects.json").write_text(json.dumps(manifest), encoding="utf-8")
    return tmp_path


def test_repeated_ack_keeps_the_newest_cursor(tmp_path: Path) -> None:
    root = _make_workspace(tmp_path)
    args = {"repo_arg": "priv-proj", "from_seat": "neon", "to_seats": ["mira"]}
    messages = [seat_bus.send_message(root, **args, subject=str(i), body="fixture")["message"] for i in range(2)]
    scope = {"repo_arg": "priv-proj", "seat": "mira", "channel": messages[0]["channel"]}
    seat_bus.ack_channel(root, **scope, up_to_id=messages[1]["id"])
    assert seat_bus.ack_channel(root, **scope, up_to_id=messages[0]["id"])["cursor"]["last_read_id"] == messages[1]["id"]


def test_dm_send_inbox_thread_and_ack(tmp_path: Path) -> None:
    root = _make_workspace(tmp_path)

    sent1 = seat_bus.send_message(
        root,
        repo_arg="priv-proj",
        from_seat="neon",
        to_seats=["mira"],
        kind="handoff",
        subject="Pre-seed v1.1 sealed",
        body="Ready for verification on commitment.json.",
        coords=["NEW:r36-noise"],
        refs=["tools/seat_bus.py"],
    )
    m1 = sent1["message"]
    assert m1["channel"] == "dm--mira--neon"
    assert sent1["placement"] == "in_repo"
    assert Path(sent1["path"]).is_relative_to(root / "priv" / ".hzm" / "channels")

    # Mira sees 1 unread; Neon (sender) sees 0 unread unless include_self=True
    mira_in = seat_bus.list_inbox(root, repo_arg="priv-proj", seat="mira", unread_only=True)
    assert mira_in["unread_total"] == 1
    assert mira_in["messages"][0]["id"] == m1["id"]

    neon_in = seat_bus.list_inbox(root, repo_arg="priv-proj", seat="neon", unread_only=True)
    assert neon_in["unread_total"] == 0

    # Mira replies onto the same thread
    sent2 = seat_bus.send_message(
        root,
        repo_arg="priv-proj",
        from_seat="mira",
        to_seats=["neon"],
        kind="reply",
        subject="Re: Pre-seed v1.1 sealed",
        body="Verified SHA-256 digests.",
        reply_to=m1["id"],
    )
    m2 = sent2["message"]
    assert m2["channel"] == "dm--mira--neon"
    assert m2["thread_id"] == m1["id"]

    thread = seat_bus.read_message_or_thread(root, repo_arg="priv-proj", msg_id=m2["id"], thread=True)
    assert [m["id"] for m in thread["messages"]] == [m1["id"], m2["id"]]

    # Ack advances only Mira's disjoint cursor
    seat_bus.ack_channel(root, repo_arg="priv-proj", seat="mira", channel="dm--mira--neon")
    mira_after = seat_bus.list_inbox(root, repo_arg="priv-proj", seat="mira", unread_only=True)
    assert mira_after["unread_total"] == 0
    neon_after = seat_bus.list_inbox(root, repo_arg="priv-proj", seat="neon", unread_only=True)
    assert neon_after["unread_total"] == 1


def test_public_repo_routes_channels_to_zone_private(tmp_path: Path) -> None:
    root = _make_workspace(tmp_path)
    sent = seat_bus.send_message(
        root,
        repo_arg="pub-proj",
        from_seat="neon",
        to_seats=["claude"],
        subject="Public repo blind audit",
        body="Check public API without leaking notes into the public checkout.",
    )
    assert sent["placement"] == "zone_private"
    assert not Path(sent["path"]).is_relative_to(root / "pub")
    assert not (root / "pub" / ".hzm").exists()


def test_copy_paste_bridge_export_and_import_packet(tmp_path: Path) -> None:
    root = _make_workspace(tmp_path)
    sent = seat_bus.send_message(
        root,
        repo_arg="priv-proj",
        from_seat="neon",
        to_seats=["web-mira"],
        kind="audit_request",
        subject="Audit seat_bus packet bridge",
        body="Please review and return a verdict.",
    )
    m1 = sent["message"]
    packet = seat_bus.export_packet(root, repo_arg="priv-proj", msg_id=m1["id"])
    assert seat_bus.PACKET_BEGIN in packet
    assert m1["body_sha256"] in packet

    pasted_reply = (
        "Sure, here is my review after inspecting the packet:\n"
        "```json\n"
        + json.dumps(
            {
                "schema_version": seat_bus.REPLY_PACKET_SCHEMA,
                "reply_to": m1["id"],
                "repo_id": "priv-proj",
                "channel": m1["channel"],
                "from_seat": "web-mira",
                "to_seats": ["neon"],
                "kind": "audit_verdict",
                "subject": "Re: Audit seat_bus packet bridge",
                "body": "READY_FOR_HUMAN: packet format checks out.",
            }
        )
        + "\n```\nThanks!"
    )
    imported = seat_bus.import_packet(root, repo_arg="priv-proj", raw_text=pasted_reply)
    assert imported["message"]["reply_to"] == m1["id"]
    assert imported["message"]["kind"] == "audit_verdict"
    assert imported["message"]["from_seat"] == "web-mira"


def test_render_index_is_deterministic(tmp_path: Path) -> None:
    root = _make_workspace(tmp_path)
    seat_bus.send_message(
        root,
        repo_arg="priv-proj",
        from_seat="neon",
        to_seats=["all"],
        subject="Channel broadcast",
        body="Testing deterministic render.",
    )
    r1 = seat_bus.render_index(root, repo_arg="priv-proj")
    b1 = Path(r1["path"]).read_bytes()
    r2 = seat_bus.render_index(root, repo_arg="priv-proj")
    b2 = Path(r2["path"]).read_bytes()
    assert b1 == b2
    assert b"room--general" in b1


def test_tampered_message_fails_sha256_check(tmp_path: Path) -> None:
    root = _make_workspace(tmp_path)
    sent = seat_bus.send_message(
        root,
        repo_arg="priv-proj",
        from_seat="neon",
        to_seats=["mira"],
        subject="Integrity test",
        body="Original body.",
    )
    p = Path(sent["path"])
    data = json.loads(p.read_text(encoding="utf-8"))
    data["body"] = "Tampered body!"
    p.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        seat_bus.list_inbox(root, repo_arg="priv-proj", seat="mira")


def test_seat_flag_pickup_surfaces_unread_messages(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = _make_workspace(tmp_path)
    seat_bus.send_message(
        root,
        repo_arg="priv-proj",
        from_seat="neon",
        to_seats=["mira"],
        kind="handoff",
        subject="Check new channel hook",
        body="Pickup should surface this unread message.",
    )
    rc = seat_flag.main(["--root", str(root), "pickup", "--seat", "mira", "--repo", "priv-proj", "--brief", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["inbox"]["unread_total"] == 1
    assert payload["inbox"]["items"][0]["subject"] == "Check new channel hook"
