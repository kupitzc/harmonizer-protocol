"""Unit tests for cockpit/tools/handoff_bundle.py (zero network, isolated temp repos)."""

from __future__ import annotations

import hashlib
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
            encoding="utf-8",
            check=True,
        )
        return proc.stdout.strip()

    def _write_projects(self, visibility: str = "public", repo_id: str = "demo") -> None:
        (self.workspace / "projects.json").write_text(
            json.dumps(
                {
                    "projects": [
                        {"id": repo_id, "path": "demo", "visibility": visibility},
                    ]
                }
            ),
            encoding="utf-8",
        )

    def _init_repo(self, visibility: str = "public", repo_id: str = "demo") -> str:
        self.repo_path.mkdir(parents=True, exist_ok=True)
        self._write_projects(visibility=visibility, repo_id=repo_id)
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

        vrc, vout, _ = self._run_cli(
            ["verify", str(zip_path), "--expected-sha256", packed["bundle_sha256"], "--json"]
        )
        self.assertEqual(vrc, 0)
        verified = json.loads(vout)
        self.assertTrue(verified["ok"])
        self.assertEqual(verified["checked"], 5)
        self.assertEqual(verified["bundle_sha256"], packed["bundle_sha256"])

    def test_verify_detects_tampered_member_and_whole_zip_sha_mismatch(self) -> None:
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
                "--out",
                str(zip_path),
                "--json",
            ]
        )
        self.assertEqual(rc, 0)
        orig_sha = json.loads(out)["bundle_sha256"]

        # 1. Tampered member fails internal SHA256SUMS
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

        # 2. Re-signed tampered ZIP (matching internal SHA256SUMS) is caught by --expected-sha256!
        resigned = self.workspace / "resigned.zip"
        members: dict[str, bytes] = {}
        with zipfile.ZipFile(zip_path, "r") as src:
            for name in src.namelist():
                if name != "SHA256SUMS":
                    members[name] = b"VALUE = 999\n" if name == "files/feature.py" else src.read(name)
        members["SHA256SUMS"] = "".join(
            f"{hashlib.sha256(members[n]).hexdigest()}  {n}\n" for n in sorted(members)
        ).encode("utf-8")
        with zipfile.ZipFile(resigned, "w") as dst:
            for n in sorted(members):
                dst.writestr(n, members[n])

        vrc2, vout2, _ = self._run_cli(
            ["verify", str(resigned), "--expected-sha256", orig_sha, "--json"]
        )
        self.assertEqual(vrc2, 1)
        res2 = json.loads(vout2)
        self.assertFalse(res2["ok"])
        self.assertTrue(any("Bundle SHA-256 mismatch" in e for e in res2["errors"]))

    def test_refuses_local_only_private_and_never_bundle_projects(self) -> None:
        # 1. local-only always refused
        self._init_repo(visibility="local-only")
        zip_path = self.workspace / "blocked.zip"
        rc, _, err = self._run_cli(
            ["pack", "--root", str(self.workspace), "--repo", "demo", "--out", str(zip_path)]
        )
        self.assertEqual(rc, 2)
        self.assertIn("local_only", err)
        self.assertFalse(zip_path.exists())

        # 2. private project refused by default, allowed ONLY when --allow-private names it exactly
        self._write_projects(visibility="private", repo_id="research-priv")
        rc_p1, _, err_p1 = self._run_cli(
            ["pack", "--root", str(self.workspace), "--repo", "research-priv", "--out", str(zip_path)]
        )
        self.assertEqual(rc_p1, 2)
        self.assertIn("--allow-private research-priv", err_p1)
        self.assertFalse(zip_path.exists())

        rc_p2, _, _ = self._run_cli(
            [
                "pack",
                "--root",
                str(self.workspace),
                "--repo",
                "research-priv",
                "--allow-private",
                "wrong-name",
                "--out",
                str(zip_path),
            ]
        )
        self.assertEqual(rc_p2, 2)

        rc_p3, out_p3, _ = self._run_cli(
            [
                "pack",
                "--root",
                str(self.workspace),
                "--repo",
                "research-priv",
                "--allow-private",
                "research-priv",
                "--out",
                str(zip_path),
                "--json",
            ]
        )
        self.assertEqual(rc_p3, 0)
        self.assertEqual(json.loads(out_p3)["visibility"], "private")

        # 3. NEVER_BUNDLE_REPOS from operator overlay ALWAYS refused even with --allow-private!
        (self.workspace / ".hzm").mkdir(parents=True, exist_ok=True)
        (self.workspace / ".hzm" / "privacy_overlay.json").write_text(
            json.dumps({"never_bundle_repos": ["restricted-voice"]}),
            encoding="utf-8",
        )
        self._write_projects(visibility="private", repo_id="restricted-voice")
        zip_col = self.workspace / "restricted.zip"
        rc_c, _, err_c = self._run_cli(
            [
                "pack",
                "--root",
                str(self.workspace),
                "--repo",
                "restricted-voice",
                "--allow-private",
                "restricted-voice",
                "--out",
                str(zip_col),
            ]
        )
        self.assertEqual(rc_c, 2)
        self.assertIn("never-bundle", err_c.lower())
        self.assertFalse(zip_col.exists())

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

    def test_claude_case1_added_then_deleted_private_file_does_not_leak(self) -> None:
        """Private file added in commit 1 and deleted in commit 2 MUST be excluded from PATCH.mbox."""
        base_sha = self._init_repo()
        priv_dir = self.repo_path / "local_private"
        priv_dir.mkdir(parents=True, exist_ok=True)
        (priv_dir / "note.txt").write_text("TOP_SECRET_ADDED_THEN_DELETED_999\n", encoding="utf-8")
        self._git("add", "local_private/note.txt")
        self._git("commit", "-q", "-m", "oops add private note")

        (priv_dir / "note.txt").unlink()
        self._git("rm", "-q", "local_private/note.txt")
        self._git("commit", "-q", "-m", "delete private note")

        zip_path = self.workspace / "no_leak_del.zip"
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
            manifest = json.loads(zf.read("MANIFEST.json").decode("utf-8"))
            self.assertIn("local_private/note.txt", manifest["skipped_forbidden"])
            self.assertNotIn("TOP_SECRET_ADDED_THEN_DELETED_999", zf.read("PATCH.mbox").decode("utf-8"))
            self.assertNotIn("files/local_private/note.txt", zf.namelist())

    def test_claude_case2_non_ascii_private_path_does_not_leak(self) -> None:
        """Non-ASCII path inside a forbidden directory (.hzm/café.md) MUST NOT slip past git quoting."""
        base_sha = self._init_repo()
        hzm_dir = self.repo_path / ".hzm"
        hzm_dir.mkdir(parents=True, exist_ok=True)
        (hzm_dir / "café.md").write_text("PRIVATE_NON_ASCII_CAFE_SECRET\n", encoding="utf-8")
        self._git("add", ".hzm/café.md")
        self._git("commit", "-q", "-m", "add non-ascii private file")

        zip_path = self.workspace / "no_leak_unicode.zip"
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
            manifest = json.loads(zf.read("MANIFEST.json").decode("utf-8"))
            self.assertIn(".hzm/café.md", manifest["skipped_forbidden"])
            self.assertNotIn("PRIVATE_NON_ASCII_CAFE_SECRET", zf.read("PATCH.mbox").decode("utf-8"))
            self.assertFalse(any(".hzm" in n for n in zf.namelist()))

    def test_claude_case3_snapshots_read_from_head_sha_not_working_tree(self) -> None:
        """Uncommitted edits & packing an older --head MUST read committed blobs, not working tree."""
        base_sha = self._init_repo()
        first_feature_sha = self._git("rev-parse", "HEAD")

        # Add a second commit changing feature.py to VALUE = 100
        (self.repo_path / "feature.py").write_text("VALUE = 100\n", encoding="utf-8")
        self._git("add", "feature.py")
        self._git("commit", "-q", "-m", "bump feature to 100")

        # Now make an UNCOMMITTED working-tree edit!
        (self.repo_path / "feature.py").write_text("VALUE = 99999_UNCOMMITTED\n", encoding="utf-8")
        (self.repo_path / "README.md").write_text("# UNCOMMITTED README\n", encoding="utf-8")

        # 1. Packing HEAD must ship VALUE = 100 (and committed README.md via --extra), NOT 99999!
        zip_head = self.workspace / "head_snap.zip"
        rc1, _, _ = self._run_cli(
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
                "--out",
                str(zip_head),
            ]
        )
        self.assertEqual(rc1, 0)
        with zipfile.ZipFile(zip_head, "r") as zf:
            self.assertEqual(zf.read("files/feature.py").decode("utf-8"), "VALUE = 100\n")
            self.assertEqual(zf.read("files/README.md").decode("utf-8"), "# Demo\n")

        # 2. Packing --head first_feature_sha must ship VALUE = 42, NOT 100 or 99999!
        zip_old = self.workspace / "old_snap.zip"
        rc2, _, _ = self._run_cli(
            [
                "pack",
                "--root",
                str(self.workspace),
                "--repo",
                "demo",
                "--since",
                base_sha,
                "--head",
                first_feature_sha,
                "--out",
                str(zip_old),
            ]
        )
        self.assertEqual(rc2, 0)
        with zipfile.ZipFile(zip_old, "r") as zf:
            self.assertEqual(zf.read("files/feature.py").decode("utf-8"), "VALUE = 42\n")


if __name__ == "__main__":
    unittest.main()
