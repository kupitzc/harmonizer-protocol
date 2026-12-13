import json
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

base = Path(__file__).resolve().parents[1] / "cockpit" / "skills"
with TemporaryDirectory() as tmp:

    def check(script, name, args, code):
        paths = [Path(tmp) / f"{k}.json" for k in range(len(args))]
        for p, o in zip(paths, args):
            p.write_text(json.dumps(o))
        proc = subprocess.run(
            [sys.executable, "-B", str(base / script), *paths], text=True, capture_output=True, check=False
        )
        status = json.loads(proc.stdout)
        print(name, proc.returncode, status.get("status", status.get("disposition")))
        assert proc.returncode == code
        return status

    m = "knowledge-mapper/scripts/check_map.py"
    r = "harmonizer/scripts/check_review.py"
    d = {"id": "topic", "label": "Test subject", "tier": "strong", "source": "self_reported"}
    draft = {
        "user_said": "I know the topic",
        "quotes": {"node:topic": "I know the topic"},
        "graph": {
            "schema_version": "knowledge_mapper.graph.v1",
            "updated_date": "2026-12-12",
            "nodes": [d],
            "edges": [],
            "taken_on_trust": [],
            "communication_profile": {"explanation_style": [], "avoid": []},
        },
    }
    confirmed = {"confirmed": {"node:topic": d.copy()}}
    assert check(m, "provisional", [draft], 3)["accepted_graph"]["nodes"] == []
    assert check(m, "confirmed", [draft, confirmed], 0)["accepted_graph"]["nodes"] == [d]
    d["tier"] = "expert"
    assert check(m, "material edit", [draft, confirmed], 3)["accepted_graph"]["nodes"] == []
    assert check(m, "malformed", [{"graph": {}}, confirmed], 1)["status"] == "NOT ACCEPTED"
    contract = {"revision": "r1", "criteria": [{"id": "a"}]}
    record = {
        "revision": "r1",
        "reviewer": "reader",
        "reviewer_started_by": "owner",
        "contributors": ["writer"],
        "saw_other_verdicts": False,
        "criteria": [{"id": "a", "met": True, "evidence": "Checked reference list."}],
    }
    assert check(r, "eligible", [contract, record], 0)["disposition"] == "READY FOR THE HUMAN"
    check(r, "contributor", [contract, dict(record, reviewer="writer")], 1)
    check(r, "missing evidence", [contract, dict(record, criteria=[{"id": "a", "met": True}])], 1)
    check(r, "wrong version", [contract, dict(record, revision="r2")], 1)
