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
