"""Unit tests for tools/sync_tools.py."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sync_tools


class TestSyncTools(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.src = self.base / "src"
        self.tgt1 = self.base / "tgt1"
        self.tgt2 = self.base / "tgt2"
        self.src.mkdir()
        self.tgt1.mkdir()
        self.tgt2.mkdir()
        (self.src / "alpha.py").write_text("x = 1\n", encoding="utf-8")
        (self.src / "beta.py").write_text("y = 2\n", encoding="utf-8")
        (self.src / "test_alpha.py").write_text("assert True\n", encoding="utf-8")
        (self.src / "_private_helper.py").write_text("z = 0\n", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_json(self, argv: list[str]) -> tuple[int, dict]:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = sync_tools.main([*argv, "--json"])
        return rc, json.loads(buf.getvalue())

    def test_check_passes_when_synced(self) -> None:
        (self.tgt1 / "alpha.py").write_text("x = 1\n", encoding="utf-8")
        (self.tgt1 / "beta.py").write_text("y = 2\n", encoding="utf-8")
        rc, payload = self._run_json(["--source", str(self.src), "--target", str(self.tgt1), "--check"])
        self.assertEqual(rc, 0)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["targets"][0]["sync"], ["alpha.py", "beta.py"])
        self.assertEqual(payload["targets"][0]["drifted"], [])
        self.assertEqual(payload["targets"][0]["missing_in_target"], [])

    def test_check_detects_drift_and_missing(self) -> None:
        (self.tgt1 / "alpha.py").write_text("x = 999\n", encoding="utf-8")
        rc, payload = self._run_json(["--source", str(self.src), "--target", str(self.tgt1), "--check"])
        self.assertEqual(rc, 1)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["targets"][0]["drifted"], ["alpha.py"])
        self.assertEqual(payload["targets"][0]["missing_in_target"], ["beta.py"])

    def test_apply_fixes_drift_and_preserves_extra(self) -> None:
        (self.tgt1 / "alpha.py").write_text("x = 999\n", encoding="utf-8")
        (self.tgt1 / "local_only_tool.py").write_text("keep = True\n", encoding="utf-8")

        rc, payload = self._run_json(["--source", str(self.src), "--target", str(self.tgt1), "--apply"])
        self.assertEqual(rc, 0)
        self.assertEqual(sorted(payload["targets"][0]["synced"]), ["alpha.py", "beta.py"])
        self.assertEqual(payload["targets"][0]["extra_in_target"], ["local_only_tool.py"])
        self.assertTrue((self.tgt1 / "local_only_tool.py").is_file())
        self.assertEqual((self.tgt1 / "alpha.py").read_text(encoding="utf-8"), "x = 1\n")

        rc2, _ = self._run_json(["--source", str(self.src), "--target", str(self.tgt1), "--check"])
        self.assertEqual(rc2, 0)

    def test_exclude_skips_audit_gated_files(self) -> None:
        (self.tgt1 / "alpha.py").write_text("x = 1\n", encoding="utf-8")
        (self.tgt1 / "beta.py").write_text("y = OLD_AUDITED\n", encoding="utf-8")
        rc, payload = self._run_json(
            ["--source", str(self.src), "--target", str(self.tgt1), "--exclude", "beta.py", "--check"]
        )
        self.assertEqual(rc, 0)
        self.assertEqual(payload["targets"][0]["excluded"], ["beta.py"])

        rc_apply, _ = self._run_json(
            ["--source", str(self.src), "--target", str(self.tgt1), "--exclude", "beta.py", "--apply"]
        )
        self.assertEqual(rc_apply, 0)
        self.assertEqual((self.tgt1 / "beta.py").read_text(encoding="utf-8"), "y = OLD_AUDITED\n")

    def test_include_tests_flag(self) -> None:
        rc, _ = self._run_json(["--source", str(self.src), "--target", str(self.tgt1), "--apply"])
        self.assertEqual(rc, 0)
        self.assertFalse((self.tgt1 / "test_alpha.py").exists())
        self.assertFalse((self.tgt1 / "_private_helper.py").exists())

        rc2, _ = self._run_json(
            ["--source", str(self.src), "--target", str(self.tgt1), "--include-tests", "--apply"]
        )
        self.assertEqual(rc2, 0)
        self.assertTrue((self.tgt1 / "test_alpha.py").is_file())

    def test_multiple_targets(self) -> None:
        rc, payload = self._run_json(
            ["--source", str(self.src), "--target", str(self.tgt1), "--target", str(self.tgt2), "--apply"]
        )
        self.assertEqual(rc, 0)
        self.assertEqual(len(payload["targets"]), 2)
        for tgt in (self.tgt1, self.tgt2):
            self.assertEqual((tgt / "alpha.py").read_text(encoding="utf-8"), "x = 1\n")
            self.assertEqual((tgt / "beta.py").read_text(encoding="utf-8"), "y = 2\n")


if __name__ == "__main__":
    unittest.main()
