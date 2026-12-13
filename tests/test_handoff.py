"""Exercise the handoff CLI with disposable files and synthetic facts only."""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOL = Path(__file__).resolve().parents[1] / "cockpit/tools/handoff.py"
FACTS = {
    "source": "Café survey",
    "revision": "Draft 3",
    "checked": "Counted 18 responses.",
    "next_check": "Compare totals against the register.",
    "human_decision": "Should we include late responses?",
}
PRIVATE = "private-sentinel"


class HandoffTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.brief = self.root / f"{PRIVATE}-brief.json"
        self.source = self.root / f"{PRIVATE}-source"
        self.record = self.root / f"{PRIVATE}-record.json"
        self.source.write_bytes(b"private-sentinel\x00\xff\r\n")
        self.brief.write_text(json.dumps(FACTS), encoding="utf-8")
        notebook = self.root / ".human-ai-cockpit"
        notebook.mkdir()
        (notebook / "notes.json").write_bytes(b"private-sentinel")

    def cli(self, *args, code=0):
        proc = subprocess.run(
            [sys.executable, "-B", TOOL, *args],
            cwd=self.root,
            timeout=10,
            check=False,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            env={**os.environ, "HOME": str(self.root), "PYTHONIOENCODING": "ascii"},
        )
        self.assertEqual(proc.returncode, code, proc.stderr)
        output = (proc.stdout + proc.stderr).decode("utf-8")
        self.assertNotIn(PRIVATE, output)
        self.assertNotIn(str(self.root), output)
        if code:
            self.assertEqual(proc.stdout, b"")
            self.assertTrue(0 < len(proc.stderr) < 180)
            for value in FACTS.values():
                self.assertNotIn(value, output)
        else:
            self.assertEqual(proc.stderr, b"")
        return output

    def save_record(self):
        result = self.cli("make", self.brief, self.source)
        self.record.write_bytes(result.encode("utf-8"))
        return json.loads(result)

    def test_canonical_bytes_and_human_view_after_move(self):
        body = self.source.read_bytes() + b"\x80" * (1024 * 1024)
        self.source.write_bytes(body)
        self.brief.write_text(json.dumps(dict(reversed(FACTS.items()))), encoding="utf-8")
        expected = FACTS | {"sha256": hashlib.sha256(body).hexdigest(), "bytes": len(body)}
        before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        made = self.cli("make", self.brief.name, self.source.name)
        self.assertEqual(
            made, json.dumps(expected, ensure_ascii=False, separators=(",", ":")) + "\n"
        )
        self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()})
        self.record.write_bytes(made.encode("utf-8"))
        moved = self.source.rename(self.root / "different name")
        view = self.cli("check", self.record, moved)
        self.assertIn("Byte match only", view)
        self.assertIn("No approval", view)
        self.assertIn("Open human decision", view)
        self.assertIn("Next check", view)
        for value in FACTS.values():
            self.assertIn(value, view)

    def test_label_never_selects_a_file(self):
        self.brief.write_text(json.dumps(FACTS | {"source": "does/not/exist"}), encoding="utf-8")
        self.assertEqual(self.save_record()["source"], "does/not/exist")
        self.assertIn("does/not/exist", self.cli("check", self.record, self.source))

    def test_drift_suppresses_all_facts(self):
        record = self.save_record()
        body = self.source.read_bytes()
        for changed in (b"x" + body[1:], body + b"x"):
            self.source.write_bytes(changed)
            error = self.cli("check", self.record, self.source, code=4)
            self.assertIn("reopen checks", error.lower())
            self.assertNotIn(record["sha256"], error)
        self.source.write_bytes(body)
        self.record.write_text(json.dumps(record | {"bytes": len(body) + 1}), encoding="utf-8")
        self.cli("check", self.record, self.source, code=4)

    def test_bad_json_or_wrong_shape(self):
        valid = json.dumps(FACTS).encode()
        for raw in (
            b"",
            b"\xff",
            b"null",
            b"[]",
            b"{}",
            b"[" * 5000,
            valid + b" " * 32768,
            valid[:-1] + b',"source":"private-sentinel"}',
            valid[:-1] + b',"profile":"private-sentinel"}',
            valid[:-1] + b',"extra":"private-sentinel"}',
        ):
            with self.subTest(length=len(raw)):
                self.brief.write_bytes(raw)
                self.cli("make", self.brief, self.source, code=1)

    def test_single_line_short_nonempty_strings(self):
        for value in (
            None,
            True,
            2,
            {},
            "",
            "   ",
            "tab\t",
            "\ntext",
            "\x1b[2J",
            "\u202e",
            "x" * 401,
        ):
            with self.subTest(value=value):
                self.brief.write_text(json.dumps(FACTS | {"checked": value}), encoding="utf-8")
                self.cli("make", self.brief, self.source, code=1)
        self.brief.write_text(json.dumps(FACTS | {"checked": "x" * 400}), encoding="utf-8")
        self.cli("make", self.brief, self.source)

    def test_reject_malformed_records(self):
        record = self.save_record()
        for update in (
            {"sha256": 1},
            {"sha256": "x" * 64},
            {"bytes": True},
            {"bytes": 0},
            {"bytes": 2.0},
            {"profile": PRIVATE},
            {"human_decision": ""},
        ):
            with self.subTest(update=update):
                self.record.write_text(json.dumps(record | update), encoding="utf-8")
                self.cli("check", self.record, self.source, code=1)
        self.record.write_text(json.dumps(record)[:-1] + ',"bytes":1}', encoding="utf-8")
        self.cli("check", self.record, self.source, code=1)
        self.cli("check", self.brief, self.source, code=1)

    def test_usage_missing_empty_and_directory(self):
        self.cli(PRIVATE, self.brief, self.source, code=1)
        self.cli("make", PRIVATE, code=1)
        self.source.write_bytes(b"")
        for path in (self.root, self.root / PRIVATE, self.source):
            self.cli("make", self.brief, path, code=1)

    def test_hard_links(self):
        (self.root / "linked").hardlink_to(self.source)
        self.cli("make", self.brief, self.source, code=1)

    @unittest.skipUnless(os.name == "posix", "Symlink creation may require privileges.")
    def test_symbolic_links_and_special_files(self):
        link = self.root / "link"
        link.symlink_to(self.source)
        self.cli("make", self.brief, link, code=1)
        folder = self.root / "alias"
        folder.symlink_to(self.root, target_is_directory=True)
        self.cli("make", folder / self.brief.name, self.source, code=1)
        self.cli("make", self.brief, folder / self.source.name, code=1)
        fifo = self.root / "fifo"
        os.mkfifo(fifo)
        self.cli("make", self.brief, fifo, code=1)
        self.cli("make", fifo, self.source, code=1)


if __name__ == "__main__":
    unittest.main()
