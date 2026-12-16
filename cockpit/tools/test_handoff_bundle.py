"""Unit tests for cockpit/tools/handoff_bundle.py (zero network, isolated temp repos)."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import handoff_bundle


class TestHandoffBundle(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name)
        self.repo_path = self.workspace / "demo"
        self.git_env = os.environ.copy()
        self.git_env["GIT_AUTHOR_NAME"] = "Test User"
        self.git_env["GIT_COMMITTER_NAME"] = "Test User"
        self.git_env["GIT_AUTHOR_EMAIL"] = "test@example.com"
        self.git_env["GIT_COMMITTER_EMAIL"] = "test@example.com"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _git(self, *args: str) -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(self.repo_path),
            env=self.git_env,
            capture_output=True,
            text=True,
            check=True,
        )
        return proc.stdout.strip()

    def _write_projects(self, visibility: str = "public") -> None:
        (self.workspace / "projects.json").write_text(
            json.dumps(
                {
                    "projects": [
                        {"id": "demo", "path": "demo", "visibility": visibility},
                    ]
                }
            ),
            encoding="utf-8",
        )

    def _init_repo(self, visibility: str = "public") -> str:
        self.repo_path.mkdir(parents=True, exist_ok=True)
        self._write_projects(visibility=visibility)
        self._git("init", "-q")
        (self.repo_path / "README.md").write_text("# Demo\n", encoding="utf-8")
        self._git("add", "README.md")
        self._git("commit", "-q", "-m", "base")
        base_sha = self._git("rev-parse", "HEAD")

        (self.repo_path / "feature.py").write_text("VALUE = 42\n", encoding="utf-8")
        self._git("add", "feature.py")
        self._git("commit", "-q", "-m", "add feature")
        return base_sha

    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = handoff_bundle.main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_pack_and_verify_commit_range(self) -> None:
        base_sha = self._init_repo()
        zip_path = self.workspace / "audit.zip"
        rc, out, _ = self._run_cli(
            [
                "pack",
                "--root",
                str(self.workspace),
                "--repo",
                "demo",
                "--since",
                base_sha,
                "--extra",
                "README.md",
                "--note",
                "R01 handoff",
                "--out",
                str(zip_path),
                "--json",
            ]
        )
        self.assertEqual(rc, 0)
        packed = json.loads(out)
        self.assertEqual(packed["status"], "PASS")
        self.assertEqual(packed["commit_count"], 1)
        self.assertEqual(packed["file_count"], 2)

        with zipfile.ZipFile(zip_path, "r") as zf:
            names = set(zf.namelist())
            self.assertIn("MANIFEST.json", names)
            self.assertIn("PATCH.mbox", names)
            self.assertIn("DIFFSTAT.txt", names)
            self.assertIn("SHA256SUMS", names)
            self.assertIn("files/feature.py", names)
            self.assertIn("files/README.md", names)
            manifest = json.loads(zf.read("MANIFEST.json").decode("utf-8"))
            self.assertEqual(manifest["note"], "R01 handoff")
            self.assertEqual(manifest["files"], ["README.md", "feature.py"])

        vrc, vout, _ = self._run_cli(["verify", str(zip_path), "--json"])
        self.assertEqual(vrc, 0)
        verified = json.loads(vout)
        self.assertTrue(verified["ok"])
        self.assertEqual(verified["checked"], 5)

    def test_verify_detects_tampered_member(self) -> None:
        base_sha = self._init_repo()
        zip_path = self.workspace / "audit.zip"
        rc, _, _ = self._run_cli(
            [
                "pack",
                "--root",
                str(self.workspace),
                "--repo",
                "demo",
                "--since",
                base_sha,
                "--out",
                str(zip_path),
            ]
        )
        self.assertEqual(rc, 0)

        tampered = self.workspace / "tampered.zip"
        with zipfile.ZipFile(zip_path, "r") as src, zipfile.ZipFile(tampered, "w") as dst:
            for item in src.infolist():
                data = src.read(item.filename)
                if item.filename == "files/feature.py":
                    data = b"VALUE = 999\n"
                dst.writestr(item, data)

        vrc, vout, _ = self._run_cli(["verify", str(tampered), "--json"])
        self.assertEqual(vrc, 1)
        res = json.loads(vout)
        self.assertFalse(res["ok"])
        self.assertTrue(any("Hash mismatch for files/feature.py" in e for e in res["errors"]))

    def test_refuses_local_only_project(self) -> None:
        self._init_repo(visibility="local-only")
        zip_path = self.workspace / "blocked.zip"
        rc, _, err = self._run_cli(
            [
                "pack",
                "--root",
                str(self.workspace),
                "--repo",
                "demo",
                "--out",
                str(zip_path),
            ]
        )
        self.assertEqual(rc, 2)
        self.assertIn("local_only", err)
        self.assertFalse(zip_path.exists())

    def test_skips_committed_env_and_refuses_forbidden_extra(self) -> None:
        base_sha = self._init_repo()
        (self.repo_path / ".env").write_text("SECRET=123\n", encoding="utf-8")
        self._git("add", ".env")
        self._git("commit", "-q", "-m", "add env")

        zip_path = self.workspace / "clean.zip"
        rc, out, _ = self._run_cli(
            [
                "pack",
                "--root",
                str(self.workspace),
                "--repo",
                "demo",
                "--since",
                base_sha,
                "--out",
                str(zip_path),
                "--json",
            ]
        )
        self.assertEqual(rc, 0)
        res = json.loads(out)
        self.assertEqual(res["skipped_forbidden_count"], 1)
        with zipfile.ZipFile(zip_path, "r") as zf:
            self.assertNotIn("files/.env", zf.namelist())
            self.assertNotIn("SECRET=123", zf.read("PATCH.mbox").decode("utf-8"))
            self.assertNotIn(".env", zf.read("DIFFSTAT.txt").decode("utf-8"))

        # Explicitly requesting a forbidden extra file fails closed
        rc2, _, err2 = self._run_cli(
            [
                "pack",
                "--root",
                str(self.workspace),
                "--repo",
                "demo",
                "--since",
                base_sha,
                "--extra",
                ".env",
                "--out",
                str(self.workspace / "bad.zip"),
            ]
        )
        self.assertEqual(rc2, 2)
        self.assertIn("forbidden", err2.lower())
        self.assertFalse((self.workspace / "bad.zip").exists())


if __name__ == "__main__":
    unittest.main()
