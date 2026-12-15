"""Unit tests for cockpit/tools/campaign_inbox.py."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import campaign_inbox
import seat_bus


def _make_workspace(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "ws"
    root.mkdir()
    (root / "audit_lane").mkdir()
    pub = root / "pub_repo"
    pub.mkdir()
    priv = root / "priv_repo"
    priv.mkdir()
    (root / "projects.json").write_text(
        json.dumps(
            {
                "projects": [
                    {"id": "pub-repo", "path": "pub_repo", "visibility": "public"},
                    {"id": "priv-repo", "path": "priv_repo", "visibility": "private"},
                ]
            }
        ),
        encoding="utf-8",
    )
    hub = root / "human-project-management"
    hub.mkdir()
    (hub / "routing.json").write_text(
        json.dumps(
            {
                "schema": campaign_inbox.SCHEMA_ROUTING,
                "inbox_file": "active-campaign-plans.txt",
                "owner_seat": "owner",
                "known_seats": ["pip", "mira", "claude", "neon"],
                "projects": {
                    "uagent": {
                        "title": "UAgent Research",
                        "aliases": ["uagent", "kgir"],
                        "status": "active",
                        "visibility": "private",
                        "repo_path": "priv_repo",
                        "key_scripts": ["priv_repo/run.py"],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    return root, hub


def test_parse_directives_and_verbatim_project_blocks(tmp_path: Path) -> None:
    root, hub = _make_workspace(tmp_path)
    routing = campaign_inbox.load_routing(root, hub)
    sample = (
        "General plan note.\n"
        "For Pip: poll this inbox in orchestration.\n"
        "Mira, double-check the proofs!\n"
        "@claude check R38 wording\n"
        "\n"
        "Integrate old notes for uagent project:\n"
        "UA_Paper_Planning.txt\n"
        "\\section{Knowledge Gaps}\n"
        "Verbatim line 2.\n"
    )
    parsed = campaign_inbox.parse_inbox_text(sample, routing)
    assert parsed["has_content"] is True
    seats = {d["seat"]: d["text"] for d in parsed["directives"]}
    assert seats["pip"] == "poll this inbox in orchestration."
    assert seats["mira"] == "double-check the proofs!"
    assert seats["claude"] == "check R38 wording"
    assert "uagent" in parsed["project_blocks"]
    assert "\\section{Knowledge Gaps}" in parsed["project_blocks"]["uagent"]
    assert "Verbatim line 2." in parsed["project_blocks"]["uagent"]


def test_dispatch_archives_routes_sends_bus_and_purges_in_place(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root, hub = _make_workspace(tmp_path)
    inbox = root / "active-campaign-plans.txt"
    inbox.write_text(
        "Top note.\n"
        "For Pip: integrate campaign inbox into orchestration.\n"
        "\n"
        "Integrate old notes for uagent project:\n"
        "UA_Paper_Planning.txt\n"
        "Target Journal: Cognitive Systems Research\n",
        encoding="utf-8",
    )

    rc = campaign_inbox.main(["--root", str(root), "dispatch", "--purge", "--json"])
    assert rc == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["status"] == "dispatched"
    assert receipt["purged"] is True
    assert Path(receipt["archive_file"]).is_file()
    assert "Cognitive Systems Research" in (hub / "projects" / "uagent" / "HUMAN_NOTES.md").read_text(encoding="utf-8")
    assert "integrate campaign inbox" in (hub / "seat_directives" / "pip.md").read_text(encoding="utf-8")
    assert (hub / "INDEX.md").is_file()

    # Verify seat_bus actually received Pip's directive on _global!
    pip_inbox = seat_bus.list_inbox(root, repo_arg="_global", seat="pip", unread_only=True)
    assert len(pip_inbox["messages"]) == 1
    assert "integrate campaign inbox" in pip_inbox["messages"][0]["body"]

    # Inbox file MUST remain at its original path, now clean and ready for new notes!
    assert inbox.is_file()
    assert campaign_inbox.PURGE_MARKER in inbox.read_text(encoding="utf-8")

    # Second dispatch on purged file is a clean no-op
    rc2 = campaign_inbox.main(["--root", str(root), "dispatch", "--purge", "--json"])
    assert rc2 == 0
    assert json.loads(capsys.readouterr().out)["status"] == "noop"


def test_public_repo_mirror_refused(tmp_path: Path) -> None:
    root, _ = _make_workspace(tmp_path)
    with pytest.raises(ValueError, match="Privacy boundary"):
        campaign_inbox._ensure_public_safe_mirror(root, root / "pub_repo" / "HUMAN_NOTES.md")


def test_raw_bytes_archived_and_directive_delivered_at_most_once(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root, _hub = _make_workspace(tmp_path)
    inbox = root / "active-campaign-plans.txt"
    raw_bytes = b"\xef\xbb\xbfTop note.\r\nFor Pip: run audit once.\r\n"
    inbox.write_bytes(raw_bytes)

    # First dispatch (non-destructive)
    rc1 = campaign_inbox.main(["--root", str(root), "dispatch", "--json"])
    assert rc1 == 0
    rec1 = json.loads(capsys.readouterr().out)
    assert rec1["status"] == "dispatched"
    assert rec1["purged"] is False
    # Exact raw bytes preserved in archive (including BOM and CRLF)
    assert Path(rec1["archive_file"]).read_bytes() == raw_bytes
    assert len(rec1["dispatched_directives"]) == 1

    # Second dispatch on same snapshot without --force is a clean noop
    rc2 = campaign_inbox.main(["--root", str(root), "dispatch", "--json"])
    assert rc2 == 0
    assert json.loads(capsys.readouterr().out)["status"] == "noop"

    # Even a forced/retried dispatch on the same snapshot delivers each directive at most once
    rc3 = campaign_inbox.main(["--root", str(root), "dispatch", "--force", "--json"])
    assert rc3 == 0
    rec3 = json.loads(capsys.readouterr().out)
    assert rec3["dispatched_directives"] == []
    assert len(rec3["skipped_directives"]) == 1
    pip_inbox = seat_bus.list_inbox(root, repo_arg="_global", seat="pip", unread_only=True)
    assert len(pip_inbox["messages"]) == 1


def test_concurrent_edit_during_dispatch_prevents_purge_loss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root, _ = _make_workspace(tmp_path)
    inbox = root / "active-campaign-plans.txt"
    inbox.write_text("For Pip: first task.\n", encoding="utf-8")

    real_send = seat_bus.send_message

    def _send_with_concurrent_human_edit(*args, **kwargs):
        res = real_send(*args, **kwargs)
        # Simulate the owner saving a brand-new note before --purge runs
        inbox.write_text("For Pip: first task.\nFor Mira: brand new urgent note!\n", encoding="utf-8")
        return res

    monkeypatch.setattr(seat_bus, "send_message", _send_with_concurrent_human_edit)
    rc = campaign_inbox.main(["--root", str(root), "dispatch", "--purge", "--json"])
    assert rc == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["status"] == "dispatched"
    assert receipt["purged"] is False
    assert receipt["purge_skipped"] == "concurrent_edit_detected"
    # Newer human text was preserved intact
    assert "brand new urgent note!" in inbox.read_text(encoding="utf-8")
