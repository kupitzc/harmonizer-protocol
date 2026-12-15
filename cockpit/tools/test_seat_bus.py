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


def _rewrite_message_utc(msg_path: Path, new_utc: str) -> dict[str, object]:
    data = json.loads(msg_path.read_text(encoding="utf-8"))
    data["created_utc"] = new_utc
    msg_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return data


def test_ack_all_channels_and_backwards_compat(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _make_workspace(tmp_path)
    s1 = seat_bus.send_message(
        root, repo_arg="priv-proj", from_seat="neon", to_seats=["mira"], subject="DM", body="hi"
    )
    s2 = seat_bus.send_message(
        root,
        repo_arg="priv-proj",
        from_seat="claude",
        to_seats=["all"],
        subject="Broadcast",
        body="team note",
    )
    s3 = seat_bus.send_message(
        root,
        repo_arg="priv-proj",
        from_seat="neon",
        to_seats=["mira"],
        channel="inbox--mira",
        subject="Direct inbox",
        body="ping",
    )
    # Also create an empty channel directory that should be skipped cleanly.
    (root / "priv" / ".hzm" / "channels" / "room--empty").mkdir(parents=True, exist_ok=True)
    # Message addressed to neon so we can confirm mira's --all does not touch neon's unread state.
    seat_bus.send_message(
        root, repo_arg="priv-proj", from_seat="mira", to_seats=["neon"], subject="For neon", body="ok"
    )

    assert seat_bus.list_inbox(root, repo_arg="priv-proj", seat="mira", unread_only=True)["unread_total"] == 3

    rc = seat_bus.main(
        ["--root", str(root), "ack", "--repo", "priv-proj", "--seat", "mira", "--all", "--json"]
    )
    assert rc == 0
    ack_res = json.loads(capsys.readouterr().out)
    assert ack_res["all"] is True
    assert ack_res["channels_total"] == 4
    assert ack_res["acked_count"] == 3
    assert ack_res["updated_count"] == 3
    assert ack_res["skipped_count"] == 1
    assert ack_res["skipped"] == [{"channel": "room--empty", "reason": "no_messages"}]
    acked_channels = {c["channel"] for c in ack_res["cursors"]}
    assert acked_channels == {s1["message"]["channel"], s2["message"]["channel"], s3["message"]["channel"]}

    assert seat_bus.list_inbox(root, repo_arg="priv-proj", seat="mira", unread_only=True)["unread_total"] == 0
    assert seat_bus.list_inbox(root, repo_arg="priv-proj", seat="neon", unread_only=True)["unread_total"] == 2

    # Second --all run is idempotent (no cursor updates).
    rc2 = seat_bus.main(
        ["--root", str(root), "ack", "--repo", "priv-proj", "--seat", "mira", "--all", "--json"]
    )
    assert rc2 == 0
    ack_res2 = json.loads(capsys.readouterr().out)
    assert ack_res2["acked_count"] == 3
    assert ack_res2["updated_count"] == 0

    # --all on a repo with zero channels yet succeeds cleanly and never writes inside public repo.
    rc_pub = seat_bus.main(
        ["--root", str(root), "ack", "--repo", "pub-proj", "--seat", "mira", "--all", "--json"]
    )
    assert rc_pub == 0
    pub_res = json.loads(capsys.readouterr().out)
    assert pub_res["channels_total"] == 0
    assert pub_res["acked_count"] == 0
    assert not (root / "pub" / ".hzm").exists()

    # Invalid flag combinations fail cleanly.
    with pytest.raises(ValueError, match="Cannot combine --up-to with --all"):
        seat_bus.ack_channel(
            root, repo_arg="priv-proj", seat="mira", all_channels=True, up_to_id=s1["message"]["id"]
        )
    with pytest.raises(ValueError, match="Specify either --channel or --all"):
        seat_bus.ack_channel(
            root, repo_arg="priv-proj", seat="mira", channel="room--general", all_channels=True
        )
    with pytest.raises(ValueError, match="Specify --channel or --all"):
        seat_bus.ack_channel(root, repo_arg="priv-proj", seat="mira")


def test_ack_before_cutoff_single_and_all_channels(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _make_workspace(tmp_path)
    s1 = seat_bus.send_message(
        root, repo_arg="priv-proj", from_seat="neon", to_seats=["mira"], subject="M1", body="old"
    )
    s2 = seat_bus.send_message(
        root, repo_arg="priv-proj", from_seat="neon", to_seats=["mira"], subject="M2", body="mid"
    )
    s3 = seat_bus.send_message(
        root, repo_arg="priv-proj", from_seat="neon", to_seats=["mira"], subject="M3", body="new"
    )
    # Explicit UTC stamps including fractional seconds (12:00:00.500000Z > 12:00:00Z).
    _rewrite_message_utc(Path(s1["path"]), "2026-12-15T11:00:00.000000Z")
    _rewrite_message_utc(Path(s2["path"]), "2026-12-15T12:00:00.500000Z")
    _rewrite_message_utc(Path(s3["path"]), "2026-12-15T13:00:00.000000Z")

    # Separate channel with only a newer message (should be skipped by --all --before).
    s_other = seat_bus.send_message(
        root,
        repo_arg="priv-proj",
        from_seat="claude",
        to_seats=["all"],
        subject="Late broadcast",
        body="after cutoff",
    )
    _rewrite_message_utc(Path(s_other["path"]), "2026-12-15T14:00:00.000000Z")

    # Cutoff earlier than every message is a clean no-op.
    noop = seat_bus.ack_channel(
        root,
        repo_arg="priv-proj",
        seat="mira",
        channel="dm--mira--neon",
        before_utc="2026-12-15T10:00:00Z",
    )
    assert noop["updated"] is False
    assert noop["cursor"] is None
    assert noop["matched_count"] == 0
    assert seat_bus.list_inbox(
        root, repo_arg="priv-proj", seat="mira", channel="dm--mira--neon", unread_only=True
    )["unread_total"] == 3

    # Cutoff at 12:00:00Z must NOT ack 12:00:00.500000Z (tests true datetime comparison).
    rc = seat_bus.main(
        [
            "--root",
            str(root),
            "ack",
            "--repo",
            "priv-proj",
            "--seat",
            "mira",
            "--all",
            "--before",
            "2026-12-15T12:00:00Z",
            "--json",
        ]
    )
    assert rc == 0
    res = json.loads(capsys.readouterr().out)
    assert res["acked_count"] == 1
    assert res["skipped_count"] == 1
    assert res["skipped"] == [{"channel": "room--general", "reason": "no_messages_before_cutoff"}]
    assert res["cursors"][0]["last_read_id"] == s1["message"]["id"]

    rem_dm = seat_bus.list_inbox(
        root, repo_arg="priv-proj", seat="mira", channel="dm--mira--neon", unread_only=True
    )
    assert [m["id"] for m in rem_dm["messages"]] == [s2["message"]["id"], s3["message"]["id"]]

    # Offset-aware ISO timestamp (14:00:00.500000+02:00 == 12:00:00.500000Z) acks M2 inclusively.
    adv = seat_bus.ack_channel(
        root,
        repo_arg="priv-proj",
        seat="mira",
        channel="dm--mira--neon",
        before_utc="2026-12-15T14:00:00.500000+02:00",
    )
    assert adv["updated"] is True
    assert adv["cursor"]["last_read_id"] == s2["message"]["id"]
    rem_dm2 = seat_bus.list_inbox(
        root, repo_arg="priv-proj", seat="mira", channel="dm--mira--neon", unread_only=True
    )
    assert [m["id"] for m in rem_dm2["messages"]] == [s3["message"]["id"]]

    # Earlier --before never regresses an already-advanced cursor.
    no_regress = seat_bus.ack_channel(
        root,
        repo_arg="priv-proj",
        seat="mira",
        channel="dm--mira--neon",
        before_utc="2026-12-15T11:30:00Z",
    )
    assert no_regress["updated"] is False
    assert no_regress["cursor"]["last_read_id"] == s2["message"]["id"]

    # Invalid --before and conflicting --up-to + --before raise ValueError.
    with pytest.raises(ValueError, match="Invalid --before"):
        seat_bus.ack_channel(
            root, repo_arg="pub-proj", seat="mira", all_channels=True, before_utc="not-a-timestamp"
        )
    with pytest.raises(ValueError, match="Cannot combine --up-to with --before"):
        seat_bus.ack_channel(
            root,
            repo_arg="priv-proj",
            seat="mira",
            channel="dm--mira--neon",
            up_to_id=s1["message"]["id"],
            before_utc="2026-12-15T12:00:00Z",
        )


def test_inbox_filters_superseded_timeout_escalations(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _make_workspace(tmp_path)
    # 1. Request followed by a [TIMEOUT exit=124] escalation, then a resolving reply.
    req1 = seat_bus.send_message(
        root,
        repo_arg="priv-proj",
        from_seat="neon",
        to_seats=["mira"],
        kind="audit_request",
        subject="Audit R38",
        body="Please review module A.",
    )["message"]
    stale_to = seat_bus.send_message(
        root,
        repo_arg="priv-proj",
        from_seat="mira",
        to_seats=["neon"],
        kind="escalation",
        subject="Re: Audit R38",
        body="[TIMEOUT exit=124]\nTimed out after 300s",
        reply_to=req1["id"],
    )["message"]
    verdict1 = seat_bus.send_message(
        root,
        repo_arg="priv-proj",
        from_seat="mira",
        to_seats=["neon"],
        kind="audit_verdict",
        subject="Re: Audit R38",
        body="PASS: verified cleanly.",
        reply_to=req1["id"],
    )["message"]

    # 2. Non-timeout escalation on the same reply_to MUST remain visible.
    non_to_esc = seat_bus.send_message(
        root,
        repo_arg="priv-proj",
        from_seat="mira",
        to_seats=["neon"],
        kind="escalation",
        subject="Boundary concern",
        body="[FAILED exit=1]\nManual review needed.",
        reply_to=req1["id"],
    )["message"]

    # 3. Unresolved [TIMEOUT] escalation on a separate request MUST remain visible.
    req2 = seat_bus.send_message(
        root,
        repo_arg="priv-proj",
        from_seat="neon",
        to_seats=["mira"],
        kind="request",
        subject="Check R39",
        body="Run check B.",
    )["message"]
    # An earlier reply before a later [TIMEOUT] must NOT supersede the later timeout.
    early_reply = seat_bus.send_message(
        root,
        repo_arg="priv-proj",
        from_seat="mira",
        to_seats=["neon"],
        kind="reply",
        subject="Re: Check R39",
        body="Started check B.",
        reply_to=req2["id"],
    )["message"]
    active_to = seat_bus.send_message(
        root,
        repo_arg="priv-proj",
        from_seat="mira",
        to_seats=["neon"],
        kind="escalation",
        subject="[TIMEOUT] Check R39 stalled",
        body="Still timed out on second pass.",
        reply_to=req2["id"],
    )["message"]

    # Default inbox --unread hides stale_to, keeps verdict1, non_to_esc, early_reply, active_to.
    inbox_default = seat_bus.list_inbox(root, repo_arg="priv-proj", seat="neon", unread_only=True)
    assert inbox_default["superseded_count"] == 1
    assert inbox_default["unread_total"] == 4
    assert inbox_default["include_superseded"] is False
    ids_default = [m["id"] for m in inbox_default["messages"]]
    assert stale_to["id"] not in ids_default
    assert ids_default == [verdict1["id"], non_to_esc["id"], early_reply["id"], active_to["id"]]

    # channels --seat neon stays consistent with inbox --unread.
    ch_summary = seat_bus.list_channels(root, repo_arg="priv-proj", seat="neon")
    assert ch_summary["channels"][0]["unread"] == 4

    # CLI --unread --include-superseded --json restores stale_to and reports superseded_count.
    rc = seat_bus.main(
        [
            "--root",
            str(root),
            "inbox",
            "--repo",
            "priv-proj",
            "--seat",
            "neon",
            "--unread",
            "--include-superseded",
            "--json",
        ]
    )
    assert rc == 0
    cli_payload = json.loads(capsys.readouterr().out)
    assert cli_payload["superseded_count"] == 1
    assert cli_payload["unread_total"] == 5
    assert cli_payload["include_superseded"] is True
    by_id = {m["id"]: m for m in cli_payload["messages"]}
    assert stale_to["id"] in by_id
    assert by_id[stale_to["id"]]["superseded"] is True
    assert by_id[active_to["id"]]["superseded"] is False

    # Full history inbox (without --unread) still displays stale_to while reporting superseded_count.
    history = seat_bus.list_inbox(root, repo_arg="priv-proj", seat="neon", unread_only=False)
    assert history["superseded_count"] == 1
    assert history["unread_total"] == 4
    assert stale_to["id"] in {m["id"] for m in history["messages"]}

    # Cross-sender reply on the same reply_to in a room channel also supersedes a [TIMEOUT].
    room_req = seat_bus.send_message(
        root,
        repo_arg="priv-proj",
        from_seat="neon",
        to_seats=["all"],
        kind="request",
        subject="Room task",
        body="Who can verify?",
    )["message"]
    room_to = seat_bus.send_message(
        root,
        repo_arg="priv-proj",
        from_seat="mira",
        to_seats=["neon"],
        channel="room--general",
        kind="escalation",
        subject="[TIMEOUT] Room task",
        body="Timed out.",
        reply_to=room_req["id"],
    )["message"]
    room_ans = seat_bus.send_message(
        root,
        repo_arg="priv-proj",
        from_seat="claude",
        to_seats=["neon"],
        channel="room--general",
        kind="reply",
        subject="Re: Room task",
        body="Verified.",
        reply_to=room_req["id"],
    )["message"]
    room_inbox = seat_bus.list_inbox(
        root, repo_arg="priv-proj", seat="neon", channel="room--general", unread_only=True
    )
    assert room_inbox["superseded_count"] == 1
    assert [m["id"] for m in room_inbox["messages"]] == [room_ans["id"]]
    assert room_to["id"] not in {m["id"] for m in room_inbox["messages"]}


def test_send_pin_anchors_validation_and_roundtrip(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _make_workspace(tmp_path)
    full_sha = "A" * 64
    rc = seat_bus.main(
        [
            "--root",
            str(root),
            "send",
            "--repo",
            "priv-proj",
            "--from",
            "neon",
            "--to",
            "mira",
            "--kind",
            "handoff",
            "--subject",
            "Anchored handoff",
            "--body",
            "Check commit and digest.",
            "--pin-head",
            "CE2A980",
            "--pin-artifact-sha",
            full_sha,
            "--json",
        ]
    )
    assert rc == 0
    sent = json.loads(capsys.readouterr().out)
    msg = sent["message"]
    assert msg["anchors"] == {"head": "ce2a980", "artifact_sha256": "a" * 64}

    # Round-trip through read, inbox, and copy-paste packet bridge.
    read_back = seat_bus.read_message_or_thread(root, repo_arg="priv-proj", msg_id=msg["id"])
    assert read_back["message"]["anchors"] == {"head": "ce2a980", "artifact_sha256": "a" * 64}

    inbox = seat_bus.list_inbox(root, repo_arg="priv-proj", seat="mira", unread_only=True)
    assert inbox["messages"][0]["anchors"] == {"head": "ce2a980", "artifact_sha256": "a" * 64}

    packet = seat_bus.export_packet(root, repo_arg="priv-proj", msg_id=msg["id"])
    assert "Anchors: head=ce2a980, artifact_sha256=" + ("a" * 64) in packet

    imported = seat_bus.import_packet(
        root,
        repo_arg="priv-proj",
        raw_text=json.dumps(
            {
                "schema_version": seat_bus.REPLY_PACKET_SCHEMA,
                "reply_to": msg["id"],
                "repo_id": "priv-proj",
                "channel": msg["channel"],
                "from_seat": "mira",
                "to_seats": ["neon"],
                "kind": "reply",
                "subject": "Re: Anchored handoff",
                "body": "Confirmed at pinned revision.",
                "anchors": {"head": "deadbeef1234"},
            }
        ),
    )
    assert imported["message"]["anchors"] == {"head": "deadbeef1234"}

    # Single-anchor messages store only the provided field; unanchored messages omit "anchors".
    art_only = seat_bus.send_message(
        root,
        repo_arg="priv-proj",
        from_seat="neon",
        to_seats=["mira"],
        subject="Artifact only",
        body="Digest pinned.",
        pin_artifact_sha="0123456789abcdef",
    )["message"]
    assert art_only["anchors"] == {"artifact_sha256": "0123456789abcdef"}

    unanchored = seat_bus.send_message(
        root,
        repo_arg="priv-proj",
        from_seat="neon",
        to_seats=["mira"],
        subject="Plain note",
        body="No pins.",
    )["message"]
    assert "anchors" not in unanchored

    # Invalid SHAs are rejected cleanly.
    for bad in ("", "abc123", "z" * 10, "a" * 65, "sha256:" + "a" * 10, "../deadbeef"):
        with pytest.raises(ValueError, match="Invalid --pin-head"):
            seat_bus.send_message(
                root,
                repo_arg="priv-proj",
                from_seat="neon",
                to_seats=["mira"],
                subject="Bad head",
                body="should fail",
                pin_head=bad,
            )
        with pytest.raises(ValueError, match="Invalid --pin-artifact-sha"):
            seat_bus.send_message(
                root,
                repo_arg="priv-proj",
                from_seat="neon",
                to_seats=["mira"],
                subject="Bad artifact",
                body="should fail",
                pin_artifact_sha=bad,
            )

    # Tampered anchors on disk fail validation during inbox load.
    p = Path(sent["path"])
    tampered = json.loads(p.read_text(encoding="utf-8"))
    tampered["anchors"] = {"head": "NOT-HEX!"}
    p.write_text(json.dumps(tampered), encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid anchors.head"):
        seat_bus.list_inbox(root, repo_arg="priv-proj", seat="mira")


def test_inbox_brief_json_omits_body_and_preserves_metadata(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _make_workspace(tmp_path)
    big_body = "Detailed diagnostic payload.\n" + ("x" * 20000)
    sent = seat_bus.send_message(
        root,
        repo_arg="priv-proj",
        from_seat="neon",
        to_seats=["mira"],
        kind="handoff",
        priority="high",
        subject="Large report",
        body=big_body,
        refs=["docs/report.md"],
        pin_head="deadbee",
        pin_artifact_sha="b" * 64,
    )
    msg = sent["message"]

    # Full JSON includes raw body.
    assert seat_bus.main(
        ["--root", str(root), "inbox", "--repo", "priv-proj", "--seat", "mira", "--unread", "--json"]
    ) == 0
    full_out = capsys.readouterr().out
    full_data = json.loads(full_out)
    assert full_data["brief"] is False
    assert full_data["messages"][0]["body"] == big_body

    # Brief JSON omits raw body and cuts payload >10x while preserving required header metadata.
    assert seat_bus.main(
        ["--root", str(root), "inbox", "--repo", "priv-proj", "--seat", "mira", "--unread", "--brief", "--json"]
    ) == 0
    brief_out = capsys.readouterr().out
    brief_data = json.loads(brief_out)
    assert brief_data["brief"] is True
    assert len(full_out) > 10 * len(brief_out)
    brief_msg = brief_data["messages"][0]
    assert "body" not in brief_msg
    assert brief_msg["id"] == msg["id"]
    assert brief_msg["channel"] == msg["channel"]
    assert brief_msg["from_seat"] == "neon"
    assert brief_msg["to_seats"] == ["mira"]
    assert brief_msg["kind"] == "handoff"
    assert brief_msg["priority"] == "high"
    assert brief_msg["subject"] == "Large report"
    assert brief_msg["created_utc"] == msg["created_utc"]
    assert brief_msg["reply_to"] is None
    assert brief_msg["anchors"] == {"head": "deadbee", "artifact_sha256": "b" * 64}
    assert brief_msg["body_bytes"] == len(big_body.encode("utf-8"))
    assert brief_msg["body_sha256"] == msg["body_sha256"]

    # Full body still readable on demand at D2 via read --id.
    read_back = seat_bus.read_message_or_thread(root, repo_arg="priv-proj", msg_id=msg["id"])
    assert read_back["message"]["body"] == big_body

    # Safety floor: tampered body on disk still fails SHA-256 verification even when brief=True.
    p = Path(sent["path"])
    bad = json.loads(p.read_text(encoding="utf-8"))
    bad["body"] = "tampered"
    p.write_text(json.dumps(bad), encoding="utf-8")
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        seat_bus.list_inbox(root, repo_arg="priv-proj", seat="mira", unread_only=True, brief=True)


def test_pickup_unread_summary_include_global_and_cap_5(tmp_path: Path) -> None:
    root = _make_workspace(tmp_path)
    repo_path = root / "priv"

    # Populate 7 unread _global messages for mira while priv-proj has NO repo channels dir yet.
    for i in range(7):
        seat_bus.send_message(
            root,
            repo_arg="_global",
            from_seat="colin",
            to_seats=["mira"],
            channel="inbox--mira",
            kind="directive",
            subject=f"Directive {i}",
            body=f"Body {i}",
        )

    # Backwards-compatible default (include_global=False) still returns None when repo has no channels.
    assert seat_bus.pickup_unread_summary(root, "priv-proj", repo_path, "private", "mira") is None

    # include_global=True surfaces _global unread headers capped at 5 even without repo channels.
    with_global = seat_bus.pickup_unread_summary(
        root, "priv-proj", repo_path, "private", "mira", include_global=True
    )
    assert with_global is not None
    assert with_global["unread_total"] == 0
    assert with_global["items"] == []
    assert with_global["global_unread_total"] == 7
    assert with_global["global_omitted"] == 2
    assert len(with_global["global_items"]) == 5
    assert with_global["global_items"][-1]["subject"] == "Directive 6"

    # Adding a repo-local message populates both items and global_items independently.
    seat_bus.send_message(
        root, repo_arg="priv-proj", from_seat="neon", to_seats=["mira"], subject="Repo note", body="hi"
    )
    both = seat_bus.pickup_unread_summary(
        root, "priv-proj", repo_path, "private", "mira", include_global=True
    )
    assert both is not None
    assert both["unread_total"] == 1
    assert [i["subject"] for i in both["items"]] == ["Repo note"]
    assert both["global_unread_total"] == 7
    assert len(both["global_items"]) == 5

    # When repo_id is already _global, global_items is empty (no double-counting).
    only_global = seat_bus.pickup_unread_summary(
        root, "_global", root, "zone_only", "mira", include_global=True
    )
    assert only_global is not None
    assert only_global["unread_total"] == 7
    assert only_global["global_items"] == []


def test_send_body_budget_warning_threshold(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _make_workspace(tmp_path)

    # Exactly 8192 bytes -> no warning.
    at_limit = seat_bus.send_message(
        root, repo_arg="priv-proj", from_seat="neon", to_seats=["mira"], subject="Exact cap", body="a" * 8192
    )
    assert at_limit["status"] == "PASS"
    assert "body_budget_warning" not in at_limit

    # 8193 bytes -> non-blocking warning in return dict & CLI text output, never written into msg_*.json.
    rc = seat_bus.main(
        [
            "--root",
            str(root),
            "send",
            "--repo",
            "priv-proj",
            "--from",
            "neon",
            "--to",
            "mira",
            "--subject",
            "Over cap",
            "--body",
            "b" * 8193,
            "--json",
        ]
    )
    assert rc == 0
    over = json.loads(capsys.readouterr().out)
    assert over["status"] == "PASS"
    assert "--refs" in over["body_budget_warning"]
    assert "--pin-artifact-sha" in over["body_budget_warning"]
    on_disk = json.loads(Path(over["path"]).read_text(encoding="utf-8"))
    assert "body_budget_warning" not in on_disk

    # Text mode surfaces [WARN] cleanly without failing.
    rc_txt = seat_bus.main(
        [
            "--root",
            str(root),
            "send",
            "--repo",
            "priv-proj",
            "--from",
            "neon",
            "--to",
            "mira",
            "--subject",
            "Over cap text",
            "--body",
            "c" * 9000,
        ]
    )
    assert rc_txt == 0
    txt = capsys.readouterr().out
    assert "[SENT]" in txt and "[WARN]" in txt and "--pin-artifact-sha" in txt


